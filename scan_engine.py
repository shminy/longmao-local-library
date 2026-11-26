# -*- coding: utf-8 -*-
"""
扫描引擎 · 一条链完成建库
  探测(plan) → 建索引(index) → 读音频参数(meta) → 智能标注(tag) → 整理(clean)

设计要点
- 探测只做 stat，不打开文件，用于提前给出文件数 / 体量 / 预计耗时
- 探测结果缓存文件清单，正式扫描直接复用，不再二次遍历磁盘
- 真增量：(size, mtime) 判断新增/修改，未变文件只更新扫描代次
- seen_gen 标记本轮见到的记录，结束把没见到的置 missing=1（不硬删，保住手工标注）
- 手工改过标注（manual=1）的记录，重扫时不被自动结果覆盖
- 全程可取消，进度 / 速度 / 剩余时间每 0.2 秒刷新
"""
import os
import sys
import json
import time
import hashlib
import sqlite3
import threading
import errlog
import audio_sniff  # 共享魔数判据单一事实源：源头守门与存量清理共用

# ---------------------------------------------------------------- 常量
AUDIO_EXTS = {'.wav', '.mp3', '.flac', '.aif', '.aiff', '.m4a',
              '.aac', '.ogg', '.wma', '.ape', '.opus', '.mp4'}

# FE-005 媒体分层：ext → media_type 的单一映射（与 migrate_media_type.py 一致）
VIDEO_EXTS = {'.mp4', '.mov', '.webm', '.m4v'}
TRANSCODE_EXTS = {'.wma', '.ape'}


def media_type_for_ext(ext):
    e = (ext or '').lower()
    if e in VIDEO_EXTS:
        return 'video'
    if e in TRANSCODE_EXTS:
        return 'needs_transcode'
    return 'audio'

SKIP_DIRS = {'$RECYCLE.BIN', 'System Volume Information', '.git', '__pycache__',
             '.workbuddy', 'node_modules', '.svn', '.idea', '.vscode', '__macosx'}

# 整盘扫描时额外跳过的系统目录（避免把 Windows 自带音效扫进来）
SKIP_WHOLE_DRIVE = {
    'windows', 'program files', 'program files (x86)', 'programdata',
    'appdata', 'recovery', 'perflogs', 'msocache', '$windows.~bt',
    '$windows.~ws', 'boot', 'system32', 'syswow64', 'winsxs',
}

PHASES = [
    ('plan',  '探测目录',   0.12),
    ('index', '建立索引',   0.33),
    ('meta',  '读取音频参数', 0.40),
    ('tag',   '智能标注',   0.13),
    ('clean', '整理索引',   0.02),
]
PHASE_NAME = dict((k, n) for k, n, _ in PHASES)

COLUMNS = {
    'mtime':      'REAL DEFAULT 0',
    'seen_gen':   'INTEGER DEFAULT 0',
    'missing':    'INTEGER DEFAULT 0',
    'manual':     'INTEGER DEFAULT 0',
    'media_type': "TEXT NOT NULL DEFAULT 'audio'",
    'content_hash': "TEXT DEFAULT ''",
}


# ---------------------------------------------------------------- 状态
class Job:
    def __init__(self):
        self.reset()

    def reset(self, keep_plan=False):
        cached = getattr(self, '_cache', None)
        cached_roots = getattr(self, '_cache_roots', [])
        plan = getattr(self, 'plan', None)
        plan_roots = getattr(self, 'plan_roots', [])
        self.running = False
        self.cancel = False
        self.batch_id = time.strftime('%Y%m%d-%H%M%S') + '-%03d' % (int(time.time() * 1000) % 1000)
        self.phase = 'idle'
        self.phase_idx = 0
        self.done = 0
        self.total = 0
        self.visited = 0
        self.files_found = 0
        self.bytes_total = 0
        self.current = ''
        self.speed = 0.0
        self.eta = -1
        self.started = 0.0
        self.added = self.updated = self.removed = self.skipped = 0
        self.meta_failed = 0     # 音频参数读取失败的文件数
        self.walk_skipped = 0    # 遍历时因权限/掉线跳过的目录数
        self.apple_skipped = 0   # AppleDouble(._) 元数据文件跳过数
        self.invalid_skipped = 0 # 魔数判定为假音频而跳过的文件数
        self.error = ''
        self.summary = ''
        self.plan = plan if keep_plan else None
        self.plan_roots = plan_roots if keep_plan else []
        self._cache = cached if keep_plan else None
        self._cache_roots = cached_roots if keep_plan else []

    def snapshot(self):
        return {
            'batch_id': self.batch_id,
            'running': self.running, 'phase': self.phase, 'phase_idx': self.phase_idx,
            'phase_name': PHASE_NAME.get(self.phase, ''),
            'phases': [{'key': k, 'name': n, 'weight': w} for k, n, w in PHASES],
            'done': self.done, 'total': self.total, 'visited': self.visited,
            'files_found': self.files_found, 'bytes_total': self.bytes_total,
            'current': self.current, 'speed': round(self.speed, 1), 'eta': self.eta,
            'elapsed': round(time.time() - self.started, 1) if self.started else 0,
            'added': self.added, 'updated': self.updated, 'removed': self.removed,
            'skipped': self.skipped, 'meta_failed': self.meta_failed,
            'walk_skipped': self.walk_skipped, 'apple_skipped': self.apple_skipped,
            'invalid_skipped': self.invalid_skipped,
            'error': self.error, 'summary': self.summary,
            'percent': self.percent(), 'plan': self.plan,
        }

    def percent(self):
        """总进度：按阶段权重折算。探测阶段返回 -1（不确定，前端显示脉冲）。"""
        if not self.running:
            return 100 if self.phase == 'done' else 0
        acc = 0.0
        for i, (key, _, w) in enumerate(PHASES):
            if i < self.phase_idx:
                acc += w
            elif i == self.phase_idx:
                if key == 'plan':
                    return -1
                if self.total > 0:
                    acc += w * min(1.0, self.done / float(self.total))
                return round(acc * 100, 1)
        return round(min(99.9, acc * 100), 1)


