# -*- coding: utf-8 -*-
"""FE-009 · 在线音源：结构化缓存、ccMixter 适配、播放解析、入库下载。"""
import os
import re
import json
import time
import uuid
import sqlite3
import threading
import urllib.parse
import urllib.request

import tagger

DB_PATH = None
MAX_CACHE_AGE = 24 * 3600
TOKEN_TTL = 10 * 60
_TOKENS = {}
_LOCK = threading.Lock()
UA = 'LocalMusicLibrary/1.0 (+offline sound library)'

SOURCES = {
    'ccmixter': {'label': 'ccMixter', 'enabled': True, 'endpoint': 'https://ccmixter.org/api/query'},
}
ALLOWED_HOSTS = {'ccmixter.org', 'www.ccmixter.org', 'static.ccmixter.org',
                 'ccmixter.org', 'cdn.freesound.org'}
# ccMixter 的 upload_tags 混有格式/站点元数据；标签列只保留内容标签。
_TECH_TAGS = {'media', 'audio', 'mp3', 'wav', 'ogg', 'm4a', 'flac', 'aac', 'wma',
              'stereo', 'mono', 'vbr', 'cbr', '44k', '48k', '96k', '192k', '320k',
              'preview', 'sample', 'download', 'upload', 'file', 'multiple_formats',
              'secret_mixter', 'mixter', 'ccplus', 'attribution', 'non_commercial',
              'commercial', 'ia_stems_generated'}


def _content_tags(raw):
    if isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw or '').split(',')
    keep = []
    for x in parts:
        x = re.sub(r'\s+', ' ', x).strip()
        low = x.lower()
        if not x or low in _TECH_TAGS or re.match(r'^bpm_?\d', low):
            continue
        if x not in keep:
            keep.append(x)
    return ', '.join(keep[:8])


