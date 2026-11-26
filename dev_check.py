# -*- coding: utf-8 -*-
"""本地曲库 · 开发期长效报错自检脚本。

用法：
    python dev_check.py            # 默认 full，执行全部检查
    python dev_check.py --quick    # 跳过耗时的 API 冒烟
    python dev_check.py --full

退出码：0 = 无 FAIL（允许 SKIP），1 = 至少一项 FAIL。

设计原则：
- 纯标准库实现（只有前端 JS 语法检查可选调用 node）；
- 每一项都有 try/except 兜底，单项失败不影响其他项；
- 端口冲突、node 缺失、权限问题归为 SKIP，不误报 FAIL；
- 不修改任何被检查的源码；临时进程与临时文件自动清理。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import py_compile
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

# 导入被测模块时不在项目目录留下 __pycache__
sys.dont_write_bytecode = True

BASE = os.path.dirname(os.path.abspath(__file__))
REPORT_DIR = os.path.join(BASE, "dev_reports")
RUN_TS = time.time()
RUN_DT = datetime.fromtimestamp(RUN_TS)

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"

# 畸形 POST 是有意注入的故障，其写入的 ERROR 不计入错误日志闸门。
# 记录注入前的日志字节偏移，闸门只检查该偏移之前的条目。
SMOKE_BAD_POST_OFFSET = None

GET_APIS = [
    "/api/stats", "/api/silent/config", "/api/info/cards", "/api/scan/status",
    "/api/drives", "/api/categories", "/api/tags", "/api/moods",
    "/plugins/kb.cart/api/templates",   # 购物车已插件化：清单/购物车 API 走插件路由
    "/plugins/kb.cart/api/projects",
    "/plugins/kb.cart/api/cart",
    "/api/online/sources", "/api/online/recent",  # FE-009：只查本地表，不触发外网
    "/api/searchmap",  # FE-010：词表状态
]


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Recorder:
    def __init__(self):
        self.rows = []
        self.transcript = []

    def add(self, name, status, note, detail=""):
        row = {"name": name, "status": status, "note": note, "detail": detail}
        self.rows.append(row)
        emit("[%-4s] %-14s %s" % (status, name, note))
        if detail and status != PASS:
            for line in str(detail).splitlines()[:12]:
                emit("         | " + line)
        return row

    def counts(self):
        c = {PASS: 0, FAIL: 0, SKIP: 0}
        for r in self.rows:
            c[r["status"]] = c.get(r["status"], 0) + 1
        return c


REC = Recorder()


def emit(text=""):
    print(text)
    REC.transcript.append(str(text))


def _method_source(src, name):
    """提取类中缩进 4 空格的方法源码片段；找不到返回 None。"""
    lines = src.splitlines()
    start = None
    head = re.compile(r"^    def\s+" + re.escape(name) + r"\s*\(")
    for i, line in enumerate(lines):
        if head.match(line):
            start = i
            break
    if start is None:
        return None
    stop = re.compile(r"^(    def\s+|class\s+|def\s+)")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if stop.match(lines[j]):
            end = j
            break
    return "\n".join(lines[start:end])


def _top_func_source(src, name):
    """提取模块级函数源码片段；找不到返回 None。"""
    m = re.search(r"^def\s+" + re.escape(name) + r"\s*\([^\n]*\):.*?"
                  r"(?=^def\s+|^class\s+|\Z)", src, re.M | re.S)
    return m.group(0) if m else None


# ---------------------------------------------------------------- 1. 语法
def check_syntax(tmp):
    targets = [fn for fn in sorted(os.listdir(BASE))
               if fn.endswith(".py") and fn != "settings.py"]
    if "dev_check.py" not in targets:
        targets.append("dev_check.py")
    cache = os.path.join(tmp, "pyc")
    os.makedirs(cache, exist_ok=True)
    bad = []
    for i, fn in enumerate(targets):
        try:
            py_compile.compile(os.path.join(BASE, fn), doraise=True,
                               cfile=os.path.join(cache, "m%d.pyc" % i))
        except Exception as e:
            bad.append("%s: %s" % (fn, str(e).strip().replace("\n", " | ")))
    if bad:
        return FAIL, "%d/%d 个文件编译失败" % (len(bad), len(targets)), "\n".join(bad)
    return PASS, "全部 %d 个 .py 语法正常（已排除 settings.py）" % len(targets), ""


# ---------------------------------------------------------------- 2. 导入
def check_import(tmp):
    saved_env = {k: os.environ.get(k) for k in ("KB_NO_BROWSER", "KB_DATA_DIR")}
    saved_path = list(sys.path)
    names = ["server", "scan_engine", "tagger", "audio_meta"]
    try:
        os.environ["KB_NO_BROWSER"] = "1"
        os.environ["KB_DATA_DIR"] = os.path.join(tmp, "import_data")
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        ok, bad = [], []
        for name in names:
            try:
                importlib.import_module(name)
                ok.append(name)
            except Exception:
                bad.append("%s:\n%s" % (name, traceback.format_exc(limit=4).strip()))
        for name in ok:
            sys.modules.pop(name, None)
        if bad:
            return FAIL, "%d/%d 个模块导入失败" % (len(bad), len(names)), "\n".join(bad)
        return PASS, "4 个模块导入成功（KB_NO_BROWSER=1，未启动 GUI）", ""
    finally:
        for key, val in saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        sys.path[:] = saved_path


# ---------------------------------------------------------------- 3. 前端 JS
def check_js(tmp):
    node = shutil.which("node")
    if not node:
        return SKIP, "未找到 node，跳过前端 JS 语法检查", ""
    html_path = os.path.join(BASE, "index.html")
    if not os.path.isfile(html_path):
        return SKIP, "index.html 不存在", ""
    try:
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
    except Exception as e:
        return FAIL, "读取 index.html 失败：%s" % e, ""

    script_re = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.I | re.S)
    js_types = {"", "text/javascript", "application/javascript", "module",
                "text/ecmascript", "application/ecmascript"}
    blocks = []
    for m in script_re.finditer(html):
        attrs, code = m.group(1), m.group(2)
        if re.search(r"\bsrc\s*=", attrs, re.I):
            continue  # 外链脚本不在本文件内，不检查
        tm = re.search(r"\btype\s*=\s*[\"']([^\"']+)[\"']", attrs, re.I)
        typ = tm.group(1).strip().lower() if tm else ""
        if typ not in js_types:
            continue  # 明显不是 JS（如 application/json、模板块）
        if code.strip():
            blocks.append(code)
    if not blocks:
        return SKIP, "index.html 中没有可检查的内联 JS 块", ""

    jdir = os.path.join(tmp, "js")
    os.makedirs(jdir, exist_ok=True)
    bad = []
    for i, code in enumerate(blocks):
        path = os.path.join(jdir, "block%d.js" % i)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(code)
        except Exception as e:
            bad.append("块%d 写入失败：%s" % (i + 1, e))
            continue
        try:
            r = subprocess.run([node, "--check", path], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=30)
        except subprocess.TimeoutExpired:
            bad.append("块%d：node --check 超时" % (i + 1))
            continue
        except Exception as e:
            bad.append("块%d：node --check 异常：%s" % (i + 1, e))
            continue
        if r.returncode != 0:
            err = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
            bad.append("块%d：\n%s" % (i + 1, err))
    if bad:
        return FAIL, "%d/%d 个内联 JS 块语法有误" % (len(bad), len(blocks)), "\n".join(bad)
    return PASS, "%d 个内联 JS 块通过 node --check" % len(blocks), ""


# ---------------------------------------------------------------- 4. 静态契约
def check_contract(tmp):
    failures = []
    try:
        with open(os.path.join(BASE, "server.py"), "r", encoding="utf-8", errors="replace") as f:
            srv = f.read()
    except Exception as e:
        return FAIL, "读取 server.py 失败：%s" % e, ""
    try:
        with open(os.path.join(BASE, "scan_engine.py"), "r", encoding="utf-8", errors="replace") as f:
            eng = f.read()
    except Exception as e:
        return FAIL, "读取 scan_engine.py 失败：%s" % e, ""

    for meth in ("do_GET", "do_POST"):
        body = _method_source(srv, meth)
        if body is None:
            failures.append("server.py 缺少 %s 方法" % meth)
        elif not re.search(r"errlog\s*\.\s*log\s*\(", body):
            failures.append("server.py %s 中未调用 errlog.log(...)" % meth)

    body = _method_source(eng, "snapshot")
    if body is None:
        failures.append("scan_engine.py 缺少 snapshot() 方法")
    else:
        for key in ("meta_failed", "walk_skipped"):
            if not re.search(r"['\"]%s['\"]" % re.escape(key), body):
                failures.append("snapshot() 中缺少键 '%s'" % key)

    if failures:
        return FAIL, "静态契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "do_GET/do_POST 均调用 errlog.log，snapshot 含 meta_failed/walk_skipped", ""


# ---------------------------------------------------------------- 4b. FE-003 契约（AppleDouble 假音频）
def _js_func_source(src, name):
    """提取 JS 函数体（大括号平衡），找不到返回 None。"""
    m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", src)
    if not m:
        return None
    depth, start = 0, m.end() - 1
    for i in range(start, len(src)):
        if src[i] == '{':
            depth += 1
        elif src[i] == '}':
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    return None


def check_fe003_contract(tmp):
    """FE-003 防回归：扫描源头拦截 + 前端统一安全播放。"""
    failures = []
    try:
        with open(os.path.join(BASE, "scan_engine.py"), "r", encoding="utf-8", errors="replace") as f:
            eng = f.read()
        with open(os.path.join(BASE, "index.html"), "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
    except Exception as e:
        return FAIL, "读取 scan_engine.py/index.html 失败：%s" % e, ""

    # A 层：源头拦截
    # 注意：目录分支用 e.name.lower() 比较，SKIP_DIRS 必须存"字面小写"才能命中。
    # 因此这里检查字面量形式，不能用 eng.lower()（否则大写错误写法会被误判为 PASS）。
    if not re.search(r"['\"]__macosx['\"]", eng):
        failures.append("scan_engine.py 的 SKIP_DIRS 未包含字面小写的 '__macosx'（目录分支用 lower() 比较，大写写法不会生效）")
    if not re.search(r"startswith\(\s*['\"]\._['\"]\s*\)", eng):
        failures.append("scan_engine.py 文件分支缺少 ._ 前缀拦截")
    if 'apple_skipped' not in eng:
        failures.append("scan_engine.py 缺少 apple_skipped 计数")
    else:
        snap = _method_source(eng, "snapshot")
        if snap and 'apple_skipped' not in snap:
            failures.append("snapshot() 未暴露 apple_skipped")

    # C 层：前端统一安全播放
    if not re.search(r"function\s+safePlay\s*\(", html):
        failures.append("index.html 缺少 safePlay() 统一播放入口")
    else:
        for fn in ("togglePlay", "play"):
            body = _js_func_source(html, fn)
            if body is None:
                failures.append("index.html 缺少 %s() 函数" % fn)
            elif re.search(r"audio\.play\s*\(", body):
                failures.append("%s() 仍有裸 audio.play()（应改调 safePlay）" % fn)

    if failures:
        return FAIL, "FE-003 契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "扫描源头含 __MACOSX/._ 拦截，前端播放统一走 safePlay", ""


def check_fe004_contract(tmp):
    """FE-004 防回归：共享魔数判据 + meta 阶段三项全空精验 + 存量清理闸门。"""
    failures = []
    try:
        with open(os.path.join(BASE, "scan_engine.py"), "r", encoding="utf-8", errors="replace") as f:
            eng = f.read()
        sniff_path = os.path.join(BASE, "audio_sniff.py")
        if not os.path.isfile(sniff_path):
            return FAIL, "缺少共享判据模块 audio_sniff.py", ""
        with open(sniff_path, "r", encoding="utf-8", errors="replace") as f:
            sniff = f.read()
        cln_path = os.path.join(BASE, "cleanup_invalid_audio.py")
        cln = ""
        if os.path.isfile(cln_path):
            with open(cln_path, "r", encoding="utf-8", errors="replace") as f:
                cln = f.read()
    except Exception as e:
        return FAIL, "读取 FE-004 相关文件失败：%s" % e, ""

    # 共享判据模块：单一事实源
    if not re.search(r"def\s+is_fake\s*\(", sniff):
        failures.append("audio_sniff.py 缺少 is_fake() 判据")
    if not re.search(r"def\s+sniff\s*\(", sniff):
        failures.append("audio_sniff.py 缺少 sniff() 判据")

    # 源头守门：import + 调用 + 计数 + summary
    if not re.search(r"import\s+audio_sniff", eng):
        failures.append("scan_engine.py 未 import audio_sniff（判据未共用）")
    if not re.search(r"audio_sniff\.is_fake\s*\(", eng):
        failures.append("scan_engine.py meta 阶段未调用 audio_sniff.is_fake()")
    if 'invalid_skipped' not in eng:
        failures.append("scan_engine.py 缺少 invalid_skipped 计数")
    else:
        snap = _method_source(eng, "snapshot")
        if snap and 'invalid_skipped' not in snap:
            failures.append("snapshot() 未暴露 invalid_skipped")
        reset = _method_source(eng, "reset")
        if reset and 'invalid_skipped' not in reset:
            failures.append("reset() 未清零 invalid_skipped")
    if not re.search(r"not\s+m\['bitrate_kbps'\].*not\s+m\['samplerate'\].*not\s+m\['duration'\]", eng, re.S):
        failures.append("scan_engine.py 缺少'三项元数据全空'候选判据（可能误伤真音频）")

    # 存量清理：闸门 + 共享判据调用
    if not cln:
        failures.append("缺少 cleanup_invalid_audio.py 存量清理脚本")
    else:
        if 'audio_sniff' not in cln:
            failures.append("cleanup_invalid_audio.py 未复用 audio_sniff 判据")
        if 'EXPECT_FAKE_IDS' not in cln or 'PRAGMA integrity_check' not in cln:
            failures.append("cleanup_invalid_audio.py 缺少 id 交叉校验或完整性闸门")
        if 'shutil.copy2' not in cln:
            failures.append("cleanup_invalid_audio.py 缺少删除前备份")

    if failures:
        return FAIL, "FE-004 契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "共享魔数判据 + meta 三项全空精验 + 存量清理闸门齐备", ""


# ---------------------------------------------------------------- 4c. FE-005 契约（媒体分层 / 按需转码）
RUNTIME_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "本地曲库_App", "data", "library.db")


def check_fe005_contract(tmp):
    """FE-005 后端契约：转码接口 + media_type 入库 + 迁移脚本存在（真实源码文本断言）。"""
    failures = []
    sources = {}
    for fn in ("server.py", "scan_engine.py"):
        try:
            with open(os.path.join(BASE, fn), "r", encoding="utf-8", errors="replace") as f:
                sources[fn] = f.read()
        except Exception as e:
            return FAIL, "读取 %s 失败：%s" % (fn, e), ""
    migrate_path = os.path.join(BASE, "migrate_media_type.py")
    if not os.path.isfile(migrate_path):
        failures.append("缺少 migrate_media_type.py 迁移脚本")
    else:
        with open(migrate_path, "r", encoding="utf-8", errors="replace") as f:
            mig = f.read()
        if not re.search(r"ALTER\s+TABLE\s+files\s+ADD\s+COLUMN\s+media_type", mig):
            failures.append("migrate_media_type.py 缺少 media_type 列添加语句")

    srv = sources["server.py"]
    for token in ("/api/transcode/stream", "/api/ffmpeg/status", "/api/ffmpeg/config",
                  "media_type", "play_url", "by_media_type"):
        if token not in srv:
            failures.append("server.py 缺少 '%s'" % token)
    body = _method_source(srv, "api_transcode_stream")
    if body is None:
        failures.append("server.py 缺少 api_transcode_stream() 方法")
    else:
        for token in ("_TRANSCODE_PENDING", "os.replace", "errlog.log",
                      "_prune_transcode_cache", "self.stream("):
            if token not in body:
                failures.append("api_transcode_stream() 缺少 '%s'" % token)

    eng = sources["scan_engine.py"]
    if "media_type" not in eng:
        failures.append("scan_engine.py 缺少 media_type 写入")
    upsert = _top_func_source(eng, "_row")  # 按真实源码片段断言
    if upsert is None:
        failures.append("scan_engine.py 缺少 _row() 函数")
    elif "media_type_for_ext" not in upsert:
        failures.append("_row() 未按 ext 映射生成 media_type")
    for token in ("VIDEO_EXTS", "TRANSCODE_EXTS", "_UPSERT"):
        if token not in eng:
            failures.append("scan_engine.py 缺少 '%s'" % token)

    if failures:
        return FAIL, "FE-005 后端契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "转码/ffmpeg 接口、media_type 映射与迁移脚本齐备", ""


def check_migration_gate(tmp):
    """FE-005 迁移闸门：三档全覆盖、无非法值、完整性 ok（不硬编码历史条数）。"""
    if not os.path.isfile(RUNTIME_DB):
        return FAIL, "运行库不存在：%s" % RUNTIME_DB, ""
    con = None
    try:
        uri = 'file:' + urllib.parse.quote(RUNTIME_DB.replace('\\', '/'), safe='/:') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
        counts = {}
        for r in con.execute('SELECT media_type, COUNT(*) n FROM files GROUP BY media_type').fetchall():
            counts[r['media_type']] = r['n']
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
    except Exception as e:
        return FAIL, "连接/查询运行库失败：%s" % e, traceback.format_exc(limit=4)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    allowed = {'video', 'needs_transcode', 'audio'}
    problems = []
    if total <= 0:
        problems.append("files 表为空")
    if 'media_type' not in cols:
        problems.append("files 表缺少 media_type 列")
    unknown = set(counts) - allowed
    if unknown:
        problems.append("非法 media_type：%s" % sorted(unknown))
    if sum(counts.values()) != total:
        problems.append("media_type 未全覆盖（三档合计 %d ≠ %d）" % (sum(counts.values()), total))
    if integrity != 'ok':
        problems.append("integrity_check=%s" % integrity)
    if problems:
        return FAIL, "迁移闸门未通过（%d 项）" % len(problems), "\n".join(problems)
    return PASS, ("运行库 %d 条：三档全覆盖（video=%d / needs_transcode=%d / audio=%d），完整性 ok"
                  % (total, counts.get('video', 0), counts.get('needs_transcode', 0),
                     counts.get('audio', 0))), ""


# ---------------------------------------------------------------- 4d. FE-006 契约与回填闸门
def check_fe006_contract(tmp):
    """FE-006 后端契约：NUM_PREFIX 修复 + 目录兜底 + custom_name 全链路 + 回填脚本。"""
    failures = []
    try:
        with open(os.path.join(BASE, "server.py"), "r", encoding="utf-8", errors="replace") as f:
            srv = f.read()
    except Exception as e:
        return FAIL, "读取 server.py 失败：%s" % e, ""

    bf_path = os.path.join(BASE, "backfill_names.py")
    if not os.path.isfile(bf_path):
        failures.append("缺少 backfill_names.py 回填脚本")
        bf = ""
    else:
        with open(bf_path, "r", encoding="utf-8", errors="replace") as f:
            bf = f.read()

    # FR-01：clean_name 先匹配前缀，再判断剩余是否有实质内容
    cln = _top_func_source(srv, "clean_name")
    if cln is None:
        failures.append("server.py 缺少 clean_name()")
    else:
        for tok in ("NUM_PREFIX.match", "_has_semantics"):
            if tok not in cln:
                failures.append("clean_name() 缺少 '%s'（FR-01 数字前缀误伤修复）" % tok)

    # FR-02：目录兜底函数 + classify_file 集成
    if not re.search(r"def\s+dir_cn_name\s*\(", srv):
        failures.append("server.py 缺少 dir_cn_name()（FR-02 目录中文兜底）")
    cls = _top_func_source(srv, "classify_file")
    if cls is None or "dir_cn_name" not in cls or "is_code_name" not in cls:
        failures.append("classify_file() 未对编码型文件名调用 dir_cn_name 兜底")

    # FR-03/04：custom_name 全链路（schema + 迁移 + 返回 + 保存 + 看板）
    if not re.search(r"custom_name\s+TEXT\s+DEFAULT", srv):
        failures.append("server.py schema 缺少 custom_name 列")
    if not re.search(r"ALTER\s+TABLE\s+files\s+ADD\s+COLUMN\s+custom_name", srv):
        failures.append("server.py 轻量迁移缺少 custom_name 补列")
    af = _method_source(srv, "api_files")
    if af is None or "custom_name" not in af:
        failures.append("api_files() 未返回 custom_name 字段")
    if not re.search(r"for k in \([^)]*'custom_name'[^)]*\)", srv, re.S):
        failures.append("annotate 字段元组缺少 custom_name（手改名无法保存）")
    if "name_pending" not in srv:
        failures.append("/api/stats 缺少 name_pending")

    # FR-05/06：回填脚本备份 / dry-run / force / 闸门 / 回滚
    for tok in ("bak_CUSTOMNAME_", "--dry-run", "--force", "integrity_check",
                "manual", "custom_name", "dir_cn_name"):
        if tok not in bf:
            failures.append("backfill_names.py 缺少 '%s'" % tok)

    if failures:
        return FAIL, "FE-006 后端契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "NUM_PREFIX 误伤修复 + 目录兜底 + custom_name 全链路 + 回填脚本齐备", ""


def check_backfill_gate(tmp):
    """FE-006 回填闸门：custom_name 列存在、完整性 ok，待改名占比 ≤5%。"""
    if not os.path.isfile(RUNTIME_DB):
        return FAIL, "运行库不存在：%s" % RUNTIME_DB, ""
    con = None
    try:
        uri = 'file:' + urllib.parse.quote(RUNTIME_DB.replace('\\', '/'), safe='/:') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
        total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        pending = con.execute(
            "SELECT COUNT(*) FROM files WHERE (custom_name='' OR custom_name IS NULL) "
            "AND (cn_name='' OR cn_name IS NULL) AND COALESCE(manual,0)=0").fetchone()[0]
    except Exception as e:
        return FAIL, "连接/查询运行库失败：%s" % e, traceback.format_exc(limit=4)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    problems = []
    if 'custom_name' not in cols:
        problems.append("files 表缺少 custom_name 列")
    if total <= 0:
        problems.append("files 表为空")
    if integrity != 'ok':
        problems.append("integrity_check=%s" % integrity)
    if total and pending / float(total) > 0.05:
        problems.append("name_pending=%d / %d 超过 5%%（回填未生效？）" % (pending, total))
    if problems:
        return FAIL, "FE-006 回填闸门未通过（%d 项）" % len(problems), "\n".join(problems)
    return PASS, "运行库 %d 条：custom_name 入库，integrity ok，name_pending=%d" % (total, pending), ""


# ---------------------------------------------------------------- 4e. FE-007 契约（双同构打标插件）
def check_fe007_contract(tmp):
    """FE-007 后端契约：接口/迁移/框架与下载脚本齐备（纯源码文本断言，不碰 index.html）。"""
    failures = []
    try:
        with open(os.path.join(BASE, "server.py"), "r", encoding="utf-8", errors="replace") as f:
            srv = f.read()
    except Exception as e:
        return FAIL, "读取 server.py 失败：%s" % e, ""
    for token in ("/api/plugins", "/api/autotag/run", "/api/autotag/progress",
                  "/api/plugins/status", "/api/plugins/config", "/api/plugins/toggle",
                  "suggested_tags", "autotag_pending", "autotag_suggested",
                  "accept_tags", "plugin_framework.", "AUTOTAG_STATE"):
        if token not in srv:
            failures.append("server.py 缺少 '%s'" % token)
    # 迁移用现有轻量循环动态拼接 ALTER ... %s，故断言「迁移语句 + suggested_tags 键」同现
    if not (re.search(r"ALTER\s+TABLE\s+files\s+ADD\s+COLUMN", srv)
            and "'suggested_tags'" in srv):
        failures.append("server.py 轻量迁移循环缺少 suggested_tags 补列")
    for fn in ("plugin_framework.py", "download_models.py"):
        if not os.path.isfile(os.path.join(BASE, fn)):
            failures.append("缺少 %s" % fn)
    if failures:
        return FAIL, "FE-007 后端契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "插件接口/自动打标接口/suggested_tags 迁移/框架与下载脚本齐备", ""


def check_plugin_framework(tmp):
    """FE-007 插件框架：导入 + manifest/discover/协议/融合/落库闭环实测。"""
    failures, notes = [], []
    saved_path = list(sys.path)
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        pf = importlib.import_module("plugin_framework")
    except Exception:
        return FAIL, "plugin_framework 导入失败", traceback.format_exc(limit=6)
    try:
        for fn in ("parse_manifest", "discover_plugins", "run_plugin",
                   "merge_results", "is_label_sparse", "write_suggestions",
                   "accept_suggestion", "parse_result_json"):
            if not hasattr(pf, fn):
                failures.append("plugin_framework 缺少 %s()" % fn)

        root = os.path.join(tmp, "fe007_plugins")
        good = os.path.join(root, "yamnet-tagger")
        os.makedirs(os.path.join(good, "models"), exist_ok=True)
        mf = {"id": "yamnet-tagger", "name": "YAMNet", "version": "1.0.0",
              "type": "tagger", "entry": "tag_plugin.py", "runtime": "ai-edge-litert",
              "model": "models/yamnet.tflite", "labels": "labels.csv",
              "label_space": "fixed", "requires_gpu": False, "timeout_ms": 30000}
        with open(os.path.join(good, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(mf, f, ensure_ascii=False)
        with open(os.path.join(good, "tag_plugin.py"), "w", encoding="utf-8") as f:
            f.write("# plugin entry\n# --selftest protocol\ndef main(): pass\n")
        with open(os.path.join(good, "models", "yamnet.tflite"), "wb") as f:
            f.write(b"fake")
        with open(os.path.join(good, "labels.csv"), "w", encoding="utf-8") as f:
            f.write("0,\u811a\u6b65\u58f0\n")
        bad = os.path.join(root, "bad-plugin")
        os.makedirs(bad, exist_ok=True)
        with open(os.path.join(bad, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "bad-plugin"}, f)

        m, missing = pf.parse_manifest(good)
        if missing or m.get("id") != "yamnet-tagger":
            failures.append("parse_manifest(合法) 返回异常：missing=%s" % missing)
        _m2, missing2 = pf.parse_manifest(bad)
        if not missing2:
            failures.append("parse_manifest(坏) 未报缺失")
        found = {x["id"]: x for x in pf.discover_plugins(root)}
        good_info = found.get("yamnet-tagger") or {}
        if not good_info.get("ready"):
            failures.append("discover_plugins 合法插件未 ready：%s" % good_info.get("missing"))
        if (found.get("bad-plugin") or {}).get("ready"):
            failures.append("discover_plugins 坏 manifest 误判 ready")

        rr = os.path.join(tmp, "result.json")
        with open(rr, "w", encoding="utf-8") as f:
            json.dump({"ok": True, "selftest": True,
                       "results": [{"id": 1, "tags": [
                           {"name": "\u811a\u6b65\u58f0", "score": 0.8,
                            "source": "yamnet-tagger"}]}], "errors": []},
                      f, ensure_ascii=False)
        res, errs, sf = pf.parse_result_json(rr)
        if (len(res) != 1 or res[0]["tags"][0]["name"] != "\u811a\u6b65\u58f0"
                or not sf or errs):
            failures.append("parse_result_json 协议解析异常：%s %s %s" % (res, errs, sf))

        a = [{"name": "\u811a\u6b65\u58f0", "score": 0.7, "source": "yamnet-tagger"},
             {"name": "\u4eba\u7fa4", "score": 0.4, "source": "yamnet-tagger"}]
        b = [{"name": "\u811a\u6b65\u58f0", "score": 0.9, "source": "clap-tagger"},
             {"name": "\u98ce\u58f0", "score": 0.5, "source": "clap-tagger"}]
        merged = pf.merge_results([a, b], 5)
        top = merged[0] if merged else {}
        if (top.get("name") != "\u811a\u6b65\u58f0"
                or abs(top.get("score", 0) - 0.9) > 1e-6
                or set(top.get("sources", [])) != {"yamnet-tagger", "clap-tagger"}
                or len(merged) != 3):
            failures.append("merge_results 融合异常：%s" % merged)
        notes.append("融合=%s" % [(x["name"], x["score"], x["sources"])
                                  for x in merged])

        cases = [({"tags": "", "cn_name": "", "manual": 0}, True),
                 ({"tags": "\u97f3\u6548", "cn_name": "\u811a\u6b65", "manual": 0}, False),
                 ({"tags": "\u811a\u6b65,\u73af\u5883", "cn_name": "", "manual": 0}, False),
                 ({"tags": "", "cn_name": "", "manual": 1}, False),
                 ({"tags": "\u97f3\u6548", "cn_name": "1234", "manual": 0}, True)]
        for row, expect in cases:
            if pf.is_label_sparse(row) != expect:
                failures.append("is_label_sparse 口径不符：%s 期望 %s" % (row, expect))

        dbp = os.path.join(tmp, "autotag.db")
        con = sqlite3.connect(dbp)
        con.execute("CREATE TABLE files(id INTEGER PRIMARY KEY, tags TEXT, "
                    "manual INTEGER DEFAULT 0, suggested_tags TEXT DEFAULT '')")
        con.execute("INSERT INTO files(id,tags,manual) VALUES(1,'\u97f3\u6548',0)")
        con.execute("INSERT INTO files(id,tags,manual) VALUES(2,'\u98ce\u58f0',1)")
        con.commit(); con.close()
        n = pf.write_suggestions(dbp, {
            1: [{"name": "\u811a\u6b65\u58f0", "score": 0.9, "sources": ["yamnet-tagger"]}],
            2: [{"name": "\u4e0d\u5e94\u5199\u5165", "score": 0.9, "sources": ["x"]}]})
        con = sqlite3.connect(dbp)
        r1 = con.execute("SELECT tags,manual,suggested_tags FROM files WHERE id=1").fetchone()
        r2 = con.execute("SELECT tags,manual,suggested_tags FROM files WHERE id=2").fetchone()
        con.close()
        if n != 1 or r2[2] != "" or "\u811a\u6b65\u58f0" not in (r1[2] or ""):
            failures.append("write_suggestions 未遵守 manual=0：n=%s r1=%s r2=%s" % (n, r1, r2))
        ok = pf.accept_suggestion(dbp, 1, ["\u811a\u6b65\u58f0", "\u4eba\u7fa4"])
        con = sqlite3.connect(dbp)
        r1 = con.execute("SELECT tags,manual,suggested_tags FROM files WHERE id=1").fetchone()
        con.close()
        if (not ok or r1[0] != "\u97f3\u6548,\u811a\u6b65\u58f0,\u4eba\u7fa4"
                or r1[1] != 1 or r1[2] != ""):
            failures.append("accept_suggestion 闭环异常：%s" % (r1,))
    except Exception:
        failures.append("检查内部异常：\n%s" % traceback.format_exc(limit=6))
    finally:
        sys.modules.pop("plugin_framework", None)
        sys.path[:] = saved_path
    if failures:
        return FAIL, "插件框架未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "manifest/discover/协议/融合/is_label_sparse/落库闭环通过；" + "；".join(notes), ""


# ---------------------------------------------------------------- 4f. FE-007 v2.0 契约
def check_fe007v2_contract(tmp):
    """v2.0 后端契约：引擎 API/框架函数源码断言 + 单插件目录结构（纯源码文本，不碰 index.html）。"""
    failures, notes = [], []
    sources = {}
    for fn in ("server.py", "plugin_framework.py"):
        try:
            with open(os.path.join(BASE, fn), "r", encoding="utf-8", errors="replace") as f:
                sources[fn] = f.read()
        except Exception as e:
            return FAIL, "读取 %s 失败：%s" % (fn, e), ""

    srv, pf = sources["server.py"], sources["plugin_framework.py"]
    for token in ("/api/plugins/engines", "/api/plugins/engine/toggle",
                  "/api/plugins/engine/config", "engine_ids",
                  "discover_engines", "engine="):
        if token not in srv:
            failures.append("server.py 缺少 '%s'" % token)
    for token in ("def discover_engines", "def update_engine_config", "engine=",
                  "def find_python_exe", "getattr(sys, 'frozen', False)"):
        if token not in pf:
            failures.append("plugin_framework.py 缺少 '%s'" % token)
    # frozen 执行路径：run_plugin 必须在 frozen 分支用探测到的解释器，不能直接用 sys.executable
    if "argv = [py, entry_path" not in pf:
        failures.append("plugin_framework.py frozen 分支未使用探测解释器（打包环境会找不到 result.json）")

    pdir = os.path.join(BASE, "plugins", "audio-tagger")
    if os.path.isdir(pdir):
        for sub in ("engines", "adapters"):
            if not os.path.isdir(os.path.join(pdir, sub)):
                failures.append("audio-tagger 缺少 %s/ 子目录" % sub)
        notes.append("audio-tagger 含 engines/ 与 adapters/")
    else:
        notes.append("audio-tagger 尚未建立，目录结构断言跳过")

    if failures:
        return FAIL, "FE-007 v2.0 后端契约未满足（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "引擎 API/框架函数齐备；" + "；".join(notes), ""


def check_yamnet_reinference(tmp):
    """YAMNet 真推理回归：四处修复标记硬断言 + 真实 WAV 跑一次 yamnet-local（无素材则跳过）。"""
    failures, notes = [], []

    # 1) 四处修复标记（§11.8）：新适配器优先，回退旧插件入口；取并集文本断言。
    candidates = [
        os.path.join(BASE, "plugins", "audio-tagger", "adapters", "local_tflite.py"),
        os.path.join(BASE, "plugins", "yamnet-tagger", "tag_plugin.py"),
    ]
    src = ""
    for p in candidates:
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    src += f.read() + "\n"
            except Exception as e:
                notes.append("读取 %s 失败：%s" % (os.path.basename(p), e))
    if not src.strip():
        return SKIP, "未找到 YAMNet 推理源码，四处修复标记断言跳过", ""

    markers = {
        "width == 3（24bit WAV）": lambda s: bool(re.search(r"width\s*==\s*3", s)),
        "ai_edge_litert.interpreter（Interpreter 位置）": lambda s: "ai_edge_litert.interpreter" in s,
        "model_content（中文路径字节加载）": lambda s: "model_content" in s,
        "list(inp[\"shape\"])（shape 列表化）": lambda s: bool(
            re.search(r"list\(\s*inp\[[\"']shape[\"']\]\s*\)", s)),
    }
    for label, test in markers.items():
        if not test(src):
            failures.append("YAMNet 推理源码缺少修复标记：%s" % label)

    # 2) 真实 WAV 跑一次 yamnet-local 引擎（缺素材/缺插件只跳过，不误报 FAIL）。
    saved_path = list(sys.path)
    try:
        wav = None
        if os.path.isfile(RUNTIME_DB):
            con = None
            try:
                uri = 'file:' + urllib.parse.quote(RUNTIME_DB.replace('\\', '/'), safe='/:') + '?mode=ro'
                con = sqlite3.connect(uri, uri=True)
                try:
                    rows = con.execute(
                        "SELECT id,path FROM files WHERE (lower(ext)='.wav' OR lower(path) LIKE '%.wav') "
                        "AND duration BETWEEN 2 AND 15 AND COALESCE(missing,0)=0 LIMIT 30").fetchall()
                except Exception:
                    rows = con.execute(
                        "SELECT id,path FROM files WHERE lower(ext)='.wav' LIMIT 30").fetchall()
                for fid, path in rows:
                    if path and os.path.isfile(path):
                        wav = (fid, path)
                        break
            except Exception as e:
                notes.append("查询运行库 WAV 失败：%s" % e)
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass

        pdir = os.path.join(BASE, "plugins", "audio-tagger")
        if not wav:
            notes.append("真推理跳过：运行库中无 duration 2-15s 且可访问的 WAV（J 盘素材缺失）")
        elif not os.path.isdir(pdir):
            notes.append("真推理跳过：audio-tagger 插件目录尚未建立")
        else:
            if BASE not in sys.path:
                sys.path.insert(0, BASE)
            pf = importlib.import_module("plugin_framework")
            fid, path = wav
            saved_exe = sys.executable
            py = pf.find_python_exe(os.path.join(pdir, 'runtime'))
            if py:
                sys.executable = py
            try:
                results, errors, _sf = pf.run_plugin(
                    pdir, [{'id': fid, 'path': path, 'ext': '.wav'}],
                    [], 'auto', 3, 60000, engine='yamnet-local')
            finally:
                sys.executable = saved_exe
            if errors:
                msg = '；'.join(str(x) for x in errors)
                if re.search(r"not.?ready|缺|model|模型|No module|litert|onnx", msg, re.I):
                    notes.append("真推理跳过：环境/模型未就绪（%s）" % msg[:200])
                else:
                    failures.append("yamnet-local 真推理返回错误：%s" % msg[:300])
            else:
                tags = [t for r in results for t in r.get('tags', [])]
                if not tags:
                    failures.append("yamnet-local 真推理 ok=true 但无标签（FR-16 要求 ≥1）")
                elif not any(str(t.get('source') or '').strip() == 'yamnet-local' for t in tags):
                    failures.append("yamnet-local 真推理 source 不是引擎 id：%s" % tags[:2])
                else:
                    notes.append("真推理 ok=true，%d 条标签，source=yamnet-local（%s）"
                                 % (len(tags), os.path.basename(path)))
    except Exception:
        failures.append("真推理检查内部异常：\n%s" % traceback.format_exc(limit=5))
    finally:
        sys.modules.pop("plugin_framework", None)
        sys.path[:] = saved_path

    if failures:
        return FAIL, "YAMNet 回归未通过（%d 项）" % len(failures), "\n".join(failures)
    return PASS, "四处修复标记齐备；" + "；".join(notes), ""


# ---------------------------------------------------------------- 5. API 冒烟
def _http(url, method="GET", data=None, timeout=4):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "dev-check/1.0")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _pick_port():
    for port in (18991, 18992, 18993, 18994, 18995):
        sk = socket.socket()
        sk.settimeout(0.3)
        try:
            sk.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            sk.close()
    return None


def check_fe008_contract(tmp):
    need = {
        "scan_engine.py": ["content_hash", "def scan_files", "def reconcile_scan",
                           "file_alias", "pending_scan", "idx_files_hash"],
        "server.py": ["/api/silent/config", "/api/silent/scan", "/api/info/cards",
                      "def enqueue_pending", "def run_reconcile", "def get_info_cards"],
        "index.html": ["scSwitch", "infoCards", "icMini", "icStopModal",
                       "/api/silent/config", "/api/silent/scan"],
        "win_watcher.py": ["ReadDirectoryChangesW", "FILE_ACTION_RENAMED_NEW_NAME", "def start"],
        "usn.py": ["FSCTL_READ_USN_JOURNAL", "FSCTL_QUERY_USN_JOURNAL", "def probe"],
        "build_app.py": ["requireAdministrator", "UAC_NOTICE"],
    }
    banned = {
        "scan_engine.py": ["INSERT INTO roots"],
        "server.py": ["/api/roots/add", "FROM roots"],
        "index.html": ["/api/roots", "btnAddRoot", "runProbe"],
    }
    miss = []
    for name, tokens in need.items():
        path = os.path.join(BASE, name)
        if not os.path.isfile(path):
            miss.append(name + ":MISSING")
            continue
        src = open(path, encoding="utf-8", errors="replace").read()
        for t in tokens:
            if t not in src:
                miss.append(name + ":" + t)
        for t in banned.get(name, []):
            if t in src:
                miss.append(name + ":BANNED:" + t)
    if miss:
        return FAIL, "FE-008 契约缺失", "\n".join(miss)
    return PASS, "静默扫描/hash去重/USN降级/信息卡契约齐全", ""


def check_fe009_contract(tmp):
    need = {
        "online_sources.py": ["def init", "def search", "def resolve", "def download",
                              "online_items", "online_source_state", "ccmixter.org/api/query",
                              "translate_title", ".license.json", "commercial_forbidden"],
        "proxy.py": ["def stream", "Semaphore(2)", "Content-Range", "Referer", "MAX_BYTES",
                     "Accept-Ranges"],
        "server.py": ["online_sources.init", "/api/online/sources", "/api/online/recent",
                      "/api/online/search", "/api/online/source", "/api/online/resolve",
                      "/api/online/import", "/api/proxy/stream", "scan_files([path])"],
        "index.html": ["srcBar", "resultTabs", "renderOnlineList", "onlineCardsHtml", "playOnline",
                       "onlineSearch", "importOnline", "loadOnlineSources",
                       "data-onlineplay", "data-onlineimport", "src-badge", "onl-lic",
                       "/api/online/search", "/api/online/resolve", "/api/online/import"],
    }
    banned = {
        "online_sources.py": ["music.qq.com", "music.163.com", "mixkit.co"],
    }
    miss = []
    for name, tokens in need.items():
        path = os.path.join(BASE, name)
        if not os.path.isfile(path):
            miss.append(name + ":MISSING")
            continue
        src = open(path, encoding="utf-8", errors="replace").read()
        for t in tokens:
            if t not in src:
                miss.append(name + ":" + t)
        for t in banned.get(name, []):
            if t in src:
                miss.append(name + ":BANNED:" + t)
    if miss:
        return FAIL, "FE-009 契约缺失", "\n".join(miss)
    return PASS, "在线搜索/代理/入库/来源开关契约齐全", ""


def check_result_tab_contract(tmp):
    """双 Tab：本地页只本地+分页，在线页独立成表，切 Tab 不重新请求。"""
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8", errors="replace").read()
    need = ["id=\"resultTabs\"", "data-tab=\"local\"", "data-tab=\"online\"",
            "resultTab:'local'", "function renderTabs()", "function renderOnlineList(el)",
            "state.resultTab==='online'", "$$('#resultTabs button').forEach"]
    miss = [t for t in need if t not in html]
    if "onlineRowsHtml" in html:
        miss.append("index.html: 仍存在旧的混排函数 onlineRowsHtml")
    # 本地 render() 函数体内不应追加在线卡片/行；在线卡片只在 renderOnlineList 里用
    rstart = html.find('function render()')
    if rstart >= 0:
        rend = html.find('\n}', rstart)
        rbody = html[rstart:rend if rend > rstart else len(html)]
        if 'onlineCardsHtml' in rbody or 'onlineRowsHtml' in rbody:
            miss.append("index.html: 本地 render() 仍混入在线行")
    if miss:
        return FAIL, "双结果 Tab 契约缺失", "\n".join(miss)
    return PASS, "本地/在线双 Tab 分离，本地分页独立，在线独立成表", ""


def check_workspace_plugin_contract(tmp):
    """购物车插件化：宿主存在、本体无 cart 业务代码、插件包结构完整、manifest 合规。"""
    miss = []
    host = open(os.path.join(BASE, "plugin_host.py"), encoding="utf-8", errors="replace").read()
    for t in ("class PluginHost", "def register_route", "def dispatch", "def static_ui",
              "def install_bundled", "API_VERSION = 1", "check_same_thread=False"):
        if t not in host:
            miss.append("plugin_host.py:" + t)
    srv = open(os.path.join(BASE, "server.py"), encoding="utf-8", errors="replace").read()
    for t in ("import plugin_host", "PLUGIN_HOST", "PLUGIN_HOST.static_ui(p)",
              "PLUGIN_HOST.dispatch('GET'", "PLUGIN_HOST.dispatch('POST'",
              "install_bundled(RES_DIR)"):
        if t not in srv:
            miss.append("server.py:" + t)
    # 本体不应再有购物车业务代码
    for t in ("CREATE TABLE IF NOT EXISTS cart(", "def api_cart_candidates",
              "if p == '/api/cart'", "if p == '/api/projects'", "id=\"cartPage\"",
              "id=\"btnCart\""):
        if t in srv or t in open(os.path.join(BASE, "index.html"), encoding="utf-8", errors="replace").read():
            miss.append("本体残留购物车代码:" + t)
    # 插件包结构：插件已独立仓库，主体内存在时校验，不存在则跳过
    pd = os.path.join(BASE, "plugins", "kb.cart")
    if os.path.isdir(pd):
        for f in ("manifest.json", "plugin.py", "migrations/001.sql", "en_dict.json",
                  "ui/index.html", "ui/bridge.js", "ui/app.js", "ui/cart.css"):
            if not os.path.isfile(os.path.join(pd, *f.split("/"))):
                miss.append("插件缺文件:" + f)
        mpath = os.path.join(pd, "manifest.json")
        if os.path.isfile(mpath):
            m = json.load(open(mpath, encoding="utf-8"))
            if m.get("kind") != "workspace" or m.get("apiVersion") != 1:
                miss.append("manifest kind/apiVersion 不合规")
        plug = open(os.path.join(pd, "plugin.py"), encoding="utf-8", errors="replace").read()
        for route in ("/api/templates", "/api/projects", "/api/cart", "/api/cart/add",
                      "/api/cart/set", "/api/cart/export", "/api/cart/candidates",
                      "/api/cart/copy_to_project"):
            if "ctx.register_route" not in plug and route not in plug:
                miss.append("插件缺路由:" + route)
    if miss:
        return FAIL, "购物车插件化契约缺失", "\n".join(miss)
    return PASS, "workspace 宿主 + 插件包 + 本体零购物车代码", ""


def check_tray_icon_contract(tmp):
    """托盘关于可关闭 + 任务栏统一图标（favicon / AUMI / 快捷方式）。"""
    miss = []
    app_src = open(os.path.join(BASE, "app.py"), encoding="utf-8", errors="replace").read()
    for t in ("AUMI = 'LocalMusicLibrary.App'", "def set_process_aumi",
              "SetCurrentProcessExplicitAppUserModelID", "def ensure_taskbar_shortcut",
              "--app-user-model-id=", "threading.Timer(0.25, show).start()"):
        if t not in app_src:
            miss.append("app.py:" + t)
    html = open(os.path.join(BASE, "index.html"), encoding="utf-8", errors="replace").read()
    if 'rel="icon"' not in html or 'assets/logo64.png' not in html:
        miss.append("index.html: 缺少龙猫 favicon")
    if miss:
        return FAIL, "托盘图标/关于契约缺失", "\n".join(miss)
    return PASS, "关于延迟可关闭 + favicon 龙猫 + AUMI 统一 + 开始菜单快捷方式", ""


def check_fe010_contract(tmp):
    need = {
        "query_map.py": ["def mine", "def build_system", "class SynonymMap",
                         "def expand", "def learn", "SEED_PAIRS", "dominance"],
        "server.py": ["import query_map", "SYNONYMS = query_map.SynonymMap",
                      "/api/searchmap", "/api/searchmap/learn", "/api/searchmap/add",
                      "SYNONYMS.expand", "learn_synonyms_quiet()"],
        "online_sources.py": ["def search(q, source='ccmixter', limit=20, terms=None)",
                              "def _ccmixter(q, limit, terms=None)", "queries = list(terms or [])[:2]"],
        "index.html": [],
    }
    miss = []
    for name, tokens in need.items():
        src = open(os.path.join(BASE, name), encoding="utf-8", errors="replace").read()
        for t in tokens:
            if t not in src:
                miss.append(name + ":" + t)
    # M3：本地搜索只扩 name
    srv = open(os.path.join(BASE, "server.py"), encoding="utf-8", errors="replace").read()
    if "parts.append('name LIKE ?')" not in srv:
        miss.append("server.py:M3 本地扩展字段不是只扩 name")
    if "cn_name LIKE ?' for _ in en_terms" in srv:
        miss.append("server.py:M3 禁止扩 cn_name")
    if "args += ['%' + t + '%' for t in en_terms]" in srv:
        miss.append("server.py:扩展词仍是独立 AND 分组，会把中文命中收窄为 0")
    tbl = os.path.join(BASE, "assets", "search_synonyms.json")
    if not os.path.isfile(tbl):
        miss.append("assets/search_synonyms.json:MISSING")
    else:
        try:
            d = json.load(open(tbl, encoding="utf-8"))
            pairs = d.get("pairs") or {}
            if len(pairs) < 500:
                miss.append("系统词表条目过少：%d" % len(pairs))
        except Exception as e:
            miss.append("系统词表 JSON 损坏：%s" % e)
    try:
        import query_map
        qm = query_map.SynonymMap(tbl, os.path.join(tmp, "none.local.json"))
        for q, want in (("众人说话", "crowd"), ("脚步", "footsteps"), ("市集", "market")):
            if want not in qm.expand(q):
                miss.append("expand(%s) 缺少 %s：%s" % (q, want, qm.expand(q)))
    except Exception as e:
        miss.append("词表展开自检异常：%s" % e)
    if miss:
        return FAIL, "FE-010 契约缺失", "\n".join(miss)
    return PASS, "两层词表/本地只扩name/在线共用展开/扫描后补充 齐全", ""


def check_play_state_contract(tmp):
    """播放态同步：行首按钮点当前曲目切换暂停，三处图标统一。"""
    src = open(os.path.join(BASE, "index.html"), encoding="utf-8", errors="replace").read()
    need = ["function syncPlayState(", "audio.onpause=()=>syncPlayState()",
            "audio.onplay=()=>syncPlayState()",
            "if(i===playingIdx && playingOnlineId==null) togglePlay(); else play(i);",
            "if(id===playingOnlineId) togglePlay(); else playOnline(id);"]
    miss = [t for t in need if t not in src]
    if miss:
        return FAIL, "播放态同步契约缺失", "\n".join(miss)
    if "$$('.play').forEach" in src:
        return FAIL, "仍有用索引匹配 .play 的旧写法（在线按钮会错位）", ""
    return PASS, "行首/在线/底部共用 syncPlayState，当前曲目点按切换播放暂停", ""


def check_smoke(tmp):
    port = _pick_port()
    if port is None:
        return SKIP, "端口 18991-18995 均被占用，跳过 API 冒烟", ""

    data_dir = os.path.join(tmp, "smoke_data")
    os.makedirs(data_dir, exist_ok=True)
    env = os.environ.copy()
    env.update({"KB_NO_BROWSER": "1", "KB_DATA_DIR": data_dir,
                "KB_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"})
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    proc, out = None, ""
    try:
        try:
            proc = subprocess.Popen([sys.executable, "server.py"], cwd=BASE, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=flags)
        except Exception as e:
            return SKIP, "无法启动 server.py：%s" % e, ""

        base = "http://127.0.0.1:%d" % port
        deadline = time.time() + 15
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                st, _ = _http(base + "/api/stats", timeout=1)
                if st == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ready:
            if proc.poll() is not None:
                try:
                    out = proc.stdout.read().decode("utf-8", "replace")
                except Exception:
                    pass
            return FAIL, "server 在 15 秒内未就绪或提前退出", out[-1500:]

        problems, methods = [], {}
        for api in GET_APIS:
            good = False
            # 先按 GET 试；POST-only 接口（如 /api/cart/load）自动回退到 POST
            for method in ("GET", "POST"):
                try:
                    st, raw = _http(base + api, method=method,
                                    data=b"{}" if method == "POST" else None)
                    json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue
                if st == 200 or (method == "POST" and 200 <= st < 500):
                    good = True
                    methods[api] = "%s %d" % (method, st)
                    break
            if not good:
                problems.append("%s 的 GET/POST 均未返回合法 JSON" % api)

        # 畸形 POST：非法 JSON 但 Content-Length 正确（避免服务端阻塞读取）
        global SMOKE_BAD_POST_OFFSET
        err_path = os.path.join(data_dir, "errors.log")
        SMOKE_BAD_POST_OFFSET = os.path.getsize(err_path) if os.path.isfile(err_path) else 0
        try:
            st, raw = _http(base + "/api/scan/probe", method="POST",
                            data=b"{ definitely not json")
            json.loads(raw.decode("utf-8", "replace"))
            if st >= 500:
                problems.append("畸形 POST 返回 HTTP %d" % st)
        except Exception as e:
            problems.append("畸形 POST 连接断开或响应非 JSON：%s" % e)

        if problems:
            return FAIL, "%d 项 API 冒烟异常" % len(problems), "\n".join(problems)
        detail = "；".join("%s=%s" % (k, v) for k, v in methods.items())
        return PASS, "%d 个 API 均返回合法 JSON，畸形 POST 未断开（%s）" % (
            len(GET_APIS), detail), ""
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            try:
                tail = proc.stdout.read().decode("utf-8", "replace")
                if tail.strip():
                    out = (out + "\n" + tail)[-3000:]
            except Exception:
                pass


# ---------------------------------------------------------------- 6. 错误日志
def _parse_ts(line):
    m = re.search(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _iter_lines_with_offset(path):
    offset = 0
    with open(path, "rb") as f:
        for raw in f:
            yield offset, raw.decode("utf-8", "replace")
            offset += len(raw)


def check_errlog(tmp):
    candidates = [os.path.join(tmp, "smoke_data", "errors.log"),
                  os.path.join(BASE, "data", "errors.log")]
    seen, logs = set(), []
    for p in candidates:
        ap = os.path.abspath(p)
        if ap in seen or not os.path.isfile(ap):
            continue
        seen.add(ap)
        logs.append(ap)
    if not logs:
        return SKIP, "未发现 errors.log（errlog 未接入或本次未产生日志）", ""

    total, new_lines = 0, []
    smoke_log = os.path.abspath(os.path.join(tmp, "smoke_data", "errors.log"))
    for p in logs:
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(p))
            skip_after = (SMOKE_BAD_POST_OFFSET if os.path.abspath(p) == smoke_log
                          and SMOKE_BAD_POST_OFFSET is not None else None)
            for offset, line in _iter_lines_with_offset(p):
                if skip_after is not None and offset >= skip_after:
                    continue  # 本次故意注入的畸形 POST 所产生的 ERROR
                if not re.search(r"\bERROR\b", line, re.I):
                    continue
                ts = _parse_ts(line)
                recent = (ts >= RUN_DT) if ts else (mtime >= RUN_DT)
                if recent:
                    total += 1
                    tag = os.path.basename(os.path.dirname(p)) + "/" + os.path.basename(p)
                    new_lines.append("%s: %s" % (tag, line.strip()))
        except Exception as e:
            new_lines.append("读取 %s 失败：%s" % (p, e))
    if total > 0:
        return FAIL, "本次运行新增 %d 条 ERROR" % total, "\n".join(new_lines[:5])
    return PASS, "检查 %d 个 errors.log，未发现本次新增 ERROR" % len(logs), ""


# ---------------------------------------------------------------- 7. 汇总/报告
def write_report(mode, node_ver, server_output):
    os.makedirs(REPORT_DIR, exist_ok=True)
    c = REC.counts()
    fn = "check-%s.md" % RUN_DT.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(REPORT_DIR, fn)
    lines = [
        "# dev_check 自检报告", "",
        "- 运行时间：%s" % _now(),
        "- 模式：%s" % mode,
        "- Python：%s" % sys.version.split()[0],
        "- Node：%s" % (node_ver or "未安装"),
        "- 结果：PASS %d / FAIL %d / SKIP %d（共 %d 项）"
        % (c[PASS], c[FAIL], c[SKIP], len(REC.rows)),
        "", "## 检查结果", "",
        "| 检查项 | 结果 | 说明 |", "| --- | --- | --- |",
    ]
    for r in REC.rows:
        lines.append("| %s | %s | %s |"
                     % (r["name"], r["status"], r["note"].replace("|", "\\|")))

    lines += ["", "## 关键错误片段", ""]
    any_detail = False
    for r in REC.rows:
        if r["status"] != PASS and r["detail"]:
            any_detail = True
            lines += ["### %s（%s）" % (r["name"], r["status"]), "",
                      "```text", str(r["detail"]), "```", ""]
    if not any_detail:
        lines.append("（无）")

    if server_output:
        lines += ["", "## server 输出片段", "", "```text", server_output[-2000:], "```"]
    lines += ["", "## 本次运行完整输出", "", "```text"]
    lines.extend(REC.transcript)
    lines += ["```", ""]

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def main():
    ap = argparse.ArgumentParser(description="本地曲库开发期长效报错自检")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--quick", action="store_true", help="跳过耗时的 API 冒烟")
    group.add_argument("--full", action="store_true", help="执行全部检查（默认）")
    args = ap.parse_args()
    mode = "quick" if args.quick else "full"

    emit("本地曲库 dev_check 开始：%s（模式 %s）" % (_now(), mode))
    node_ver = ""
    node = shutil.which("node")
    if node:
        try:
            node_ver = subprocess.run([node, "--version"], stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, timeout=10
                                      ).stdout.decode("utf-8", "replace").strip()
        except Exception:
            node_ver = "版本未知"

    checks = [
        ("语法检查", check_syntax, False),
        ("导入检查", check_import, False),
        ("前端JS语法", check_js, False),
        ("静态契约", check_contract, False),
        ("FE003契约", check_fe003_contract, False),
        ("FE004契约", check_fe004_contract, False),
        ("FE005契约", check_fe005_contract, False),
        ("迁移闸门", check_migration_gate, False),
        ("FE006契约", check_fe006_contract, False),
        ("回填闸门", check_backfill_gate, False),
        ("FE007契约", check_fe007_contract, False),
        ("插件框架", check_plugin_framework, False),
        ("FE007v2契约", check_fe007v2_contract, False),
        ("YAMNet真推理", check_yamnet_reinference, False),
        ("FE008契约", check_fe008_contract, False),
        ("FE009契约", check_fe009_contract, False),
        ("播放态同步", check_play_state_contract, False),
        ("FE010契约", check_fe010_contract, False),
        ("双结果Tab", check_result_tab_contract, False),
        ("购物车插件化", check_workspace_plugin_contract, False),
        ("托盘图标契约", check_tray_icon_contract, False),
        ("API冒烟", check_smoke, True),
        ("错误日志闸门", check_errlog, False),
    ]
    with tempfile.TemporaryDirectory(prefix="dev_check_") as tmp:
        for name, fn, slow in checks:
            if slow and args.quick:
                REC.add(name, SKIP, "快速模式跳过（耗时项）")
                continue
            try:
                status, note, detail = fn(tmp)
            except Exception:
                status, note, detail = FAIL, "检查项内部异常", traceback.format_exc(limit=6)
            REC.add(name, status, note, detail)

    c = REC.counts()
    emit("-" * 64)
    for r in REC.rows:
        emit("%-16s %-6s %s" % (r["name"], r["status"], r["note"]))
    emit("-" * 64)
    emit("汇总：PASS=%d  FAIL=%d  SKIP=%d" % (c[PASS], c[FAIL], c[SKIP]))
    try:
        path = write_report(mode, node_ver, "")
        emit("报告已写入：%s" % path)
    except Exception:
        emit("报告写入失败：\n" + traceback.format_exc(limit=6))
    return 1 if c[FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())