JOB = Job()
_lock = threading.Lock()


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- 盘符
def list_drives():
    """列出可用盘符、类型与容量。"""
    if not sys.platform.startswith('win'):
        return [{'path': '/', 'label': '根目录', 'kind': 'fixed', 'total': 0, 'free': 0}]
    out = []
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        kind_map = {2: 'removable', 3: 'fixed', 4: 'network', 6: 'ramdisk'}
        for i in range(26):
            if not (mask >> i) & 1:
                continue
            letter = chr(65 + i)
            root = letter + ':\\'
            t = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if t not in kind_map:
                continue
            total = free = 0
            try:
                free_b = ctypes.c_ulonglong(0)
                total_b = ctypes.c_ulonglong(0)
                if k32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root), ctypes.byref(free_b),
                                           ctypes.byref(total_b), None):
                    total, free = total_b.value, free_b.value
            except Exception:
                pass
            label = '本机磁盘'
            if t == 2:
                label = '可移动磁盘'
            elif t == 4:
                label = '网络位置'
            elif t == 6:
                label = '内存盘'
            out.append({'path': root, 'label': '%s 盘 · %s' % (letter, label),
                        'kind': kind_map[t], 'total': total, 'free': free})
    except Exception:
        pass
    return out


def is_whole_drive(path):
    p = os.path.normpath(path)
    return len(p) == 3 and p[1] == ':' and p[2] == os.sep


# ---------------------------------------------------------------- 库
def ensure_schema(con):
    cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
    for c, t in COLUMNS.items():
        if c not in cols:
            con.execute('ALTER TABLE files ADD COLUMN %s %s' % (c, t))
    con.execute('CREATE INDEX IF NOT EXISTS idx_files_missing ON files(missing)')
    con.execute('CREATE INDEX IF NOT EXISTS idx_files_hash ON files(content_hash)')
    con.execute('''CREATE TABLE IF NOT EXISTS file_alias(
        path TEXT PRIMARY KEY, file_id INTEGER, seen_gen INTEGER DEFAULT 0,
        missing INTEGER DEFAULT 0, created_at REAL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS pending_scan(
        path TEXT PRIMARY KEY, size INTEGER DEFAULT 0, mtime REAL DEFAULT 0,
        action TEXT DEFAULT '', enqueued_at REAL, failures INTEGER DEFAULT 0)''')
    con.commit()
    _normalize_paths(con)
    _migrate_roots(con)


def _migrate_roots(con):
    """roots 表已废弃：把 source_root 归并到盘符根后删表，行数不变。"""
    try:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='roots'").fetchone():
            return
        before = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        for path, in con.execute('SELECT path FROM roots').fetchall():
            drive = os.path.splitdrive(os.path.normpath(path or ''))[0]
            if not drive:
                continue
            root = drive + os.sep
            con.execute('UPDATE files SET source_root=? WHERE source_root=? OR source_root LIKE ?',
                        (root, path, os.path.normpath(path).rstrip(os.sep) + os.sep + '%'))
        con.execute('DROP TABLE roots')
        con.commit()
        after = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        if before != after:
            errlog.log('roots migration row count mismatch',
                       RuntimeError('%d -> %d' % (before, after)))
    except Exception as ex:
        errlog.log('roots migration', ex)