def init(db_path):
    global DB_PATH
    DB_PATH = db_path
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS online_items(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source TEXT NOT NULL, source_id TEXT NOT NULL,
          title TEXT NOT NULL DEFAULT '', cn_name TEXT NOT NULL DEFAULT '',
          author TEXT NOT NULL DEFAULT '', duration REAL DEFAULT 0,
          size INTEGER DEFAULT 0, fmt TEXT DEFAULT '',
          bitrate_kbps INTEGER DEFAULT 0, samplerate INTEGER DEFAULT 0,
          license TEXT DEFAULT '', license_url TEXT DEFAULT '',
          license_flags TEXT DEFAULT '', source_url TEXT DEFAULT '',
          preview_url TEXT DEFAULT '', download_url TEXT DEFAULT '',
          tags TEXT DEFAULT '', moods TEXT DEFAULT '',
          found_at REAL DEFAULT 0, cache_expires_at REAL DEFAULT 0,
          status TEXT DEFAULT 'cached', local_path TEXT DEFAULT '',
          content_hash TEXT DEFAULT '',
          UNIQUE(source, source_id));
        CREATE INDEX IF NOT EXISTS idx_online_source ON online_items(source);
        CREATE INDEX IF NOT EXISTS idx_online_status ON online_items(status);
        CREATE TABLE IF NOT EXISTS online_source_state(
          source TEXT PRIMARY KEY, enabled INTEGER DEFAULT 1,
          health TEXT DEFAULT 'ok', last_success REAL DEFAULT 0,
          fail_count INTEGER DEFAULT 0, last_error TEXT DEFAULT '');
        ''')
        for src, cfg in SOURCES.items():
            con.execute('INSERT OR IGNORE INTO online_source_state(source,enabled) VALUES(?,?)',
                        (src, 1 if cfg['enabled'] else 0))
        con.commit()
    finally:
        con.close()


def _safe(s, limit=120):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', str(s or '')).strip(' ._')
    return (s[:limit] or 'untitled')


def _host_ok(url):
    try:
        return urllib.parse.urlparse(url).hostname.lower() in ALLOWED_HOSTS
    except Exception:
        return False


def _get_json(url, timeout=20, retries=3):
    # ccMixter 偶发返回超长响应头，标准库默认 64KB 上限会抛 LineTooLong。
    # 提高上限并对该异常多试几次；其它异常仍按普通重试处理。
    import http.client as _hc
    _hc._MAXLINE = 1024 * 1024
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8', 'replace'))
        except Exception as ex:
            last = ex
            if attempt < retries:
                time.sleep(0.5 * (attempt + 1))
    raise last


def list_sources():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute('SELECT * FROM online_source_state ORDER BY source').fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def set_source(source, enabled):
    if source not in SOURCES:
        return False
    con = sqlite3.connect(DB_PATH, timeout=20)
    try:
        con.execute('UPDATE online_source_state SET enabled=? WHERE source=?',
                    (1 if enabled else 0, source))
        con.commit()
        return True
    finally:
        con.close()


def _enabled(source):
    con = sqlite3.connect(DB_PATH, timeout=20)
    try:
        row = con.execute('SELECT enabled FROM online_source_state WHERE source=?', (source,)).fetchone()
        return bool(row and row[0])
    finally:
        con.close()


def _health(source, ok, err=''):
    con = sqlite3.connect(DB_PATH, timeout=20)
    try:
        if ok:
            con.execute('UPDATE online_source_state SET health="ok",fail_count=0,last_success=?,last_error="" '
                        'WHERE source=?', (time.time(), source))
        else:
            con.execute('UPDATE online_source_state SET health=CASE WHEN fail_count>=2 THEN "down" '
                        'ELSE "degraded" END,fail_count=fail_count+1,last_error=? WHERE source=?',
                        (str(err)[:300], source))
        con.commit()
    finally:
        con.close()


def _ccmixter(q, limit, terms=None):
    # 中文词在英文站几乎零命中：用通用词表给出的英文词替代查询，最多两次请求。
    queries = list(terms or [])[:2]
    if re.search(r'[A-Za-z]', q or '') or not queries:
        queries = [q] + [t for t in queries if t != q][:1]
    all_data, seen, last_err = [], set(), None
    for query in queries:
        url = SOURCES['ccmixter']['endpoint'] + '?' + urllib.parse.urlencode(
            {'f': 'json', 'search': query, 'limit': max(1, min(int(limit or 20), 50))})
        try:
            data = _get_json(url)
        except Exception as ex:
            last_err = ex
            continue
        if isinstance(data, dict):
            data = data.get('results') or data.get('tracks') or []
        for it in (data or []):
            key = str(it.get('upload_id') or it.get('id') or uuid.uuid4().hex)
            if key in seen:
                continue
            seen.add(key)
            all_data.append(it)
        if len(all_data) >= limit:
            break
    if not all_data and last_err:
        raise last_err
    data = all_data
    out = []
    for it in (data or [])[:50]:
        files = it.get('files') or []
        f = None
        for x in files:
            u = x.get('download_url') or ''
            if u.lower().endswith(('.mp3', '.wav', '.ogg', '.m4a')):
                f = x
                break
        if not f:
            continue
        link = f.get('download_url') or ''
        if not _host_ok(link):
            continue
        sid = str(it.get('upload_id') or it.get('id') or uuid.uuid4().hex)
        title = it.get('upload_name') or it.get('title') or sid
        lic = it.get('license_name') or ''
        auth = it.get('user_name') or it.get('user') or ''
        tags = _content_tags(it.get('upload_tags') or it.get('tags')) or '开放音源'
        out.append({
            'source': 'ccmixter', 'source_id': sid, 'title': title,
            'cn_name': tagger.translate_title(title), 'author': auth,
            'duration': float(it.get('ps') or f.get('duration') or 0),
            'size': int(f.get('file_rawsize') or 0), 'fmt': os.path.splitext(link)[1].lower().lstrip('.'),
            'license': lic, 'license_url': it.get('license_url') or '',
            'source_url': 'https://ccmixter.org/files/%s/%s' % (urllib.parse.quote(auth), sid),
            'preview_url': link, 'download_url': link,
            'tags': tags,
        })
    return out


def search(q, source='ccmixter', limit=20, terms=None):
    q = (q or '').strip()
    if not q or not _enabled(source):
        return []
    try:
        tracks = _ccmixter(q, limit, terms) if source == 'ccmixter' else []
    except Exception as ex:
        _health(source, False, ex)
        raise
    _health(source, True)
    now = time.time()
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        for t in tracks:
            con.execute('''INSERT OR IGNORE INTO online_items
              (source,source_id,title,cn_name,author,duration,size,fmt,license,license_url,
               source_url,preview_url,download_url,tags,found_at,cache_expires_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
              (t['source'], t['source_id'], t['title'], t['cn_name'], t['author'], t['duration'],
               t['size'], t['fmt'], t['license'], t['license_url'], t['source_url'],
               t['preview_url'], t['download_url'], t['tags'], now, now + MAX_CACHE_AGE))
        con.commit()
    finally:
        con.close()
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        wanted = [(t['source'], t['source_id']) for t in tracks]
        placeholders = ','.join(['(?,?)'] * len(wanted)) or '(?,?)'
        flat = [v for pair in wanted for v in pair]
        found = con.execute('SELECT * FROM online_items WHERE (source,source_id) IN (%s)' % placeholders,
                            flat).fetchall() if wanted else []
        return [{k: r[k] for k in r.keys()} for r in found]
    finally:
        con.close()


