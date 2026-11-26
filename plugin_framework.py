# -*- coding: utf-8 -*-
"""FE-007 插件框架（本体侧，零重型依赖）。

本体与插件只通过 JSON 文件 + 子进程通信（Spec §1.3 / INV-2）：
  本体写 request.json  ->  插件进程读
  插件写 result.json   ->  本体读
  进度写 progress.json

本模块刻意不 import server / numpy / torch / onnxruntime 等，
保证本体 onefile 包体不被污染（INV-1）。

异常约定：
  - parse_manifest / run_plugin 内部吞掉异常，返回结构化结果，绝不抛给本体；
  - 其余 DB 函数由 server.py 的 do_GET/do_POST 兜底包装器记录 errlog.log。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

# ---------------------------------------------------------------- 数据目录
# 与 server.py 的 DATA_DIR 计算规则保持一致（KB_DATA_DIR -> 脚本目录/data）。
BASE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = (os.path.dirname(os.path.abspath(sys.executable))
           if getattr(sys, 'frozen', False) else BASE)
DATA_DIR = os.environ.get('KB_DATA_DIR') or os.path.join(APP_DIR, 'data')
CFG_PATH = os.path.join(DATA_DIR, 'config.json')
DEFAULT_PLUGINS_DIR = os.path.join(DATA_DIR, 'plugins')

# ---------------------------------------------------------------- manifest
# Spec §1.2 同构 schema 的必填字段集（两个插件完全一致）。
MANIFEST_REQUIRED = (
    'id', 'name', 'version', 'type', 'entry', 'runtime',
    'model', 'labels', 'label_space', 'requires_gpu', 'timeout_ms',
)

# v2.0 引擎配置（Spec §11.3）：一个引擎一个 engines/<id>.json。
ENGINE_DIR = 'engines'
ADAPTER_DIR = 'adapters'
# 在线引擎 request_format 合法取值（Spec §11.3）。
ONLINE_REQUEST_FORMATS = ('audio_b64', 'multipart', 'url')
# 视为「在线」引擎的适配器名前缀（其余按本地引擎判定）。
ONLINE_ADAPTER_PREFIXES = ('online', 'http')
# 引擎配置可写字段与基础类型（update_engine_config 用；防止把配置写坏）。
ENGINE_PATCH_RULES = {
    'enabled': bool, 'name': str, 'adapter': str, 'model': str,
    'labels': str, 'runtime': str, 'label_space': str,
    'sample_rate': int, 'timeout_ms': int,
    'endpoint': str, 'auth_header': str, 'request_format': str,
    'response_path': str,
}
# 引擎配置中不允许外部改写的字段（id 是文件名契约，ready 是发现时计算结果）。
ENGINE_IMMUTABLE = ('id', 'ready', 'missing')

# 统一分类名：tags 仅含一个分类名视为「未明确标签」（FR-09）。
CATEGORY_NAMES = {'配乐', '人声', '交通', '环境', '音效', '动物', '其他'}

# 编码型文件名判据（与 server.py FE-006 一致）：采样率括号残留 + 纯数字/字母1-4+数字1-4。
_SR_RESIDUE = re.compile(r'[\(\[]\s*\d{2,6}\s*(?:[.,]\d+)?\s*(?:k?hz)?\s*[\)\]]', re.I)
_CODE_BODY = re.compile(r'^(?:\d+|[A-Za-z]{1,4}\d{1,4})$')


def _code_body(fn):
    return _SR_RESIDUE.sub('', os.path.splitext(fn or '')[0]).strip()


def _is_code_name(fn):
    return bool(_CODE_BODY.match(_code_body(fn)))


# ---------------------------------------------------------------- Python 解释器探测（frozen 插件执行）
_py_cache = None


def find_python_exe(runtime_dir=None):
    """找到一个能执行插件 runtime 的 CPython 解释器绝对路径，找不到返回 ''。

    背景：PyInstaller onefile 下 sys.executable 是 GUI 主程序，不能执行插件脚本。
    关键：插件 runtime 的 numpy/ai_edge_litert 是特定 cp3xx ABI 的 .pyd，
    解释器必须 ABI 匹配，否则 import 失败（曾误选 3.11 导致 cp313 runtime 加载失败）。
    因此：收集所有候选解释器，逐个用 runtime_dir 做 `import numpy` 实测，第一个成功者胜出。

    候选来源优先级：config.python_exe > 当前(non-frozen)解释器 > py launcher >
    PATH > LOCALAPPDATA 常见路径 > WorkBuddy binaries > C:\\Python3xx。
    """
    global _py_cache
    key = runtime_dir or ''
    if _py_cache is not None and isinstance(_py_cache, dict):
        if key in _py_cache:
            return _py_cache[key]
    else:
        _py_cache = {}

    flags = 0x08000000 if sys.platform == 'win32' else 0

    def _run_test(path):
        """返回 (version_tuple, abi_ok)。abi_ok 表示能 import runtime 里的 numpy。"""
        if not path or not os.path.isfile(path):
            return None, False
        try:
            env = os.environ.copy()
            if runtime_dir:
                env['PYTHONPATH'] = runtime_dir + os.pathsep + (env.get('PYTHONPATH') or '')
            code = 'import sys;v="%d.%d"%sys.version_info[:2];'
            if runtime_dir:
                code += '\ntry:\n import numpy; ok="1"\nexcept Exception: ok="0"'
            else:
                code += '\nok="1"'
            code += '\nprint(v+":"+ok)'
            cp = subprocess.run([path, '-c', code], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=12, creationflags=flags)
            if cp.returncode != 0:
                return None, False
            out = cp.stdout.decode('utf-8', 'replace').strip().split(':')
            if len(out) < 2:
                return None, False
            vt = tuple(int(x) for x in out[0].split('.')[:2])
            return vt, (out[1] == '1')
        except Exception:
            return None, False

    candidates = []  # 有序去重

    def add(p):
        if p and p not in candidates:
            candidates.append(p)

    # 1) 配置显式指定
    try:
        add(str(_load_config().get('python_exe') or '').strip().strip('"'))
    except Exception:
        pass
    # 2) 当前解释器（非 frozen 时最可靠）
    if not getattr(sys, 'frozen', False):
        add(sys.executable)
        add(getattr(sys, '_base_executable', ''))
    # 3) py launcher
    if sys.platform == 'win32':
        for tag in ('-3.13', '-3.12', '-3.11', '-3.10', ''):
            try:
                cp = subprocess.run(['py', tag, '-c', 'import sys;print(sys.executable)'],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=6, creationflags=flags)
                if cp.returncode == 0:
                    add(cp.stdout.decode('utf-8', 'replace').strip())
            except Exception:
                continue
    # 4) PATH
    for name in ('python3', 'python'):
        add(shutil.which(name))
    # 5) LOCALAPPDATA 常见安装路径（按版本新→旧）
    base = os.environ.get('LOCALAPPDATA') or ''
    for vd in ('Python313', 'Python312', 'Python311', 'Python310'):
        add(os.path.join(base, 'Programs', 'Python', vd, 'python.exe'))
    # 6) WorkBuddy 内置 binaries（本产品常见运行环境）
    wb = os.path.join(os.path.expanduser('~'), '.workbuddy', 'binaries', 'python', 'versions')
    if os.path.isdir(wb):
        for vd in sorted(os.listdir(wb), reverse=True):
            add(os.path.join(wb, vd, 'python.exe'))
    # 7) C:\Python3xx
    for vd in ('Python313', 'Python312', 'Python311', 'Python310'):
        add(os.path.join('C:\\', vd, 'python.exe'))

    # 逐个实测：优先 ABI 匹配（能 import numpy），其次版本号高的兜底
    best_abi, best_ver = '', (0, 0)
    for p in candidates:
        vt, abi_ok = _run_test(p)
        if vt is None:
            continue
        if vt < (3, 10):
            continue
        if abi_ok:
            # 第一个 ABI 匹配且版本 >=3.10 的即选用（候选已按优先级排序）
            _py_cache[key] = p
            return p
        if vt > best_ver:
            best_ver, best_abi = vt, p
    _py_cache[key] = best_abi
    return best_abi


# ---------------------------------------------------------------- 内部工具
def _load_config():
    """读 config.json；坏文件按空字典处理，不影响扫描。"""
    try:
        with open(CFG_PATH, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _manifest_file(path):
    """path 可传目录或 manifest.json 文件路径。"""
    if os.path.isdir(path):
        return os.path.join(path, 'manifest.json')
    return path


def _read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _ensure_suggested_column(con):
    cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
    if 'suggested_tags' not in cols:
        con.execute("ALTER TABLE files ADD COLUMN suggested_tags TEXT DEFAULT ''")


# ---------------------------------------------------------------- 1. manifest 解析
def parse_manifest(path):
    """读并校验 manifest.json。

    返回 (manifest_dict, missing_list)。坏 manifest 不抛异常：
      - 文件不存在 / JSON 损坏 -> ({}, ['manifest'])
      - 必填字段缺失或为空 -> missing 中列出字段名
    """
    fp = _manifest_file(path)
    missing = []
    if not fp or not os.path.isfile(fp):
        return {}, ['manifest']
    data = _read_json(fp, None)
    if not isinstance(data, dict):
        return {}, ['manifest']
    for key in MANIFEST_REQUIRED:
        val = data.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            missing.append(key)
    # 基本类型/取值校验（宽松：只拦明显错误，避免误伤合法插件）
    if 'type' not in missing and str(data.get('type')).strip() != 'tagger':
        missing.append('type')
    if 'timeout_ms' not in missing:
        try:
            int(data['timeout_ms'])
        except (TypeError, ValueError):
            missing.append('timeout_ms')
    return data, missing


# ---------------------------------------------------------------- 2. 插件发现
def discover_plugins(plugins_dir=None):
    """扫描插件根目录，返回同构的插件描述列表。

    就绪判定（Spec §1.2 + §9）：manifest 合法 + entry 存在 + model 文件存在 + selftest 可用。
    缺模型 -> ready=False 且 missing 含 'model'；目录不存在 -> []（不崩）。
    """
    root = plugins_dir or DEFAULT_PLUGINS_DIR
    out = []
    if not root or not os.path.isdir(root):
        return out
    enabled_map = (_load_config().get('plugins_enabled') or {})
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir):
            continue
        manifest, missing = parse_manifest(pdir)
        entry = str(manifest.get('entry') or '')
        model = str(manifest.get('model') or '')
        labels = str(manifest.get('labels') or '')
        entry_path = os.path.join(pdir, entry) if entry else ''
        model_path = os.path.join(pdir, model) if model else ''

        if entry and not os.path.isfile(entry_path):
            missing = list(missing) + ['entry']
        # model 允许标记「内置」时不查文件；否则必须有真实权重文件（§9 缺则 not-ready）。
        if model and model not in ('内置', 'builtin', 'built-in', 'none', 'None'):
            if not os.path.exists(model_path):
                missing = list(missing) + ['model']
        # selftest 协议：入口源码中出现 selftest 视为可用（§9 可验收性保障）。
        selftest_ok = False
        if entry and os.path.isfile(entry_path):
            try:
                with open(entry_path, 'r', encoding='utf-8', errors='replace') as f:
                    selftest_ok = 'selftest' in f.read().lower()
            except OSError:
                selftest_ok = False
        if not selftest_ok and entry and os.path.isfile(entry_path):
            missing = list(missing) + ['selftest']
        # labels 允许「内置」，只有给了相对路径且文件缺失时才标记。
        if labels and labels not in ('内置', 'builtin', 'none', 'None'):
            if not os.path.exists(os.path.join(pdir, labels)):
                missing = list(missing) + ['labels']

        pid = str(manifest.get('id') or name)
        ready = not missing
        try:
            timeout_ms = int(manifest.get('timeout_ms') or 30000)
        except (TypeError, ValueError):
            timeout_ms = 30000
        out.append({
            'id': pid,
            'name': str(manifest.get('name') or name),
            'type': str(manifest.get('type') or ''),
            'version': str(manifest.get('version') or ''),
            'ready': ready,
            'missing': missing,
            'enabled': bool(enabled_map.get(pid, False)),
            'entry': entry,
            'model': model,
            'labels': labels,
            'label_space': str(manifest.get('label_space') or ''),
            'runtime': str(manifest.get('runtime') or ''),
            'timeout_ms': timeout_ms,
            # v2.0：单插件多引擎时附引擎子列表；旧双插件目录为 []，调用方不受影响。
            'engines': discover_engines(pdir),
            'dir': pdir,  # 内部字段：供 server.py 定位插件目录，前端可忽略
        })
    return out


# ---------------------------------------------------------------- 2b. 引擎发现（v2.0 / Spec §11.3）
def _is_online_engine(data):
    """按 adapter 名判定在线引擎；宽松配置下给了 endpoint 也可识别。"""
    adapter = str(data.get('adapter') or '').strip().lower()
    if any(adapter.startswith(p) for p in ONLINE_ADAPTER_PREFIXES):
        return True
    return (bool(str(data.get('endpoint') or '').strip())
            and not str(data.get('model') or '').strip())


def discover_engines(plugin_dir):
    """v2.0：扫描 <plugin_dir>/engines/*.json，返回引擎描述列表（Spec §11.3）。

    ready 判定（不实际探测网络）：
      - 本地引擎：model 文件存在 + adapters/<adapter>.py 存在；
      - 在线引擎：endpoint 非空 + adapters/<adapter>.py 存在 + request_format 合法。
    坏 JSON / 缺项都不崩：缺项进 missing，坏配置保留一个标 missing 的可见条目。
    """
    out = []
    if not plugin_dir or not os.path.isdir(plugin_dir):
        return out
    edir = os.path.join(plugin_dir, ENGINE_DIR)
    if not os.path.isdir(edir):
        return out
    try:
        names = sorted(n for n in os.listdir(edir)
                       if n.lower().endswith('.json')
                       and os.path.isfile(os.path.join(edir, n)))
    except OSError:
        return out
    base = {
        'id': '', 'name': '', 'adapter': '', 'enabled': False, 'ready': False,
        'missing': [], 'model': '', 'labels': '', 'runtime': '',
        'sample_rate': 0, 'label_space': '', 'timeout_ms': 30000,
        'endpoint': '', 'auth_header': '', 'request_format': '',
        'response_path': '', 'online': False,
        'dir': plugin_dir, 'config_path': '',
    }
    for fn in names:
        cfg_path = os.path.join(edir, fn)
        data = _read_json(cfg_path, None)
        if not isinstance(data, dict):
            bad = dict(base)
            bad.update(id=fn[:-5], name=fn[:-5], missing=['engine_config'],
                       config_path=cfg_path)
            out.append(bad)
            continue
        eid = str(data.get('id') or fn[:-5]).strip() or fn[:-5]
        adapter = str(data.get('adapter') or '').strip()
        model = str(data.get('model') or '').strip()
        labels = str(data.get('labels') or '').strip()
        endpoint = str(data.get('endpoint') or '').strip()
        request_format = str(data.get('request_format') or '').strip().lower()
        online = _is_online_engine(data)
        missing = []

        # 适配器文件两类引擎都要求存在。
        if not adapter:
            missing.append('adapter')
        elif not os.path.isfile(os.path.join(plugin_dir, ADAPTER_DIR, adapter + '.py')):
            missing.append('adapter')

        if online:
            if not endpoint:
                missing.append('endpoint')
            if request_format not in ONLINE_REQUEST_FORMATS:
                missing.append('request_format')
        else:
            # 本地引擎只按 model + adapter 判定（labels 只作展示，不影响 ready）。
            if not model:
                missing.append('model')
            elif model not in ('内置', 'builtin', 'built-in', 'none', 'None'):
                if not os.path.exists(os.path.join(plugin_dir, model)):
                    missing.append('model')

        try:
            timeout_ms = int(data.get('timeout_ms') or 30000)
        except (TypeError, ValueError):
            timeout_ms = 30000
        try:
            sample_rate = int(data.get('sample_rate') or 0)
        except (TypeError, ValueError):
            sample_rate = 0

        out.append({
            'id': eid,
            'name': str(data.get('name') or eid),
            'adapter': adapter,
            'enabled': bool(data.get('enabled', False)),
            'ready': not missing,
            'missing': missing,
            'model': model,
            'labels': labels,
            'runtime': str(data.get('runtime') or ''),
            'sample_rate': sample_rate,
            'label_space': str(data.get('label_space') or ''),
            'timeout_ms': timeout_ms,
            'endpoint': endpoint,
            'auth_header': str(data.get('auth_header') or ''),
            'request_format': request_format,
            'response_path': str(data.get('response_path') or ''),
            'online': online,
            'dir': plugin_dir,
            'config_path': cfg_path,
        })
    return out


def update_engine_config(plugin_dir, engine_id, patch):
    """v2.0（Spec §11.6）：合并 patch 写回 engines/<id>.json，返回 (ok, error)。

    仅接受 ENGINE_PATCH_RULES 中的字段并做基础类型校验；id/ready/missing 不可写。
    写回用同目录临时文件 + os.replace，避免半写坏配置。
    """
    eid = str(engine_id or '').strip()
    if (not eid or eid in ('.', '..') or os.path.basename(eid) != eid
            or '/' in eid or '\\' in eid):
        return False, '引擎 id 非法'
    if not plugin_dir or not os.path.isdir(plugin_dir):
        return False, '插件目录不存在'
    cfg_path = os.path.join(plugin_dir, ENGINE_DIR, eid + '.json')
    if not os.path.isfile(cfg_path):
        return False, '引擎配置不存在：%s' % eid
    data = _read_json(cfg_path, None)
    if not isinstance(data, dict):
        return False, '引擎配置损坏：%s' % eid
    if not isinstance(patch, dict) or not patch:
        return False, '没有可更新的配置'

    update = {}
    for key, val in patch.items():
        if key in ENGINE_IMMUTABLE:
            return False, '字段 %s 不可修改' % key
        rule = ENGINE_PATCH_RULES.get(key)
        if rule is None:
            return False, '不支持的字段：%s' % key
        if key == 'enabled':
            if isinstance(val, bool):
                nv = val
            elif isinstance(val, (int, float)) and val in (0, 1):
                nv = bool(val)
            elif isinstance(val, str) and val.strip().lower() in (
                    'true', '1', 'yes', 'on', 'false', '0', 'no', 'off'):
                nv = val.strip().lower() in ('true', '1', 'yes', 'on')
            else:
                return False, '字段 enabled 必须是布尔值'
        elif rule is int:
            if isinstance(val, bool):
                return False, '字段 %s 必须是整数' % key
            try:
                nv = int(val)
            except (TypeError, ValueError):
                return False, '字段 %s 必须是整数' % key
            if nv < 0:
                return False, '字段 %s 不能为负数' % key
        else:
            if val is None:
                nv = ''
            elif isinstance(val, str):
                nv = val
            elif isinstance(val, (int, float)):
                nv = str(val)
            else:
                return False, '字段 %s 必须是字符串' % key
        update[key] = nv

    data.update(update)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.engine_', suffix='.json',
                                   dir=os.path.dirname(cfg_path))
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, cfg_path)
        tmp = None
        return True, ''
    except Exception as ex:
        return False, '写回引擎配置失败：%s' % ex
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------- 3. result.json 协议解析
def parse_result_json(path):
    """校验插件写出的 result.json，返回 (results, errors, selftest_flag)。

    结构：{"ok":true,"results":[{"id":1,"tags":[{"name","score","source"}]}],"errors":[]}
    非法项跳过并记入 errors；文件缺失/损坏返回 ([], ['...'], False)，不抛异常。
    """
    data = _read_json(path, None)
    if not isinstance(data, dict):
        return [], ['result.json 缺失或不是 JSON 对象'], False
    selftest = bool(data.get('selftest', False))
    errors = []
    for e in (data.get('errors') or []):
        if isinstance(e, (str, int, float)):
            errors.append(str(e))
    results = []
    for item in (data.get('results') or []):
        if not isinstance(item, dict):
            errors.append('result 项结构非法')
            continue
        try:
            fid = int(item.get('id'))
        except (TypeError, ValueError):
            errors.append('result 项缺少合法 id')
            continue
        tags = []
        for t in (item.get('tags') or []):
            if not isinstance(t, dict):
                continue
            name = str(t.get('name') or '').strip()
            if not name:
                continue
            try:
                score = float(t.get('score', 0))
            except (TypeError, ValueError):
                score = 0.0
            source = str(t.get('source') or '').strip()
            tags.append({'name': name, 'score': score, 'source': source})
        results.append({'id': fid, 'tags': tags})
    if data.get('ok') is False and not errors:
        errors.append('插件返回 ok=false')
    return results, errors, selftest


# ---------------------------------------------------------------- 4. 子进程调用
def run_plugin(plugin_dir, files, labels=None, device='auto', topk=5,
               timeout_ms=30000, selftest=False, engine=None):
    """按 §1.3 协议调用一个插件（v2.0：可指定 engine 分发到对应适配器）。

    engine 为引擎 id 时写进 request.json 的 engine 字段；缺省不写，插件用默认引擎。
    其余协议不变。返回 (results_list, errors_list, selftest_flag)，异常转成 errors。
    """
    results, errors, selftest_flag = [], [], False
    tmp = None
    try:
        manifest, missing = parse_manifest(plugin_dir)
        entry = str(manifest.get('entry') or '')
        if not entry or 'entry' in missing:
            return [], ['插件缺少合法 entry：%s' % (entry or '(空)')], False
        entry_path = os.path.join(plugin_dir, entry)
        if not os.path.isfile(entry_path):
            return [], ['插件入口不存在：%s' % entry_path], False

        tmp = tempfile.mkdtemp(prefix='fe007_')
        req_path = os.path.join(tmp, 'request.json')
        res_path = os.path.join(tmp, 'result.json')
        prog_path = os.path.join(tmp, 'progress.json')
        request = {
            'files': [{'id': f.get('id'), 'path': f.get('path') or '',
                       'ext': f.get('ext') or ''} for f in (files or [])],
            'labels': list(labels or []),
            'device': device or 'auto',
            'topk': int(topk or 5),
        }
        # v2.0：显式引擎写入 request.json；缺省不写，插件走默认引擎（向后兼容）。
        if engine:
            request['engine'] = str(engine)
        if selftest:
            request['selftest'] = True
        with open(req_path, 'w', encoding='utf-8') as f:
            json.dump(request, f, ensure_ascii=False)
        with open(prog_path, 'w', encoding='utf-8') as f:
            json.dump({'done': 0, 'total': len(request['files'])}, f)

        env = os.environ.copy()
        runtime_dir = os.path.join(plugin_dir, 'runtime')
        env['PYTHONPATH'] = runtime_dir + os.pathsep + (env.get('PYTHONPATH') or '')
        # frozen 下 sys.executable 是 GUI 主程序，不能执行 .py 插件；必须找真正的 Python。
        # 传 runtime_dir 让探测用 `import numpy` 实测 ABI，避免误选版本不匹配的解释器。
        if getattr(sys, 'frozen', False):
            py = find_python_exe(runtime_dir)
            if not py:
                return [], ['未找到可用的 Python 解释器（需 3.10+）：自动打标依赖本机 Python，'
                            '请在设置页 python_exe 指定 python.exe 路径'], False
            argv = [py, entry_path, req_path, res_path, prog_path]
        else:
            argv = [sys.executable, entry_path, req_path, res_path, prog_path]
        if selftest:
            argv.append('--selftest')
        flags = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
        try:
            cp = subprocess.run(
                argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=max(1, int(timeout_ms or 30000) / 1000.0),
                creationflags=flags)
            if cp.returncode != 0:
                tail = (cp.stdout or b'').decode('utf-8', 'replace')[-500:]
                errors.append('插件退出码 %d：%s' % (cp.returncode, tail))
        except subprocess.TimeoutExpired as te:
            errors.append('插件执行超时（%sms）' % timeout_ms)
            tail = (te.stdout or b'') if isinstance(te.stdout, bytes) else b''
            if tail:
                errors.append('超时前输出：%s' % tail.decode('utf-8', 'replace')[-300:])
        except Exception as ex:
            errors.append('插件进程启动失败：%s' % ex)

        if os.path.isfile(res_path):
            r, e, sf = parse_result_json(res_path)
            results.extend(r)
            errors.extend(e)
            selftest_flag = selftest_flag or sf
        elif not errors:
            errors.append('插件未写出 result.json')
        return results, errors, selftest_flag
    except Exception as ex:
        return [], ['调用插件异常：%s' % ex], False
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 5. 结果融合（FR-08）
def _iter_tags(x):
    """把多种输入形态归一成 tag 字典流：result 顶层 / results 项 / tags 项 / 纯 tag。"""
    if isinstance(x, dict):
        if 'results' in x:
            for r in (x.get('results') or []):
                yield from _iter_tags(r)
        elif 'tags' in x:
            for t in (x.get('tags') or []):
                yield from _iter_tags(t)
        elif 'name' in x:
            yield x
    elif isinstance(x, (list, tuple)):
        for it in x:
            yield from _iter_tags(it)


def merge_results(per_plugin_results, topk=8):
    """双/多插件结果融合：同名取高 score 且 sources 合并去重，按 score 降序取前 topk。

    per_plugin_results 接受以下任意组合（便于调用方直接传 run_plugin 的返回值）：
      - [[tag, ...], [tag, ...]]                 各插件的 tags 列表
      - [[{id,tags:[...]}, ...], [...]]          各插件的 results 列表
      - [{'results':[{id,tags:[...]}]}, ...]      各插件的 result.json 对象
    返回 [{name, score, sources:[...]}, ...]。
    """
    merged = {}  # name -> {'score':float, 'sources':[str]}
    try:
        topk = int(topk)
    except (TypeError, ValueError):
        topk = 8
    for tag in _iter_tags(per_plugin_results):
        if not isinstance(tag, dict):
            continue
        name = str(tag.get('name') or '').strip()
        if not name:
            continue
        try:
            score = float(tag.get('score', 0))
        except (TypeError, ValueError):
            score = 0.0
        source = str(tag.get('source') or '').strip()
        cur = merged.get(name)
        if cur is None:
            merged[name] = {'score': score, 'sources': [source] if source else []}
        else:
            cur['score'] = max(cur['score'], score)
            if source and source not in cur['sources']:
                cur['sources'].append(source)
    out = [{'name': n, 'score': v['score'], 'sources': v['sources']}
           for n, v in merged.items()]
    out.sort(key=lambda x: (-x['score'], x['name']))
    return out[:max(0, topk)]


# ---------------------------------------------------------------- 6. 未明确标签筛选（FR-09）
def is_label_sparse(row):
    """tags 为空或仅一个分类名 AND manual=0 AND (cn_name 空或编码型)。"""
    try:
        manual = int(row['manual'] or 0)
    except (KeyError, TypeError, ValueError):
        manual = 0
    if manual != 0:
        return False
    try:
        tags_raw = row['tags'] or ''
    except (KeyError, TypeError):
        tags_raw = ''
    parts = [t.strip() for t in str(tags_raw).split(',') if t.strip()]
    if parts and not (len(parts) == 1 and parts[0] in CATEGORY_NAMES):
        return False
    try:
        cn = str(row['cn_name'] or '').strip()
    except (KeyError, TypeError):
        cn = ''
    if cn and not _is_code_name(cn):
        return False
    return True


# ---------------------------------------------------------------- 7. 落库与采纳
def write_suggestions(db_path, merged_by_id):
    """只写 suggested_tags，且仅更新 manual=0 的记录（INV-3）。返回更新条数。"""
    con = sqlite3.connect(db_path)
    try:
        _ensure_suggested_column(con)
        n = 0
        for fid, tags in (merged_by_id or {}).items():
            payload = json.dumps(tags or [], ensure_ascii=False)
            cur = con.execute(
                "UPDATE files SET suggested_tags=? WHERE id=? AND COALESCE(manual,0)=0",
                (payload, fid))
            n += cur.rowcount if cur.rowcount > 0 else 0
        con.commit()
        return n
    finally:
        con.close()


def accept_suggestion(db_path, id, tag_names):
    """采纳建议：tags 追加去重 -> manual=1 -> suggested_tags 清空（FR-11）。"""
    if isinstance(tag_names, str):
        tag_names = [t.strip() for t in tag_names.split(',') if t.strip()]
    else:
        tag_names = [str(t).strip() for t in (tag_names or []) if str(t).strip()]
    con = sqlite3.connect(db_path)
    try:
        _ensure_suggested_column(con)
        row = con.execute('SELECT tags FROM files WHERE id=?', (id,)).fetchone()
        if not row:
            return False
        cur = [x.strip() for x in (row[0] or '').split(',') if x.strip()]
        for t in tag_names:
            if t not in cur:
                cur.append(t)
        con.execute("UPDATE files SET tags=?, manual=1, suggested_tags='' WHERE id=?",
                    (','.join(cur), id))
        con.commit()
        return True
    finally:
        con.close()