def _normalize_paths(con):
    """把历史遗留的混合分隔符路径统一成 normpath，避免同一文件被当成两条。"""
    ver = con.execute('PRAGMA user_version').fetchone()[0]
    if ver >= 2:
        return
    rows = con.execute('SELECT id, path, dir, source_root FROM files').fetchall()
    fixed = 0
    for rid, p, d, r in rows:
        if not p:
            continue
        np_ = os.path.normpath(p)
        nd = os.path.normpath(d) if d else ''
        nr = os.path.normpath(r) if r else ''
        if np_ == p and nd == d and nr == r:
            continue
        try:
            con.execute('UPDATE files SET path=?, dir=?, source_root=? WHERE id=?',
                        (np_, nd, nr, rid))
            fixed += 1
        except sqlite3.IntegrityError:
            con.execute('DELETE FROM files WHERE id=?', (rid,))
    con.execute('PRAGMA user_version=2')
    con.commit()


def next_gen(con):
    r = con.execute('SELECT COALESCE(MAX(seen_gen),0) FROM files').fetchone()
    return int(r[0] or 0) + 1


def load_index(con):
    """path -> (size, mtime, manual, content_hash)"""
    idx = {}
    for r in con.execute('SELECT path, size, mtime, manual, content_hash FROM files'):
        if r[0]:
            idx[r[0]] = (r[1] or 0, r[2] or 0, r[3] or 0, r[4] or '')
    return idx


# ---------------------------------------------------------------- 遍历
class Walker:
    """只 stat 的快速遍历；节流回调刷新进度。"""

    def __init__(self, job, root):
        self.job = job
        self.root = os.path.normpath(root)
        self.last = 0.0
        self.files = []
        self.dirs = 0
        self.bytes = 0
        self.visited = 0
        self.t0 = time.time()

    def _tick(self, force=False):
        now = time.time()
        if not force and now - self.last < 0.18:
            return
        self.last = now
        j = self.job
        j.files_found = len(self.files)
        j.bytes_total = self.bytes
        j.visited = self.visited
        j.speed = self.visited / max(0.001, now - self.t0)
        j.eta = -1

    def walk(self):
        whole = is_whole_drive(self.root)
        skip = set(SKIP_DIRS)
        if whole:
            skip |= SKIP_WHOLE_DRIVE
        stack = [self.root]
        while stack:
            if self.job.cancel:
                break
            d = stack.pop()
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if self.job.cancel:
                            break
                        self.visited += 1
                        try:
                            if e.is_dir(follow_symlinks=False):
                                nm = e.name.lower()
                                if nm in skip or e.name.startswith('.') or e.name.startswith('$'):
                                    continue
                                stack.append(e.path)
                                self.dirs += 1
                            else:
                                if os.path.splitext(e.name)[1].lower() not in AUDIO_EXTS:
                                    continue
                                # AppleDouble 源头拦截：macOS 解压 zip 产生的 ._ 元数据文件。
                                # 主判据为“点+下划线”双字符前缀，精准保护以单个 . 开头的真音频；
                                # 仅对命中前缀的文件读头部确认，避免给全盘扫描增加 IO 开销。
                                if e.name.startswith('._'):
                                    apple = False
                                    try:
                                        with open(e.path, 'rb') as fh:
                                            apple = fh.read(4) == b'\x00\x05\x16\x07'
                                    except OSError:
                                        apple = True  # 读头失败按垃圾处理
                                    if apple:
                                        self.job.apple_skipped += 1
                                        errlog.log('scan appleDouble skip',
                                                   extra='file=%s' % e.path)
                                        continue
                                st = e.stat(follow_symlinks=False)
                                if st.st_size <= 0:
                                    continue
                                self.files.append((os.path.normpath(e.path),
                                                   st.st_size, st.st_mtime, self.root))
                                self.bytes += st.st_size
                        except OSError as ex:
                            # 单条目录项读取失败（权限/掉线）：不再静默漏扫
                            self.job.walk_skipped += 1
                            errlog.log('scan walk entry', ex,
                                       extra='dir=%s name=%s' % (d, e.name))
                            continue
            except OSError as ex:
                # 目录本身打不开（无权限/网络盘掉线）：记录具体目录后跳过
                self.job.walk_skipped += 1
                errlog.log('scan walk scandir', ex, extra='dir=%s' % d)
                continue
            try:
                rel = os.path.relpath(d, self.root)
                if rel != '.' and rel.count(os.sep) < 2:
                    self.job.current = d
            except Exception:
                pass
            self._tick()
        self._tick(force=True)
        return self.files