def recent(limit=50):
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute('SELECT * FROM online_items ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def get(item_id):
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        r = con.execute('SELECT * FROM online_items WHERE id=?', (item_id,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def resolve(item_id):
    it = get(item_id)
    if not it:
        return None
    url = it.get('preview_url') or it.get('download_url') or ''
    if not _host_ok(url):
        return None
    sid = uuid.uuid4().hex
    meta = {'url': url, 'referer': 'https://ccmixter.org/' if 'ccmixter' in it['source'] else '',
            'expires': time.time() + TOKEN_TTL, 'item_id': it['id']}
    with _LOCK:
        expired = [k for k, v in _TOKENS.items() if v.get('expires', 0) < time.time()]
        for k in expired:
            _TOKENS.pop(k, None)
        _TOKENS[sid] = meta
    return {'sid': sid, 'url': '/api/proxy/stream?sid=' + sid,
            'title': it.get('cn_name') or it.get('title') or '', 'source': it['source']}


def token(sid):
    with _LOCK:
        v = _TOKENS.get(sid)
    if not v or v.get('expires', 0) < time.time():
        return None
    return dict(v)


def mark_imported(item_id, path, content_hash=''):
    con = sqlite3.connect(DB_PATH, timeout=20)
    try:
        con.execute("UPDATE online_items SET status='downloaded',local_path=?,content_hash=? WHERE id=?",
                    (path, content_hash or '', item_id))
        con.commit()
    finally:
        con.close()


def download(item_id, base_dir):
    it = get(item_id)
    if not it:
        return None, '未找到在线结果'
    url = it.get('download_url') or it.get('preview_url') or ''
    if not _host_ok(url):
        return None, '链接域名不在白名单'
    folder = os.path.join(base_dir, '在线素材', _safe(it['source']), _safe(it['author']))
    os.makedirs(folder, exist_ok=True)
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower() or '.mp3'
    stem = _safe(it.get('cn_name') or it['title'])
    path = os.path.join(folder, stem + ext)
    req = urllib.request.Request(url, headers={'User-Agent': UA,
                                               'Referer': 'https://ccmixter.org/'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(path, 'wb') as f:
            while True:
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as ex:
        return None, str(ex)
    lic = {
        'source': it['source'], 'source_id': it['source_id'], 'title': it['title'],
        'cn_name': it['cn_name'], 'author': it['author'], 'license': it['license'],
        'license_url': it['license_url'], 'source_url': it['source_url'],
        'downloaded_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'attribution_required': 'by' in (it['license'] or '').lower(),
        'commercial_forbidden': 'nc' in (it['license'] or '').lower(),
    }
    with open(path + '.license.json', 'w', encoding='utf-8') as f:
        json.dump(lic, f, ensure_ascii=False, indent=2)
    return path, ''