# ---------------------------------------------------------------- 探测
def probe(db_path, roots):
    """探测体量并缓存清单，供随后正式扫描直接复用。"""
    with _lock:
        if JOB.running:
            return {'ok': False, 'error': '已有任务在运行'}
        JOB.reset()
        JOB.running = True
        JOB.phase = 'plan'
        JOB.phase_idx = 0
        JOB.started = time.time()
        JOB.plan_roots = list(roots)

    con = sqlite3.connect(db_path, timeout=30)
    try:
        ensure_schema(con)
        idx = load_index(con)
    finally:
        con.close()

    files, dirs, total_bytes = [], 0, 0
    try:
        for root in roots:
            JOB.current = root
            w = Walker(JOB, root)
            files.extend(w.walk())
            dirs += w.dirs
            total_bytes += w.bytes
            if JOB.cancel:
                break
        JOB.current = ''

        new_cnt = changed = unchanged = 0
        bytes_todo = 0
        for path, sz, mt, _r in files:
            hit = idx.get(path)
            if hit is None:
                new_cnt += 1
                bytes_todo += sz
            else:
                osz, omt, _m, _h = hit
                if sz != osz or not omt or abs(mt - omt) > 1.5:
                    changed += 1
                    bytes_todo += sz
                else:
                    unchanged += 1
        todo = new_cnt + changed
        # 已有记录里缺参数或缺版权的，也要在 meta 阶段补，纳入预估
        try:
            c2 = sqlite3.connect(db_path, timeout=20)
            pending_meta = c2.execute(
                "SELECT COUNT(*) FROM files WHERE COALESCE(missing,0)=0 AND "
                "(fmt='' OR fmt IS NULL OR duration=0 OR license='' OR license IS NULL)"
            ).fetchone()[0]
            c2.close()
        except Exception:
            pending_meta = 0
        meta_work = max(todo, pending_meta)
        JOB.plan = {
            'roots': list(roots), 'dirs': dirs, 'files': len(files),
            'bytes': total_bytes, 'new': new_cnt, 'changed': changed,
            'unchanged': unchanged, 'todo': todo, 'bytes_todo': bytes_todo,
            'pending_meta': pending_meta, 'meta_work': meta_work,
            'estimate': estimate_seconds(todo, unchanged, bytes_todo, len(files),
                                         pending_meta),
            'probed_at': time.time(), 'cancelled': bool(JOB.cancel),
        }
        JOB._cache = files
        JOB._cache_roots = [os.path.normpath(r) for r in roots]
        JOB.files_found = len(files)
        JOB.bytes_total = total_bytes
        JOB.total = JOB.done = len(files)
        return {'ok': True, 'plan': JOB.plan}
    finally:
        JOB.running = False
        JOB.phase = 'idle'


def estimate_seconds(todo, unchanged, bytes_todo, total_files, pending_meta=0):
    """后续四阶段的耗时模型（探测本身另算，不在此列）。

    读参数按"要处理的文件数"计时：新增/改动的可能要整读，补参数的多半只读头部，
    所以后者单价低一些。系数按机械盘冷读的实测值取，宁可长估。
    """
    meta_rows = max(todo, pending_meta)
    cold = todo * 0.0022 + max(0, pending_meta - todo) * 0.0009
    meta = cold + (bytes_todo / (1024.0 ** 3)) * 1.6
    index = (todo + unchanged) * 0.00012
    tag = todo * 0.00008
    clean = 0.4 + total_files * 0.000006
    sec = meta + index + tag + clean
    return {
        'seconds': round(sec, 1),
        'meta': round(meta, 1), 'index': round(index, 1),
        'tag': round(tag, 1), 'clean': round(clean, 1),
        'per_file_ms': round(sec / meta_rows * 1000, 1) if meta_rows else 0,
    }


# ---------------------------------------------------------------- 正式扫描
def scan(db_path, roots, classifier, with_meta=True, with_tag=True,
         force_meta=False, force_tag=False):
    if not errlog.get_path():
        # 未经 server 直接调用本模块时兜底：日志放到数据库同目录
        errlog.set_path(os.path.join(os.path.dirname(os.path.abspath(db_path)), 'errors.log'))
    with _lock:
        if JOB.running:
            return {'ok': False, 'error': '已有任务在运行'}
        JOB.reset(keep_plan=True)
        JOB.running = True
        JOB.started = time.time()
        JOB.plan_roots = list(roots)

    threading.Thread(target=_run,
                     args=(db_path, roots, classifier, with_meta, with_tag,
                           force_meta, force_tag),
                     name='kb-scan', daemon=True).start()
    return {'ok': True}


def _run(db_path, roots, classifier, with_meta, with_tag, force_meta=False, force_tag=False):
    roots = [os.path.normpath(r) for r in roots]
    con = sqlite3.connect(db_path, timeout=60)
    con.row_factory = sqlite3.Row
    try:
        ensure_schema(con)
        gen = next_gen(con)
        batch_id = time.strftime('%Y%m%d-%H%M%S') + '-%03d' % (int(time.time() * 1000) % 1000)
        JOB.batch_id = batch_id
        start_checkpoint(roots, gen, batch_id)

        # ---------- 阶段 1：探测 / 复用缓存 ----------
        _phase('plan', 0)
        cache_ok = (JOB._cache is not None and
                    JOB._cache_roots == roots)
        if cache_ok:
            files = JOB._cache
            JOB.files_found = len(files)
            JOB.bytes_total = sum(f[1] for f in files)
            JOB.total = JOB.done = len(files)
        else:
            files = []
            for root in roots:
                JOB.current = root
                w = Walker(JOB, root)
                files.extend(w.walk())
                if JOB.cancel:
                    break
            JOB._cache = files
            JOB._cache_roots = roots
        if JOB.cancel:
            raise Cancelled()

        # ---------- 阶段 2：建索引 ----------
        _phase('index', 1)
        JOB.total = len(files)
        JOB.done = 0
        update_checkpoint('index', 0, len(files))
        _index_entries(con, files, gen, classifier)
        JOB.done = len(files)
        update_checkpoint('index', JOB.done, JOB.total)
        if JOB.cancel:
            raise Cancelled()

        # ---------- 阶段 3：读取音频参数 ----------
        if with_meta:
            _phase('meta', 2)
            cond = '' if force_meta else (" AND (fmt='' OR fmt IS NULL OR duration=0"
                                         " OR license='' OR license IS NULL)")
            q = ("SELECT id,path,name,ext,size FROM files WHERE missing=0 AND source_root IN (%s)%s"
                 % (','.join('?' * len(roots)), cond))
            rows = con.execute(q, roots).fetchall()
            JOB.total = len(rows)
            JOB.done = 0
            t0 = time.time()
            if rows:
                try:
                    import audio_meta
                    audio_meta.set_db(db_path)
                    # 先解析各目录里的授权/许可说明文件（一次即可，结果按文件名索引）
                    attr = audio_meta.parse_license_files(roots)
                except Exception as e:
                    # 初始化失败会让整批文件都读不到参数，按受影响行数计数并落盘
                    errlog.log('scan meta init', e, extra='roots=%s rows=%d' % (roots, len(rows)))
                    JOB.meta_failed = len(rows)
                    audio_meta = None
                    attr = {}
                if audio_meta:
                    mb = []
                    for i, r in enumerate(rows):
                        if JOB.cancel:
                            raise Cancelled()
                        m = audio_meta.extract_meta(r['path'], r['ext'], r['size'])
                        # 三项元数据全空是"改扩展名冒充音频"的强信号：真音频即便没
                        # 解析出参数通常也至少有一项。仅对这类极小候选集读 16 字节
                        # 文件头精验（复用共享判据），正常文件零额外 IO。
                        if (not m['bitrate_kbps'] and not m['samplerate']
                                and not m['duration']):
                            fake, reason, _fmt = audio_sniff.is_fake(r['path'])
                            if fake:
                                JOB.invalid_skipped += 1
                                errlog.log('scan invalid audio skip',
                                           extra='file=%s reason=%s' % (r['path'], reason))
                                JOB.done = i + 1
                                continue  # 假音频不写回元数据，保持该行元数据空
                        lic, note = audio_meta.classify_license(r['path'])
                        hit = attr.get(r['name']) or attr.get(os.path.splitext(r['name'])[0])
                        src = json.dumps(hit, ensure_ascii=False) if hit else ''
                        mb.append((m['fmt'], m['bitrate_kbps'], m['samplerate'],
                                   m['channels'], m['duration'], lic, note, src, r['id']))
                        JOB.done = i + 1
                        if i % 25 == 0:
                            JOB.current = r['path']
                            _tick(t0, i + 1)
                        if len(mb) >= 300:
                            _flush_meta(con, mb)
                            mb = []
                    if mb:
                        _flush_meta(con, mb)

        # ---------- 阶段 4：智能标注 ----------
        if with_tag:
            _phase('tag', 3)
            cond = '' if force_tag else (" AND (cn_name='' OR cn_name IS NULL "
                                         "OR moods='' OR moods IS NULL)")
            q = ("SELECT id,path,name,dir,cn_name,moods FROM files WHERE missing=0 "
                 "AND source_root IN (%s)%s" % (','.join('?' * len(roots)), cond))
            rows = con.execute(q, roots).fetchall()
            JOB.total = len(rows)
            JOB.done = 0
            t0 = time.time()
            tb = []
            for i, r in enumerate(rows):
                if JOB.cancel:
                    raise Cancelled()
                d = classifier(r['path'], r['name'], r['dir']) or {}
                tb.append((d.get('cn_name', ''), d.get('moods', ''), r['id']))
                JOB.done = i + 1
                if i % 50 == 0:
                    JOB.current = r['name']
                    _tick(t0, i + 1)
                if len(tb) >= 400:
                    _flush_tag(con, tb)
                    tb = []
            if tb:
                _flush_tag(con, tb)

        # ---------- 阶段 5：整理索引 ----------
        _phase('clean', 4)
        JOB.total = len(roots)
        JOB.done = 0
        for i, root in enumerate(roots):
            if JOB.cancel:
                raise Cancelled()
            cur = con.execute('UPDATE files SET missing=1 WHERE source_root=? AND seen_gen<>?',
                              (root, gen))
            JOB.removed += max(0, cur.rowcount or 0)
            JOB.done = i + 1
        con.commit()

        JOB.summary = '新增 %d · 更新 %d · 未变 %d · 失联 %d' % (
            JOB.added, JOB.updated, JOB.skipped, JOB.removed)
        if JOB.meta_failed:
            JOB.summary += ' · 参数读取失败 %d 条（详见 errors.log）' % JOB.meta_failed
        if JOB.walk_skipped:
            JOB.summary += ' · 目录跳过 %d 处（详见 errors.log）' % JOB.walk_skipped
        if JOB.apple_skipped:
            JOB.summary += ' · AppleDouble 元数据跳过 %d 个' % JOB.apple_skipped
        if JOB.invalid_skipped:
            JOB.summary += ' · 无效音频内容跳过 %d 个（详见 errors.log）' % JOB.invalid_skipped
        JOB.phase = 'done'
    except Cancelled:
        try:
            con.commit()
        except Exception:
            pass
        JOB.summary = '已取消 · 新增 %d · 更新 %d · 未变 %d' % (
            JOB.added, JOB.updated, JOB.skipped)
        JOB.phase = 'done'
    except Exception as e:
        import traceback
        errlog.log('scan _run', e, extra='roots=%s' % roots)
        JOB.error = '%s: %s' % (type(e).__name__, e)
        JOB.summary = ''
        try:
            with open(os.path.join(os.path.dirname(db_path), 'scan_error.log'), 'a',
                      encoding='utf-8') as f:
                f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + traceback.format_exc() + '\n')
        except Exception:
            pass
    finally:
        finish_checkpoint('done' if not JOB.error else 'error')
        con.close()
        JOB.running = False
        JOB.current = ''
        JOB.eta = 0
        JOB._cache = None


def reconcile_scan(roots, gen=None, batch_id=None):
    """启动/兜底对账：单遍 stat 枚举，只对新/变文件算 hash，支持按 gen 断点续扫。"""
    db_path = _DB_PATH or os.path.join(os.getcwd(), 'library.db')
    with _lock:
        if JOB.running:
            return {'ok': False, 'error': '已有任务在运行'}
        JOB.reset()
        JOB.running = True
        JOB.started = time.time()
    con = sqlite3.connect(db_path, timeout=60)
    try:
        ensure_schema(con)
        if gen is None:
            gen = next_gen(con)
            batch_id = time.strftime('%Y%m%d-%H%M%S') + '-%03d' % (int(time.time() * 1000) % 1000)
            start_checkpoint(roots, gen, batch_id)
        if batch_id:
            JOB.batch_id = batch_id
        _phase('plan', 0)
        files = []
        for root in roots:
            files.extend(Walker(JOB, root).walk())
        JOB.total = len(files)
        _phase('index', 1)
        JOB.total = len(files)
        JOB.done = 0
        update_checkpoint('index', 0, len(files))
        _index_entries(con, files, gen, _CLASSIFIER)
        JOB.done = len(files)
        update_checkpoint('index', JOB.done, JOB.total)
        _phase('clean', 2)
        for root in roots:
            con.execute('UPDATE files SET missing=1 WHERE source_root=? AND seen_gen<>?',
                        (root, gen))
        con.commit()
        JOB.summary = '对账 %d 条 · 新增 %d · 更新 %d · 未变 %d' % (
            len(files), JOB.added, JOB.updated, JOB.skipped)
        JOB.phase = 'done'
    except Exception as ex:
        errlog.log('reconcile_scan', ex)
        JOB.error = str(ex)
        JOB.phase = 'done'
    finally:
        finish_checkpoint('done' if not JOB.error else 'error')
        con.close()
        JOB.running = False
    return JOB.snapshot()


def scan_files(paths):
    """处理事件队列里的显式路径：复用入库链，但 clean 只作用本批。"""
    db_path = _DB_PATH or os.path.join(os.getcwd(), 'library.db')
    paths = [os.path.normpath(p) for p in paths if p]
    if not paths:
        return {'ok': True, 'count': 0}
    con = sqlite3.connect(db_path, timeout=60)
    con.row_factory = sqlite3.Row
    try:
        ensure_schema(con)
        gen = next_gen(con)
        entries = []
        for p in paths:
            try:
                st = os.stat(p)
            except OSError:
                con.execute('DELETE FROM pending_scan WHERE path=?', (p,))
                continue
            ext = os.path.splitext(p)[1].lower()
            if st.st_size <= 0 or ext not in AUDIO_EXTS:
                con.execute('DELETE FROM pending_scan WHERE path=?', (p,))
                continue
            root = os.path.splitdrive(p)[0] + os.sep
            entries.append((p, st.st_size, st.st_mtime, root))
        if not entries:
            con.commit()
            return {'ok': True, 'count': 0}
        _index_entries(con, entries, gen, _CLASSIFIER)
        rows = con.execute('SELECT id,path,ext,size FROM files WHERE seen_gen=?',
                           (gen,)).fetchall()
        touched = [r for r in rows if r['path'] in {e[0] for e in entries}]
        if touched:
            try:
                import audio_meta
                audio_meta.set_db(db_path)
                mb = []
                for r in touched:
                    m = audio_meta.extract_meta(r['path'], r['ext'], r['size'])
                    lic, note = audio_meta.classify_license(r['path'])
                    mb.append((m['fmt'], m['bitrate_kbps'], m['samplerate'],
                               m['channels'], m['duration'], lic, note, '', r['id']))
                _flush_meta(con, mb)
            except Exception as ex:
                errlog.log('scan_files meta', ex)
            tb = []
            for r in touched:
                d = (_CLASSIFIER(r['path'], os.path.basename(r['path']),
                                 os.path.dirname(r['path'])) or {}) if _CLASSIFIER else {}
                tb.append((d.get('cn_name', ''), d.get('moods', ''), r['id']))
            _flush_tag(con, tb)
        con.executemany('DELETE FROM pending_scan WHERE path=?', [(e[0],) for e in entries])
        con.commit()
        return {'ok': True, 'count': len(touched)}
    except Exception as ex:
        errlog.log('scan_files', ex)
        return {'ok': False, 'error': str(ex)}
    finally:
        con.close()


def backfill_hashes(limit=200):
    db_path = _DB_PATH or os.path.join(os.getcwd(), 'library.db')
    con = sqlite3.connect(db_path, timeout=30)
    n = 0
    try:
        rows = con.execute("SELECT id,path FROM files WHERE content_hash='' OR "
                           'content_hash IS NULL LIMIT ?', (limit,)).fetchall()
        for rid, path in rows:
            h = content_hash(path)
            if h:
                con.execute('UPDATE files SET content_hash=? WHERE id=?', (h, rid))
                n += 1
        con.commit()
    finally:
        con.close()
    return n


def cancel():
    JOB.cancel = True
    return {'ok': True}


_DB_PATH = ''
_CLASSIFIER = None


def configure(db_path, classifier=None):
    global _DB_PATH, _CLASSIFIER
    _DB_PATH = db_path
    _CLASSIFIER = classifier


def start_checkpoint(roots, gen, batch_id):
    con = sqlite3.connect(_DB_PATH, timeout=20)
    try:
        con.execute('CREATE TABLE IF NOT EXISTS scan_checkpoint('
                    'id INTEGER PRIMARY KEY CHECK(id=1), batch_id TEXT, gen INTEGER, '
                    'roots TEXT, phase TEXT, done INTEGER, total INTEGER, '
                    'status TEXT, updated_at TEXT)')
        con.execute('INSERT OR REPLACE INTO scan_checkpoint'
                    '(id,batch_id,gen,roots,phase,done,total,status,updated_at) '
                    'VALUES(1,?,?,?,?,?,?,?,?)',
                    (batch_id, gen, json.dumps(list(roots or [])), '', 0, 0,
                     'running', time.strftime('%Y-%m-%d %H:%M:%S')))
        con.commit()
    finally:
        con.close()


def update_checkpoint(phase='', done=0, total=0, status='running'):
    con = sqlite3.connect(_DB_PATH, timeout=20)
    try:
        con.execute('UPDATE scan_checkpoint SET phase=?,done=?,total=?,status=?,updated_at=? WHERE id=1',
                    (phase, done, total, status, time.strftime('%Y-%m-%d %H:%M:%S')))
        con.commit()
    finally:
        con.close()


def load_checkpoint():
    try:
        con = sqlite3.connect(_DB_PATH, timeout=10)
        con.row_factory = sqlite3.Row
        row = con.execute('SELECT * FROM scan_checkpoint WHERE id=1 AND status="running"').fetchone()
        con.close()
    except Exception:
        return None
    if not row:
        return None
    d = dict(row)
    try:
        d['roots'] = json.loads(d.get('roots') or '[]')
    except Exception:
        d['roots'] = []
    return d


def finish_checkpoint(status='done'):
    try:
        update_checkpoint(JOB.phase, JOB.done, JOB.total, status)
    except Exception:
        pass


def content_hash(path):
    h = hashlib.sha256()
    try:
        with open(path, 'rb') as f:
            while True:
                block = f.read(1024 * 1024)
                if not block:
                    break
                h.update(block)
        return h.hexdigest()
    except OSError:
        return ''


def _index_entries(con, entries, gen, classifier=None):
    idx = load_index(con)
    batch, light, aliases, seen = [], [], [], []
    for i, (path, sz, mt, root) in enumerate(entries, 1):
        if JOB.cancel:
            break
        JOB.done = i
        if i % 100 == 0:
            JOB.current = path
        hit = idx.get(path)
        if hit is not None:
            osz, omt, _manual, ohash = hit
            if sz == osz and omt and abs(mt - omt) <= 1.5:
                JOB.skipped += 1
                seen.append((gen, path))
                continue
        chash = content_hash(path)
        if not chash:
            continue
        if hit is not None and chash == ohash:
            JOB.updated += 1
            light.append((sz, mt, gen, path))
            seen.append((gen, path))
            continue
        owner = con.execute('SELECT id FROM files WHERE content_hash=? LIMIT 1',
                            (chash,)).fetchone()
        if hit is None and owner is not None:
            aliases.append((path, owner[0], gen, time.time()))
            JOB.skipped += 1
            continue
        if hit is not None:
            JOB.updated += 1
        else:
            JOB.added += 1
        batch.append(_row(path, sz, mt, root, gen, classifier, chash))
        seen.append((gen, path))
    if batch:
        _flush(con, batch)
    if light:
        con.executemany('UPDATE files SET size=?,mtime=?,seen_gen=?,missing=0 WHERE path=?',
                        light)
        con.commit()
    if aliases:
        con.executemany('INSERT OR REPLACE INTO file_alias'
                        '(path,file_id,seen_gen,missing,created_at) VALUES(?,?,?,0,?)',
                        aliases)
        con.commit()
    if seen:
        con.executemany('UPDATE files SET seen_gen=?,missing=0 WHERE path=?', seen)
        con.commit()


# ---------------------------------------------------------------- 内部工具
def _phase(key, idx):
    JOB.phase = key
    JOB.phase_idx = idx
    JOB.done = 0
    JOB.total = 0
    JOB.current = ''
    JOB.eta = -1


def _tick(t0, done):
    dt = time.time() - t0
    JOB.speed = done / dt if dt > 0 else 0
    if JOB.total > 0 and JOB.speed > 0:
        JOB.eta = max(0, int((JOB.total - done) / JOB.speed))
    else:
        JOB.eta = -1


def _row(path, size, mtime, root, gen, classifier, chash=''):
    name = os.path.basename(path)
    dirpath = os.path.dirname(path)
    d = {}
    if classifier:
        try:
            d = classifier(path, name, dirpath) or {}
        except Exception:
            d = {}
    ext = os.path.splitext(path)[1].lower()
    return (path, name, dirpath, ext, size, mtime, root, gen,
            d.get('description', ''), d.get('category', ''), d.get('tags', ''),
            d.get('cn_name', ''), d.get('moods', ''), media_type_for_ext(ext), chash)


_UPSERT = '''INSERT INTO files
    (path,name,dir,ext,size,mtime,source_root,seen_gen,missing,
     description,category,tags,cn_name,moods,media_type,content_hash)
    VALUES(?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?)
    ON CONFLICT(path) DO UPDATE SET
      size=excluded.size, mtime=excluded.mtime,
      seen_gen=excluded.seen_gen, missing=0, source_root=excluded.source_root,
      content_hash=excluded.content_hash,
      media_type=CASE WHEN files.media_type IN ('video','needs_transcode')
                      THEN files.media_type ELSE excluded.media_type END,
      description=CASE WHEN files.manual=1 AND files.description!=''
                       THEN files.description ELSE excluded.description END,
      category=CASE WHEN files.manual=1 AND files.category!=''
                    THEN files.category ELSE excluded.category END,
      tags=CASE WHEN files.manual=1 AND files.tags!=''
                THEN files.tags ELSE excluded.tags END,
      cn_name=CASE WHEN files.manual=1 AND files.cn_name!=''
                   THEN files.cn_name ELSE excluded.cn_name END,
      moods=CASE WHEN files.manual=1 AND files.moods!=''
                 THEN files.moods ELSE excluded.moods END'''


def _flush(con, batch):
    con.executemany(_UPSERT, batch)
    con.commit()


def _flush_meta(con, rows):
    con.executemany('''UPDATE files SET fmt=?,bitrate_kbps=?,samplerate=?,channels=?,
                       duration=?,license=?,license_note=?,license_src=? WHERE id=?''', rows)
    con.commit()


def _flush_tag(con, rows):
    con.executemany('''UPDATE files SET
        cn_name=CASE WHEN manual=1 AND cn_name!='' THEN cn_name ELSE ? END,
        moods=CASE WHEN manual=1 AND moods!='' THEN moods ELSE ? END
        WHERE id=?''', rows)
    con.commit()
