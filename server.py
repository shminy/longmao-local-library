# -*- coding: utf-8 -*-
"""
本地曲库 · 后端服务
- 多目录管理 / 快速扫描建索引(SQLite) / 文件名→音效说明 / 分类标签 / 搜索 / 音频Range播放
"""
import os, re, json, time, sqlite3, threading, mimetypes, sys, webbrowser, subprocess, shutil, tempfile
from urllib.parse import quote, unquote, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tagger
import scan_engine
import errlog
import plugin_framework
import plugin_host
import online_sources
import proxy
import query_map

BASE = os.path.dirname(os.path.abspath(__file__))
FROZEN = bool(getattr(sys, 'frozen', False))


def _res_dir():
    """静态资源目录：打包后为解包目录 _MEIPASS，源码运行时为脚本目录。"""
    if FROZEN:
        return getattr(sys, '_MEIPASS', BASE)
    return BASE


def _app_dir():
    """应用目录：打包后为 exe 所在目录，源码运行时为脚本目录。"""
    if FROZEN:
        return os.path.dirname(os.path.abspath(sys.executable))
    return BASE


def _writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        t = os.path.join(d, '.write_test')
        with open(t, 'w') as f:
            f.write('1')
        os.remove(t)
        return True
    except Exception:
        return False


RES_DIR = os.environ.get('KB_RES_DIR') or _res_dir()
APP_DIR = os.environ.get('KB_APP_DIR') or _app_dir()
DATA_DIR = os.environ.get('KB_DATA_DIR') or os.path.join(APP_DIR, 'data')
if not _writable(DATA_DIR):
    # exe 放在只读位置（如 Program Files）时，退回到用户目录
    DATA_DIR = os.path.join(os.environ.get('LOCALAPPDATA') or APP_DIR, 'LocalMusicLibrary')
    os.makedirs(DATA_DIR, exist_ok=True)

# 全局错误日志：DATA_DIR 确定后立刻指向数据目录，供本模块与 scan_engine 共用
errlog.set_path(os.path.join(DATA_DIR, 'errors.log'))

DB_PATH = os.path.join(DATA_DIR, "library.db")
CFG_PATH = os.path.join(DATA_DIR, "config.json")
HTML_PATH = os.path.join(RES_DIR, "index.html")
ASSETS_DIR = os.path.join(RES_DIR, "assets")
PLUGIN_HOST = None

# FE-010：系统词表随包发布，本机词表按扫描结果增量补充
SYNONYMS = query_map.SynonymMap(
    os.path.join(ASSETS_DIR, 'search_synonyms.json'),
    os.path.join(DATA_DIR, 'search_synonyms.local.json'))


def learn_synonyms_quiet():
    try:
        return SYNONYMS.learn(DB_PATH)
    except Exception:
        return None

# FE-005 媒体分层 / 按需转码
TRANSCODE_CACHE_DIR = os.path.join(DATA_DIR, 'cache', 'transcode')
TRANSCODE_CACHE_LIMIT = 2 * 1024 * 1024 * 1024  # 2GB，超出按 mtime 淘汰最旧
FFMPEG_CANDIDATES = [
    r'J:\Project\龍猫配音\tools\bin\ffmpeg.exe',
    r'C:\ffmpeg\bin\ffmpeg.exe',
    os.path.join(os.environ.get('ProgramFiles') or r'C:\Program Files', 'ffmpeg', 'bin', 'ffmpeg.exe'),
    r'C:\ProgramData\chocolatey\bin\ffmpeg.exe',
    '/usr/bin/ffmpeg', '/usr/local/bin/ffmpeg',
]
def _lists_dir():
    """清单模板目录：优先用 exe 旁可编辑的 lists，其次用包内置的一份。"""
    ext = os.path.join(APP_DIR, 'lists')
    if os.path.isdir(ext):
        return ext
    inner = os.path.join(RES_DIR, 'lists')
    if os.path.isdir(inner):
        return inner
    return ext


LISTS_DIR = os.environ.get('KB_LISTS_DIR') or _lists_dir()
PORT = int(os.environ.get('KB_PORT') or 18770)

AUDIO_EXTS = {'.wav', '.mp3', '.flac', '.aif', '.aiff', '.m4a',
              '.aac', '.ogg', '.wma', '.ape', '.opus', '.mp4'}
SKIP_DIRS = {'$RECYCLE.BIN', 'System Volume Information', '.git', '__pycache__', '.workbuddy'}

# ---------- 音效说明 / 分类 推断词典 ----------
EN_DICT = {
    'cough':'咳嗽','coughing':'咳嗽','cry':'哭','crying':'哭','sniffle':'抽泣','sob':'呜咽',
    'breathing':'呼吸','breath':'呼吸','sigh':'叹息','groan':'呻吟','moan':'呻吟','scream':'尖叫',
    'shout':'喊叫','yell':'喊叫','whisper':'耳语','laugh':'笑','voice':'人声','speech':'说话',
    'ambulance':'救护车','siren':'警笛','alarm':'警报','horn':'喇叭','car':'汽车','bus':'巴士',
    'vehicle':'车辆','traffic':'交通','engine':'引擎','train':'火车','plane':'飞机','helicopter':'直升机',
    'door':'门','knock':'敲门','zipper':'拉链','click':'咔哒','beep':'哔声','buzz':'嗡嗡','hum':'嗡鸣',
    'footstep':'脚步','footsteps':'脚步','step':'脚步','walk':'走路','run':'奔跑','sand':'沙地',
    'wind':'风','rain':'雨','thunder':'雷','storm':'暴风','fire':'火','water':'水','wave':'海浪',
    'static':'静电电流','electric':'电流','machine':'机器','metal':'金属','glass':'玻璃','wood':'木头',
    'music':'音乐','piano':'钢琴','orchestral':'管弦','cinematic':'电影配乐','ambient':'氛围',
    'trailer':'预告片','epic':'史诗','march':'进行曲','choir':'合唱','drone':'持续低鸣',
    'pad':'铺底','loop':'循环','suspense':'悬疑','tension':'紧张','impact':'撞击','whoosh':'嗖声',
    'explosion':'爆炸','gunshot':'枪声','firework':'烟花','fireworks':'烟花','applause':'掌声',
    'crowd':'人群','children':'儿童','baby':'婴儿','animal':'动物','bird':'鸟','dog':'狗','cat':'猫',
    'close':'近景','distant':'远景','far':'远处','inside':'室内','outside':'室外','room':'房间',
    'hall':'大厅','street':'街道','office':'办公室','hospital':'医院','suit':'防护服',
    'radiation':'辐射','plastic':'塑料','cloth':'布料','fabric':'织物','paper':'纸张',
    'phone':'电话','telephone':'电话','notification':'提示音','message':'消息','dial':'拨号',
    'respirator':'呼吸机','suction':'吸引器','monitor':'监护仪','heartbeat':'心跳','pulse':'脉搏',
    'sick':'患病','death':'临终','rattle':'喘鸣','deep':'深','fast':'快','slow':'慢',
    'series':'连串','single':'单次','male':'男声','female':'女声','man':'男子','woman':'女子',
    'forest':'森林','soft':'柔和','ambience':'环境声','ambient':'氛围','nature':'自然',
    'night':'夜晚','day':'白天','city':'城市','road':'道路','street':'街道','room':'房间',
    'child':'儿童','children':'儿童','park':'公园','beach':'海滩','mountain':'山','river':'河流',
    'bell':'铃','clock':'钟','gun':'枪','knife':'刀','ceramic':'陶瓷','stone':'石头',
    'truck':'卡车','boat':'船','ship':'轮船','bicycle':'自行车','motorcycle':'摩托',
    'sport':'运动','sports':'运动','crowd':'人群','applause':'掌声','cheer':'欢呼',
    'short':'短','long':'长','empty':'空旷','small':'小','large':'大','heavy':'沉重',
    'old':'旧','new':'新','warm':'温暖','cold':'寒冷','dark':'阴暗','bright':'明亮',
}
NUM_PREFIX = re.compile(r'^\s*\d{2,6}\s*[_\-\.]?\s*(?:SFX\s*[_\-\.]?\s*)?')
CJK = re.compile(r'[\u4e00-\u9fff]')
# FE-006 / FR-01：采样率括号残留（如 "(44100 Hz)" / "[48kHz]"），不算实质内容
_SR_RESIDUE = re.compile(r'[\(\[]\s*\d{2,6}\s*(?:[.,]\d+)?\s*(?:k?hz)?\s*[\)\]]', re.I)
# FE-006 / FR-02：编码型文件名主体 = 纯数字 或 字母1-4位+数字1-4位
_CODE_BODY = re.compile(r'^(?:\d+|[A-Za-z]{1,4}\d{1,4})$')


def _code_body(fn):
    """取文件名主体：去扩展名 + 去采样率括号残留，供编码型判定。"""
    return _SR_RESIDUE.sub('', os.path.splitext(fn or '')[0]).strip()


def is_code_name(fn):
    """文件名主体是否为编码型（纯数字 / 字母+数字，本身无语义）。"""
    return bool(_CODE_BODY.match(_code_body(fn)))


def _has_semantics(rest):
    """序号前缀之后是否还有实质内容：含字母或中文才算，纯采样率括号/纯数字不算。"""
    return bool(re.search(r'[A-Za-z\u4e00-\u9fff]', _SR_RESIDUE.sub('', rest or '')))

# 已知分类目录（免版税库20类）→ 统一分类
KNOWN_CATS = {
    '人的声音':'人声','人群':'人声','动物':'动物','交通运输':'交通','急救车':'交通',
    '周围环境':'环境','天气':'环境','水声':'环境','门':'音效','工具':'音效','家庭':'音效',
    '办公室':'音效','碰撞声':'音效','拟声':'音效','警报':'音效','武器':'音效','恐怖片':'音效',
    '科幻片':'音效','卡通':'音效','体育':'音效',
}
CAT_KEYWORDS = {
    '配乐': ['bgm','music','piano','orchestral','cinematic','ambient','trailer','epic','march','choir',
             '音乐','轻音乐','哀伤','钢琴','背景','预告','史诗','交响'],
    '人声': ['cough','cry','breath','voice','speech','shout','scream','sniffle','sob','groan',
             '咳嗽','哭','抽泣','呼吸','喊','人声','说话','呻吟','喘'],
    '交通': ['ambulance','siren','car','bus','vehicle','traffic','engine','train','plane',
             '救护车','警笛','车','引擎','交通','大巴'],
    '环境': ['ambience','room','wind','rain','thunder','street','hall','crowd','office',
             '环境','风','雨','街道','大厅','会场','底噪','医院','走廊'],
    '音效': ['door','zipper','beep','click','footstep','metal','glass','static','machine',
             '门','拉链','脚步','哔','电流','开门','关门','拉链','监护','呼吸机'],
}

def clean_name(fn):
    base = os.path.splitext(fn)[0]
    m = NUM_PREFIX.match(base)
    # FR-01：只有「删掉前缀后仍剩实质内容」才删序号。
    # 纯数字文件名（2.mp3 / 200876 (44100 Hz).mp3）删完会变空或只剩采样率括号，
    # 此时必须保留原主体，否则 description 退化成 "(44100 Hz)"。
    if m and _has_semantics(base[m.end():]):
        base = base[m.end():]                # 去 12107_SFX_ / 0794- 前缀
    base = re.sub(r'[_\-]+', ' ', base)       # 下划线/连字符 → 空格
    return base.strip()


def dir_cn_name(name, dirpath):
    """FR-02：编码型文件名的目录中文兜底。

    取 dirpath 中含中文的最深一级目录段（按 / 和 \\ 拆分），去掉层级前缀编号/符号后返回；
    目录里没有中文则返回空串。仅用于编码型文件名，语义文件名不要调用。
    name 入参保留是为了与 classify_file / 回填脚本的调用签名一致。
    """
    for seg in reversed(re.split(r'[\\/]+', dirpath or '')):
        if not CJK.search(seg):
            continue
        s = re.sub(r'^[\s\-_—–\/\\]+', '', seg)          # 层级前缀符号
        s = re.sub(r'^\d{1,4}\s*[_\-\.、·]?\s*', '', s)  # 前导编号（如 01_电话）
        s = re.sub(r'[\s\-_—–\/\\]+$', '', s)            # 尾部层级符号
        s = s.strip()
        if CJK.search(s):
            return s
    return ''

def guess_description(fn, dirpath):
    base = clean_name(fn)
    if not base:
        base = os.path.splitext(fn)[0]
    if CJK.search(base):
        desc = base
        for en, zh in EN_DICT.items():        # 中英混合里翻译英文词
            desc = re.sub(r'(?i)\b' + re.escape(en) + r'\b', zh, desc)
        return desc.strip()
    parts = [p for p in re.split(r'\s+', base) if p]
    out = []
    for p in parts:
        if p.lower() in EN_DICT:
            out.append(EN_DICT[p.lower()])
        elif p.isupper() and len(p) <= 4:      # 缩写如 HP, DTCK
            out.append(p)
        else:
            out.append(p.capitalize())
    return ' '.join(out)

def guess_category(fn, dirpath):
    # 1) 路径中的强信号：音乐类目录
    if any(k in dirpath for k in ('音乐／配乐', '音乐/', '-音乐', '音乐作品库', '配乐')):
        return '配乐'
    # 2) 免版税库已知分类子目录
    for known, cat in KNOWN_CATS.items():
        if known in dirpath:
            return cat
    # 3) 路径中的音效目录
    if any(k in dirpath for k in ('音效／声音', '游戏音效', '音效')):
        return '音效'
    low = fn.lower()
    # 4) 文件名关键词
    for cat, kws in CAT_KEYWORDS.items():
        if any(k in low for k in kws):
            return cat
    for known, cat in KNOWN_CATS.items():
        if known in fn:
            return cat
    # 5) 路径兜底：若是音乐库分支但没匹配，仍归配乐
    if '可商用音频库' in dirpath and ('音乐' in dirpath or 'Music' in dirpath):
        return '配乐'
    return '其他'

def guess_tags(fn, dirpath, desc):
    tags = set()
    cat = guess_category(fn, dirpath)
    tags.add(cat)
    low = (fn + ' ' + dirpath).lower()
    for kw in ('male','female','男','女','distant','far','远处','close','近',
               'ambience','环境','bgm','配乐','loop','循环','single','单次'):
        if kw in low:
            tags.add(EN_DICT.get(kw, kw))
    return ','.join(sorted(tags))


def classify_file(path, name, dirpath):
    """扫描引擎注入的分类/标注规则：一次算好描述、分类、标签、中文名、情绪。"""
    try:
        desc = guess_description(name, dirpath)
        cat = guess_category(name, dirpath)
        tags = guess_tags(name, dirpath, desc)
        # 中文名优先用已经逐词翻译过的描述，比二次直译更通顺；再去掉尾部序号
        cn = re.sub(r'[\s_\-]*\d{1,3}$', '', desc).strip()
        cn = re.sub(r'\s+', ' ', cn)
        # FR-02：仅对编码型 / 空中文名做目录兜底；正常语义文件名保持原算法。
        code_like = not cn or is_code_name(name) or is_code_name(cn)
        if code_like:
            fb = dir_cn_name(name, dirpath)
            # 目录无中文则留空待手改，不再用无语义的机翻名（2 / DX / 100223）
            cn = fb
        if not cn and not code_like:
            cn = tagger.translate_title(name)
        moods = ','.join(tagger.detect_moods(name, dirpath))
        return {'description': desc, 'category': cat, 'tags': tags,
                'cn_name': cn, 'moods': moods}
    except Exception:
        return {'description': os.path.splitext(name)[0], 'category': '其他',
                'tags': '', 'cn_name': '', 'moods': ''}


# ---------- 数据库 ----------
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db()
    con.executescript('''
      CREATE TABLE IF NOT EXISTS files(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        path TEXT UNIQUE, name TEXT, dir TEXT, ext TEXT, size INTEGER,
        description TEXT, category TEXT, tags TEXT,
        cn_name TEXT DEFAULT '', moods TEXT DEFAULT '',
        custom_name TEXT DEFAULT '',
        suggested_tags TEXT DEFAULT '',
        media_type TEXT NOT NULL DEFAULT 'audio',
        starred INTEGER DEFAULT 0, note TEXT DEFAULT '', source_root TEXT);
      CREATE INDEX IF NOT EXISTS idx_files_cat ON files(category);
      CREATE INDEX IF NOT EXISTS idx_files_root ON files(source_root);
      CREATE INDEX IF NOT EXISTS idx_files_name ON files(name);
      CREATE INDEX IF NOT EXISTS idx_files_desc ON files(description);
    ''')
    con.commit()
    # 轻量迁移：旧库缺列时补齐
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
        if 'cn_name' not in cols:
            con.execute('ALTER TABLE files ADD COLUMN cn_name TEXT DEFAULT ""')
        if 'moods' not in cols:
            con.execute('ALTER TABLE files ADD COLUMN moods TEXT DEFAULT ""')
        # FE-006 / FR-03：手改中文名（按文件 id 存，扫描/回填均不覆盖）
        if 'custom_name' not in cols:
            con.execute("ALTER TABLE files ADD COLUMN custom_name TEXT DEFAULT ''")
        # 音频技术元数据 + 版权
        for c, t in {'fmt':"TEXT DEFAULT ''", 'bitrate_kbps':'INTEGER DEFAULT 0',
                     'samplerate':'INTEGER DEFAULT 0', 'channels':'INTEGER DEFAULT 0',
                     'duration':'REAL DEFAULT 0', 'license':"TEXT DEFAULT ''",
                     'license_note':"TEXT DEFAULT ''", 'license_src':"TEXT DEFAULT ''",
                     'suggested_tags':"TEXT DEFAULT ''",
                     'media_type':"TEXT NOT NULL DEFAULT 'audio'"}.items():
            if c not in cols:
                con.execute('ALTER TABLE files ADD COLUMN %s %s' % (c, t))
        con.execute('CREATE INDEX IF NOT EXISTS idx_files_media_type ON files(media_type)')
    except Exception:
        pass
    # 增量扫描所需列（mtime / seen_gen / missing / manual）
    try:
        scan_engine.ensure_schema(con)
    except Exception:
        pass
    con.commit(); con.close()

def load_cfg():
    cfg = {}
    if os.path.exists(CFG_PATH):
        try:
            cfg = json.load(open(CFG_PATH, encoding='utf-8'))
        except Exception:
            cfg = {}
    ss = cfg.get('silent_scan')
    if not isinstance(ss, dict):
        old = []
        for r in cfg.get('roots') or []:
            p = os.path.normpath(r.get('path') or '')
            drive = os.path.splitdrive(p)[0]
            if drive:
                old.append(drive + os.sep)
        ss = {'enabled': True, 'roots': sorted(set(old))}
    ss['enabled'] = bool(ss.get('enabled', True))
    ss['roots'] = sorted({os.path.splitdrive(os.path.normpath(x))[0] + os.sep
                          for x in (ss.get('roots') or [])
                          if os.path.splitdrive(os.path.normpath(x))[0]})
    ss.setdefault('last_reconcile', '')
    ss.setdefault('mode', 'off')
    cfg['silent_scan'] = ss
    cfg.pop('roots', None)
    cfg.setdefault('plugins_dir', os.path.join(DATA_DIR, 'plugins'))
    cfg.setdefault('plugins_enabled', {})
    cfg.setdefault('autotag_enabled', False)
    cfg.setdefault('autotag_topk', 8)
    cfg.setdefault('autotag_timeout_ms', 30000)
    return cfg

def save_cfg(cfg):
    json.dump(cfg, open(CFG_PATH, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)


_SILENT_LOCK = threading.Lock()
_RECON_STATE = {'batch_id': '', 'running': False, 'reason': '', 'at': 0.0}
_USN_STATE = {}
_INFO_DISMISSED = set()


def _norm_drives(roots):
    out = []
    for x in roots or []:
        d = os.path.splitdrive(os.path.normpath(str(x)))[0]
        if d and (d + os.sep) not in out:
            out.append(d + os.sep)
    return out


def get_silent_config():
    cfg = load_cfg()
    ss = cfg['silent_scan']
    try:
        con = db()
        pending = con.execute('SELECT COUNT(*) FROM pending_scan').fetchone()[0]
        con.close()
    except Exception:
        pending = 0
    return {'enabled': bool(ss.get('enabled')), 'roots': list(ss.get('roots') or []),
            'pending': pending, 'last_reconcile': ss.get('last_reconcile', ''),
            'mode': ss.get('mode', 'off')}


def set_silent_config(enabled, roots):
    cfg = load_cfg()
    cfg['silent_scan']['enabled'] = bool(enabled)
    cfg['silent_scan']['roots'] = _norm_drives(roots)
    save_cfg(cfg)
    return get_silent_config()


def enqueue_pending(paths):
    rows = [(os.path.normpath(p), 0, 0, '', time.time())
            for p in (paths or []) if p]
    if not rows:
        return 0
    con = db()
    try:
        con.executemany('INSERT OR IGNORE INTO pending_scan'
                        '(path,size,mtime,action,enqueued_at) VALUES(?,?,?,?,?)', rows)
        con.commit()
        return con.execute('SELECT COUNT(*) FROM pending_scan').fetchone()[0]
    finally:
        con.close()


def mark_reconcile_needed(reason):
    with _SILENT_LOCK:
        _RECON_STATE['reason'] = str(reason or '')[:300]
    errlog.log('reconcile needed', RuntimeError(_RECON_STATE['reason']))


def get_reconcile_state():
    with _SILENT_LOCK:
        return dict(_RECON_STATE)


def get_usn_state():
    with _SILENT_LOCK:
        return dict(_USN_STATE)


def set_usn_state(state):
    with _SILENT_LOCK:
        _USN_STATE.clear()
        _USN_STATE.update(state or {})
    return dict(_USN_STATE)


def run_reconcile():
    cfg = get_silent_config()
    if not cfg['enabled'] or not cfg['roots']:
        return {'ok': False, 'error': '自动扫描未开启或未选择盘'}
    with _SILENT_LOCK:
        if _RECON_STATE['running']:
            return {'ok': False, 'error': '对账任务已运行'}
        bid = 'rc' + str(int(time.time() * 1000))
        _RECON_STATE.update(batch_id=bid, running=True, reason='', at=time.time())
    scan_engine.configure(DB_PATH, classify_file)

    def worker():
        try:
            cp = scan_engine.load_checkpoint()
            if cp and cp.get('roots'):
                roots = cp['roots']
                gen = cp.get('gen')
                bid = cp.get('batch_id')
            else:
                roots = cfg['roots']
                gen = bid = None
            scan_engine.reconcile_scan(roots, gen=gen, batch_id=bid)
            learn_synonyms_quiet()
            c = load_cfg()
            c['silent_scan']['last_reconcile'] = time.strftime('%Y-%m-%d %H:%M:%S')
            save_cfg(c)
            with _SILENT_LOCK:
                _RECON_STATE['reason'] = ''
        except Exception as ex:
            errlog.log('reconcile worker', ex)
            _RECON_STATE['reason'] = str(ex)[:300]
        finally:
            _RECON_STATE['running'] = False
    threading.Thread(target=worker, name='kb-reconcile', daemon=True).start()
    return {'ok': True, 'batch_id': bid, 'state': 'QUEUED'}


def scan_pending():
    with _SILENT_LOCK:
        if _RECON_STATE['running']:
            return {'ok': False, 'error': '对账任务运行中'}
    scan_engine.configure(DB_PATH, classify_file)
    paths = []
    try:
        con = db()
        paths = [r[0] for r in con.execute('SELECT path FROM pending_scan').fetchall()]
        con.close()
    except Exception as ex:
        errlog.log('scan_pending list', ex)
    r = scan_engine.scan_files(paths)
    if r.get('ok'):
        c = load_cfg()
        c['silent_scan']['last_reconcile'] = time.strftime('%Y-%m-%d %H:%M:%S')
        save_cfg(c)
    return r


def get_info_cards():
    cfg = get_silent_config()
    snap = scan_engine.JOB.snapshot()
    bid = snap.get('batch_id') or 'idle'
    keys = ('visited', 'files_found', 'added', 'updated', 'skipped', 'removed',
            'done', 'total', 'speed', 'eta', 'elapsed', 'current', 'summary',
            'phase_name', 'meta_failed', 'bytes_total')
    fields = {k: snap.get(k, 0) for k in keys}
    fields['range'] = '、'.join(cfg['roots']) or '未选择'
    cards = []

    if snap.get('running'):
        ph = snap.get('phase')
        if ph == 'plan':
            meta = '已遍历 %s · 发现 %s 个音频' % (fields['visited'], fields['files_found'])
        elif ph == 'index':
            meta = '%d / %d · 新增 %d · 跳过 %d' % (
                fields['done'], fields['total'], fields['added'], fields['skipped'])
        else:
            meta = '%d / %d · %s' % (fields['done'], fields['total'], fields['phase_name'])
        cards.append({
            'id': 'scan-' + bid, 'kind': '静默扫描' if cfg['enabled'] else '手动扫描',
            'title': '正在增量建库', 'state': 'running', 'phase': ph,
            'msg': '范围：%s' % fields['range'], 'meta': meta,
            'progress': max(0, int(snap.get('percent') or 0)), 'fields': fields,
            'actions': [{'act': 'detail', 'label': '详情'},
                        {'act': 'minimize', 'label': '收进状态条'},
                        {'act': 'stop', 'label': '停止扫描'}],
        })
    elif snap.get('error'):
        cards.append({
            'id': 'scan-error-' + bid, 'kind': '扫描异常', 'title': '扫描出错',
            'state': 'error', 'msg': str(snap['error'])[:160], 'meta': fields['summary'],
            'progress': 0, 'fields': fields,
            'actions': [{'act': 'stats', 'label': '查看统计'}, {'act': 'dismiss', 'label': '关闭'}],
        })
    elif fields['summary']:
        cards.append({
            'id': 'scan-done-' + bid, 'kind': '静默扫描' if cfg['enabled'] else '手动扫描',
            'title': '✓ 本轮扫描完成', 'state': 'done', 'msg': fields['summary'],
            'meta': '用时 %s · 待扫 %d 条' % (int(fields['elapsed']), cfg['pending']),
            'progress': 100, 'fields': fields,
            'actions': [{'act': 'stats', 'label': '查看统计'}, {'act': 'dismiss', 'label': '关闭'}],
        })
    else:
        cards.append({
            'id': 'scan-idle', 'kind': '静默扫描', 'state': 'idle',
            'title': '监听中' if cfg['enabled'] else '自动扫描已关闭',
            'msg': '待扫 %d 条' % cfg['pending'],
            'meta': '上次对账 %s · 模式 %s' % (cfg['last_reconcile'] or '—', cfg['mode']),
            'progress': 0, 'fields': fields,
            'actions': [{'act': 'open', 'label': '扫描中心'}],
        })
    return [c for c in cards if c['id'] not in _INFO_DISMISSED]


def _tagger_plugin_dir(cfg):
    """v2.0：定位单插件 audio-tagger 目录；不存在时回退扫描第一个 tagger 插件。"""
    pdir = cfg.get('plugins_dir') or plugin_framework.DEFAULT_PLUGINS_DIR
    cand = os.path.join(pdir, 'audio-tagger')
    if os.path.isdir(cand):
        return cand
    try:
        for x in plugin_framework.discover_plugins(pdir):
            if (str(x.get('type') or '').lower() == 'tagger'
                    or 'tagger' in str(x.get('id') or '').lower()
                    or x.get('engines')):
                return x.get('dir') or os.path.join(pdir, x['id'])
    except Exception:
        pass
    return cand


# ---------- FE-005：ffmpeg 探测 ----------
def _ffmpeg_version_ok(exe):
    if not exe or not os.path.isfile(exe):
        return False
    try:
        flags = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
        p = subprocess.run([exe, '-version'], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=8, creationflags=flags)
        return p.returncode == 0 and b'ffmpeg' in (p.stdout or b'').lower()
    except Exception:
        return False


def find_ffmpeg():
    """按 config.json → PATH → 常见安装路径探测，返回 (path, source)。"""
    try:
        configured = ((load_cfg().get('ffmpeg_path') or '').strip().strip('"'))
        if configured and _ffmpeg_version_ok(configured):
            return configured, 'configured'
    except Exception:
        pass
    try:
        found = shutil.which('ffmpeg')
        if found and _ffmpeg_version_ok(found):
            return found, 'path'
    except Exception:
        pass
    for exe in FFMPEG_CANDIDATES:
        if _ffmpeg_version_ok(exe):
            return exe, 'path'
    return '', 'none'


# ---------- FE-005：转码缓存（幂等键 id+mtime+size，2GB LRU） ----------
_TRANSCODE_LOCK = threading.Lock()
_TRANSCODE_PENDING = {}  # id -> threading.Event，同一 id 转码中不重复起 ffmpeg


def _transcode_cache_path(fid, mtime, size):
    return os.path.join(TRANSCODE_CACHE_DIR,
                        '%s_%s_%s.mp3' % (fid, int(mtime or 0), int(size or 0)))


def _prune_transcode_cache(keep):
    """超过 2GB 时按 mtime 淘汰最旧的 mp3，保留当前请求文件。"""
    try:
        entries = []
        for fn in os.listdir(TRANSCODE_CACHE_DIR):
            if not fn.lower().endswith('.mp3'):
                continue
            fp = os.path.join(TRANSCODE_CACHE_DIR, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, fp))
        total = sum(x[1] for x in entries)
        if total <= TRANSCODE_CACHE_LIMIT:
            return
        keep_abs = os.path.abspath(keep)
        for _, sz, fp in sorted(entries, key=lambda x: x[0]):
            if total <= TRANSCODE_CACHE_LIMIT:
                break
            if os.path.abspath(fp) == keep_abs:
                continue
            try:
                os.remove(fp)
                total -= sz
            except OSError:
                pass
    except Exception:
        pass


# ---------- 扫描 ----------
scan_state = {"running": False, "done": 0, "total": 0, "current": "", "error": ""}
tag_state = {"running": False, "done": 0, "total": 0, "current": "", "error": ""}
meta_state = {"running": False, "done": 0, "total": 0, "current": "", "error": "", "report": ""}

# ---------- FE-007 自动打标批次（内存态；重启后不自动续跑，Spec §3） ----------
AUTOTAG_STATE = {}   # batch_id -> {done, total, state, last_error}
AUTOTAG_LAST = {'batch_id': '', 'done': 0, 'total': 0, 'state': 'IDLE', 'last_error': ''}
AUTOTAG_LOCK = threading.Lock()


def _autotag_worker(batch_id, ids, plugin_ids, cfg):
    """后台批次：筛选候选 -> 逐引擎子进程 -> 融合 -> suggested_tags 落库。

    v2.0：plugin_ids 形参保留兼容，语义改为 engine_ids（Spec §11.4）。
    """
    st = AUTOTAG_STATE[batch_id]
    try:
        st['state'] = 'SCANNING'
        con = db()
        try:
            sel = 'id,path,name,ext,tags,cn_name,manual'
            ids = [int(x) for x in (ids or []) if str(x).isdigit()][:5000]
            if ids:
                ph = ','.join('?' for _ in ids)
                rows = con.execute('SELECT ' + sel + ' FROM files WHERE id IN (' + ph + ')',
                                   ids).fetchall()
            else:
                rows = con.execute('SELECT ' + sel +
                                   ' FROM files WHERE COALESCE(missing,0)=0').fetchall()
                rows = [r for r in rows if plugin_framework.is_label_sparse(r)]
        finally:
            con.close()
        candidates = [{'id': r['id'], 'path': r['path'] or '',
                       'ext': r['ext'] or os.path.splitext(r['name'] or '')[1].lower()}
                      for r in rows]
        st['total'] = len(candidates)
        st['done'] = 0
        st['state'] = 'QUEUED'
        if not candidates:
            st['state'] = 'DONE'
            return
        pdir = _tagger_plugin_dir(cfg)
        # v2.0：遍历所选引擎（plugin_ids 形参保留兼容，语义即 engine_ids）。
        engines = [e for e in plugin_framework.discover_engines(pdir)
                   if e.get('enabled') and e.get('ready')]
        if plugin_ids:
            want = {str(x) for x in plugin_ids}
            engines = [e for e in engines if e['id'] in want]
        if not engines:
            st['state'] = 'BLOCKED'
            st['last_error'] = '没有启用且就绪的引擎（可能缺少模型/端点，或尚未在插件管理中启用）'
            return
        st['state'] = 'RUNNING'
        topk = int(cfg.get('autotag_topk') or 8)
        timeout_ms = int(cfg.get('autotag_timeout_ms') or 30000)
        merged_by_id, any_selftest = {}, False
        for eng in engines:
            eid = eng['id']
            results, errors, sf = plugin_framework.run_plugin(
                pdir, candidates, [], 'auto', topk,
                int(eng.get('timeout_ms') or timeout_ms), engine=eid)
            any_selftest = any_selftest or sf
            for r in results:
                merged_by_id.setdefault(r['id'], []).append(r['tags'])
            st['done'] = min(st['total'], st['done'] + len(candidates))
            if errors:
                msg = '；'.join(str(x) for x in errors)[:500]
                st['last_error'] = msg
                errlog.log('autotag engine ' + eid, RuntimeError(msg))
        st['state'] = 'MERGING'
        final = {fid: plugin_framework.merge_results(tags, topk)
                 for fid, tags in merged_by_id.items()}
        if any_selftest:
            # Spec §9：selftest 结果不得伪装成真实推理写入正式 suggested_tags
            st['state'] = 'DONE'
            st['last_error'] = 'selftest 结果仅预览，未写入 suggested_tags'
            st['preview'] = final
        else:
            plugin_framework.write_suggestions(DB_PATH, final)
            st['state'] = 'DONE'
    except Exception as e:
        st['state'] = 'ERROR'
        st['last_error'] = str(e)[:500]
        errlog.log('autotag batch ' + batch_id, e)
    finally:
        with AUTOTAG_LOCK:
            AUTOTAG_LAST.update(batch_id=batch_id, done=st['done'],
                                total=st['total'], state=st['state'],
                                last_error=st['last_error'])
            if st.get('preview') is not None:
                AUTOTAG_LAST['preview'] = st['preview']


def batch_meta(full=False):
    """批量补全音频元数据 + 版权（复用 audio_meta.batch_update）"""
    if meta_state['running']:
        return
    def worker():
        import audio_meta
        meta_state.update(running=True, done=0, total=1, current='准备提取…', error='')
        try:
            st = audio_meta.batch_update(only_missing=not full)
            rp = audio_meta.write_report()
            meta_state.update(current='完成', done=1, report=os.path.basename(rp))
        except Exception as e:
            meta_state['error'] = str(e)
        finally:
            meta_state['running'] = False
    threading.Thread(target=worker, daemon=True).start()

def batch_tag(category=None):
    """批量补全 cn_name/moods；category=None 表示全部文件"""
    if tag_state['running']:
        return
    def worker():
        con = db()
        try:
            if category:
                rows = con.execute('SELECT id,name,dir FROM files WHERE category=? AND (cn_name="" OR moods="")',
                                   (category,)).fetchall()
            else:
                rows = con.execute('SELECT id,name,dir FROM files WHERE cn_name="" OR moods=""').fetchall()
            tag_state.update(running=True, done=0, total=len(rows), current='准备打标…', error='')
            batch = []
            for r in rows:
                cn = tagger.translate_title(r['name'])
                moods = ','.join(tagger.detect_moods(r['name'], r['dir']))
                batch.append((cn, moods, r['id']))
                tag_state['done'] += 1
                if len(batch) >= 300:
                    con.executemany('UPDATE files SET cn_name=?, moods=? WHERE id=?', batch)
                    con.commit(); batch = []
            if batch:
                con.executemany('UPDATE files SET cn_name=?, moods=? WHERE id=?', batch)
                con.commit()
        except Exception as e:
            tag_state['error'] = str(e)
        finally:
            con.close(); tag_state['running'] = False; tag_state['current'] = '打标完成'
    threading.Thread(target=worker, daemon=True).start()

def scan_roots(paths=None):
    """兼容旧接口：范围只取勾选盘。"""
    roots = _norm_drives(paths or get_silent_config()['roots'])
    if not roots:
        return {'ok': False, 'error': '请先选择要扫描的磁盘'}
    return scan_engine.scan(DB_PATH, roots, classify_file)



def flush(con, batch):
    if not batch:
        return
    con.executemany('''INSERT OR IGNORE INTO files
        (path,name,dir,ext,size,description,category,tags,cn_name,moods,source_root)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)''', batch)
    con.commit()

# ---------- workspace 插件 UI 注入 ----------
def _inject_plugin_ui(data, entries):
    """把插件入口按钮与 iframe 容器注入首页（服务端按 manifest 生成，本体零硬编码）。"""
    if not entries:
        return data
    html = data.decode('utf-8', 'replace') if isinstance(data, bytes) else data
    btns = ''.join(
        '<button class="hbtn ghost pluginbtn" data-plugin="%s" title="%s">%s</button>'
        % (e['id'], e['name'], e['name']) for e in entries)
    marker = '<div class="setwrap">'
    if marker in html:
        html = html.replace(marker, '<span id="pluginTools">' + btns + '</span>' + marker, 1)
    body = ('<div id="pluginFrameWrap" class="pluginframe">'
            '<button id="pluginClose" class="pluginclose" title="关闭插件">✕</button>'
            '<iframe id="pluginFrame" title="插件"></iframe></div>')
    if '</body>' in html:
        html = html.replace('</body>', body + '</body>', 1)
    return html.encode('utf-8')


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        # 记录响应头是否已发出，供 do_GET/do_POST 的兜底异常处理判断是否还能回 500
        self._headers_sent = False
        super().__init__(*args, **kwargs)

    def send_response(self, code, message=None):
        # send_json / send_error / stream 都最终走这里，统一维护标志
        self._headers_sent = True
        return super().send_response(code, message)

    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        # 接口一律禁用缓存：否则浏览器会用旧快照，清空/沿用后界面不刷新
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get('Content-Length', 0))
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception as e:
            # 解析失败不再完全静默：记录原文前 200 字符，返回形状仍为 {}
            errlog.log('body parse ' + self.path, e,
                       extra=raw.decode('utf-8', 'replace')[:200])
            return {}

    def do_GET(self):
        """兜底包装：未捕获异常一律落盘，避免 windowed 版本断连且无任何记录。"""
        try:
            return self._do_GET_inner()
        except Exception as e:
            errlog.log('do_GET ' + self.path, e)
            if not self._headers_sent:
                try:
                    self.send_json({'ok': False, 'error': '服务器内部错误（详见 errors.log）'}, 500)
                except Exception:
                    pass

    def _do_GET_inner(self):
        u = urlparse(self.path)
        p = unquote(u.path)
        q = {k: v[0] for k, v in __import__('urllib.parse', fromlist=['parse_qs']).parse_qs(u.query).items()}

        if PLUGIN_HOST:
            data, ctype = PLUGIN_HOST.static_ui(p)
            if data is not None:
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers(); self.wfile.write(data); return
            status, obj = PLUGIN_HOST.dispatch('GET', p, q, None)
            if status is not None:
                self.send_json(obj, status); return

        if p in ('/', '/index.html'):
            data = open(HTML_PATH, 'rb').read()
            if PLUGIN_HOST:
                data = _inject_plugin_ui(data, PLUGIN_HOST.ui_entries())
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Connection', 'close')
            self.end_headers(); self.wfile.write(data); return

        if p.startswith('/assets/'):
            name = os.path.basename(p[len('/assets/'):])
            real = os.path.join(ASSETS_DIR, name)
            if not name or not os.path.isfile(real):
                self.send_error(404); return
            data = open(real, 'rb').read()
            ctype = mimetypes.guess_type(real)[0] or 'application/octet-stream'
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'max-age=86400')
            self.send_header('Connection', 'close')
            self.end_headers(); self.wfile.write(data); return

        if p.startswith('/audio/'):
            real = p[len('/audio/'):].replace('/', '\\')
            if not os.path.isfile(real):
                self.send_error(404); return
            self.stream(real); return

        if p == '/api/searchmap':
            self.send_json(dict({'ok': True}, **SYNONYMS.stats())); return

        if p == '/api/online/sources':
            self.send_json({'ok': True, 'sources': online_sources.list_sources()}); return

        if p == '/api/online/recent':
            self.send_json({'ok': True, 'items': online_sources.recent(int(q.get('limit') or 50))}); return

        if p == '/api/proxy/stream':
            meta = online_sources.token(q.get('sid') or '')
            if not meta:
                self.send_json({'ok': False, 'error': '流地址已过期'}, 404); return
            proxy.stream(self, meta, self.command); return

        if p == '/api/stats':
            con = db()
            live = 'COALESCE(missing,0)=0'
            files = con.execute('SELECT COUNT(*) FROM files WHERE ' + live).fetchone()[0]
            roots = len(get_silent_config()['roots'])
            cats = con.execute('SELECT COUNT(DISTINCT category) FROM files WHERE ' + live).fetchone()[0]
            size = con.execute('SELECT COALESCE(SUM(size),0) FROM files WHERE ' + live).fetchone()[0]
            starred = con.execute('SELECT COUNT(*) FROM files WHERE starred=1 AND ' + live).fetchone()[0]
            missing = con.execute('SELECT COUNT(*) FROM files WHERE COALESCE(missing,0)=1').fetchone()[0]
            dur = con.execute('SELECT COALESCE(SUM(duration),0) FROM files WHERE ' + live).fetchone()[0]
            # FE-006 / §五：仍无中文名、也无手改名的在库条数（目标随回填趋近 84）
            try:
                name_pending = con.execute(
                    "SELECT COUNT(*) FROM files WHERE "
                    "(custom_name='' OR custom_name IS NULL) AND "
                    "(cn_name='' OR cn_name IS NULL) AND COALESCE(manual,0)=0"
                ).fetchone()[0]
            except sqlite3.Error:
                name_pending = 0
            by_media_type = {'audio': 0, 'video': 0, 'needs_transcode': 0}
            try:
                for r in con.execute('SELECT media_type, COUNT(*) n FROM files WHERE ' + live +
                                     ' GROUP BY media_type').fetchall():
                    by_media_type[r['media_type']] = by_media_type.get(r['media_type'], 0) + r['n']
            except sqlite3.Error:
                pass
            # FE-007 / FR-09：未明确标签候选数 + 已有建议数
            autotag_pending, autotag_suggested = 0, 0
            try:
                autotag_suggested = con.execute(
                    "SELECT COUNT(*) FROM files WHERE COALESCE(suggested_tags,'')!='' AND " + live
                ).fetchone()[0]
            except sqlite3.Error:
                pass
            try:
                for r in con.execute('SELECT tags,cn_name,manual FROM files WHERE ' + live):
                    if plugin_framework.is_label_sparse(r):
                        autotag_pending += 1
            except sqlite3.Error:
                pass
            con.close()
            self.send_json({'files': files, 'roots': roots, 'categories': cats,
                            'size': size, 'starred': starred, 'missing': missing,
                            'duration': dur, 'by_media_type': by_media_type,
                            'name_pending': name_pending,
                            'autotag_pending': autotag_pending,
                            'autotag_suggested': autotag_suggested}); return

        if p == '/api/ffmpeg/status':
            exe, source = find_ffmpeg()
            self.send_json({'available': bool(exe), 'path': exe,
                            'source': source if exe else 'none'}); return

        if p == '/api/transcode/stream':
            self.api_transcode_stream(q); return

        if p == '/api/silent/config':
            self.send_json(get_silent_config()); return

        if p == '/api/silent/reconcile':
            self.send_json(get_reconcile_state()); return

        if p == '/api/info/cards':
            self.send_json(get_info_cards()); return

        if p == '/api/scan/status':
            self.send_json(scan_engine.JOB.snapshot()); return

        if p == '/api/drives':
            self.send_json({'drives': scan_engine.list_drives(),
                            'roots': get_silent_config()['roots']}); return

        if p == '/api/categories':
            con = db()
            rows = con.execute('SELECT category, COUNT(*) n FROM files WHERE COALESCE(missing,0)=0 GROUP BY category ORDER BY n DESC').fetchall()
            con.close()
            self.send_json([{'name': r['category'], 'count': r['n']} for r in rows]); return

        if p == '/api/tags':
            con = db()
            rows = con.execute('SELECT tags, category FROM files WHERE tags != "" AND COALESCE(missing,0)=0').fetchall()
            con.close()
            from collections import Counter, defaultdict
            c = Counter()
            catmap = defaultdict(Counter)
            for r in rows:
                for t in (r['tags'] or '').split(','):
                    t = t.strip()
                    if t:
                        c[t] += 1
                        catmap[t][r['category'] or ''] += 1
            out = []
            for k, v in c.most_common(400):
                tc = catmap[k].most_common(1)
                out.append({'name': k, 'count': v, 'cat': tc[0][0] if tc else ''})
            self.send_json(out); return

        if p == '/api/files':
            self.api_files(q); return

        if p == '/api/moods':
            con = db()
            rows = con.execute("SELECT moods FROM files WHERE moods != '' AND COALESCE(missing,0)=0").fetchall()
            con.close()
            from collections import Counter
            c = Counter()
            for r in rows:
                for m in (r['moods'] or '').split(','):
                    if m.strip():
                        c[m.strip()] += 1
            order = {m: i for i, m in enumerate(tagger.CANON_MOODS)}
            out = [{'name': k, 'count': v} for k, v in c.items()]
            out.sort(key=lambda x: (order.get(x['name'], 999), -x['count']))
            self.send_json(out); return

        if p == '/api/tag/status':
            self.send_json(tag_state); return

        if p == '/api/meta/status':
            self.send_json(meta_state); return

        if p == '/api/licenses':
            con = db()
            rows = con.execute('SELECT license, COUNT(*) n FROM files WHERE COALESCE(missing,0)=0 GROUP BY license ORDER BY n DESC').fetchall()
            con.close()
            self.send_json([{'name': (r['license'] or '来源待核实'), 'count': r['n']} for r in rows]); return

        # ----- FE-007 插件管理 / 自动打标 -----
        if p == '/api/plugins/all':
            self.send_json(PLUGIN_HOST.all_plugins() if PLUGIN_HOST else []); return

        if p == '/api/plugins':
            cfg = load_cfg()
            pdir = cfg.get('plugins_dir') or plugin_framework.DEFAULT_PLUGINS_DIR
            self.send_json(plugin_framework.discover_plugins(pdir)); return

        if p == '/api/plugins/engines':
            # v2.0 / Spec §11.6：单插件的多引擎列表。
            cfg = load_cfg()
            self.send_json(plugin_framework.discover_engines(
                _tagger_plugin_dir(cfg))); return

        if p == '/api/plugins/status':
            cfg = load_cfg()
            pdir = cfg.get('plugins_dir') or plugin_framework.DEFAULT_PLUGINS_DIR
            plugins = []
            for x in plugin_framework.discover_plugins(pdir):
                plugins.append({'id': x['id'], 'name': x['name'], 'ready': x['ready'],
                                'missing': x['missing'], 'enabled': x['enabled'],
                                'runtime': x['runtime'], 'model': x['model'],
                                'last_batch': dict(AUTOTAG_LAST)})
            engines = [{'id': e['id'], 'name': e['name'], 'adapter': e['adapter'],
                        'ready': e['ready'], 'enabled': e['enabled'],
                        'missing': e['missing']}
                       for e in plugin_framework.discover_engines(_tagger_plugin_dir(cfg))]
            self.send_json({'plugins': plugins, 'engines': engines,
                            'last_batch': dict(AUTOTAG_LAST)}); return

        if p == '/api/autotag/progress':
            bid = q.get('batch_id') or AUTOTAG_LAST.get('batch_id')
            st = AUTOTAG_STATE.get(bid) or AUTOTAG_LAST
            self.send_json({'batch_id': bid or '',
                            'done': int(st.get('done') or 0),
                            'total': int(st.get('total') or 0),
                            'state': st.get('state') or 'IDLE',
                            'last_error': st.get('last_error') or ''}); return

        self.send_error(404)

    def _page_size(self, q, default_size, max_size):
        """解析分页参数：畸形值回 400 JSON 并明确报错，不再抛未捕获 ValueError。"""
        try:
            page = int(q.get('page', 1))
        except (TypeError, ValueError):
            self.send_json({'ok': False, 'error': '分页参数 page 必须是整数'}, 400)
            return None, None
        try:
            size = int(q.get('size', default_size))
        except (TypeError, ValueError):
            self.send_json({'ok': False, 'error': '分页参数 size 必须是整数'}, 400)
            return None, None
        return max(1, page), min(max_size, max(1, size))

    def api_files(self, q):
        page, size = self._page_size(q, 120, 500)
        if page is None:
            return
        where, args = [], []
        if q.get('q'):
            kw = '%' + q['q'] + '%'
            parts = ['name LIKE ?', 'cn_name LIKE ?', 'moods LIKE ?', 'description LIKE ?',
                     'category LIKE ?', 'tags LIKE ?', 'path LIKE ?']
            args += [kw] * len(parts)
            # FE-010 M3：词表只扩 name，且必须与原词同层 OR，不能另起 AND 分组把结果收窄
            for t in SYNONYMS.expand(q['q']):
                parts.append('name LIKE ?')
                args.append('%' + t + '%')
            where.append('(' + ' OR '.join(parts) + ')')
        if q.get('cat'):
            where.append('category=?'); args.append(q['cat'])
        if q.get('tag'):
            where.append('tags LIKE ?'); args.append('%' + q['tag'] + '%')
        if q.get('mood'):
            where.append('moods LIKE ?'); args.append('%' + q['mood'] + '%')
        if q.get('license'):
            where.append('license=?'); args.append(q['license'])
        if q.get('fmt'):
            where.append('fmt=?'); args.append(q['fmt'].upper())
        if q.get('media_type'):
            mt = q['media_type']
            if mt not in ('audio', 'video', 'needs_transcode'):
                self.send_json({'ok': False, 'error': 'media_type 取值无效'}, 400)
                return
            where.append('media_type=?'); args.append(mt)
        if q.get('root'):
            where.append('source_root=?'); args.append(q['root'])
        if q.get('fav') == '1':
            where.append('starred=1')
        # 默认只列在库文件；被移走/删除的标记为失联，单独查看
        if q.get('missing') == '1':
            where.append('COALESCE(missing,0)=1')
        else:
            where.append('COALESCE(missing,0)=0')
        ws = (' WHERE ' + ' AND '.join(where)) if where else ''
        sort = {'name':'name ASC','size':'size DESC','cat':'category ASC','id':'id DESC'}.get(q.get('sort','name'),'name ASC')
        con = db()
        total = con.execute('SELECT COUNT(*) FROM files' + ws, args).fetchone()[0]
        rows = con.execute('SELECT * FROM files' + ws + ' ORDER BY ' + sort + ' LIMIT ? OFFSET ?',
                           args + [size, (page-1)*size]).fetchall()
        con.close()
        items = []
        for r in rows:
            mt = r['media_type'] if 'media_type' in r.keys() else 'audio'
            url = '/audio/' + quote(r['path'].replace('\\', '/'), safe='/:')
            play_url = ('/api/transcode/stream?id=%s' % r['id']) if mt == 'needs_transcode' else url
            items.append({
            'id': r['id'], 'path': r['path'], 'name': r['name'], 'dir': r['dir'],
            'ext': r['ext'], 'size': r['size'], 'description': r['description'],
            'cn_name': r['cn_name'] if 'cn_name' in r.keys() else '',
            'custom_name': r['custom_name'] if 'custom_name' in r.keys() else '',
            'moods': r['moods'] if 'moods' in r.keys() else '',
            'fmt': r['fmt'] if 'fmt' in r.keys() else '',
            'bitrate_kbps': r['bitrate_kbps'] if 'bitrate_kbps' in r.keys() else 0,
            'samplerate': r['samplerate'] if 'samplerate' in r.keys() else 0,
            'channels': r['channels'] if 'channels' in r.keys() else 0,
            'duration': r['duration'] if 'duration' in r.keys() else 0,
            'license': r['license'] if 'license' in r.keys() else '',
            'license_note': r['license_note'] if 'license_note' in r.keys() else '',
            'license_src': r['license_src'] if 'license_src' in r.keys() else '',
            'category': r['category'], 'tags': r['tags'], 'starred': r['starred'], 'note': r['note'],
            'missing': r['missing'] if 'missing' in r.keys() else 0,
            'mtime': r['mtime'] if 'mtime' in r.keys() else 0,
            'suggested_tags': r['suggested_tags'] if 'suggested_tags' in r.keys() else '',
            'url': url, 'media_type': mt, 'play_url': play_url,
            })
        self.send_json({'total': total, 'page': page, 'size': size, 'items': items})

    def do_POST(self):
        """兜底包装：与 do_GET 一致，异常先记录再决定能否回 500。"""
        try:
            return self._do_POST_inner()
        except Exception as e:
            errlog.log('do_POST ' + self.path, e)
            if not self._headers_sent:
                try:
                    self.send_json({'ok': False, 'error': '服务器内部错误（详见 errors.log）'}, 500)
                except Exception:
                    pass

    def _do_POST_inner(self):
        u = urlparse(self.path)
        p = unquote(u.path)
        b = self.body()

        if PLUGIN_HOST:
            status, obj = PLUGIN_HOST.dispatch('POST', p, {}, b)
            if status is not None:
                self.send_json(obj, status); return

        if p == '/api/ffmpeg/config':
            path = os.path.normpath((b.get('path') or '').strip().strip('"'))
            if not path or not os.path.isfile(path):
                self.send_json({'ok': False, 'available': False,
                                'error': 'ffmpeg 路径不存在'}, 400); return
            if not _ffmpeg_version_ok(path):
                self.send_json({'ok': False, 'available': False,
                                'error': '该路径不是可执行的 ffmpeg（ffmpeg -version 校验失败）'}, 400); return
            cfg = load_cfg()
            cfg['ffmpeg_path'] = path
            save_cfg(cfg)
            self.send_json({'ok': True, 'available': True, 'error': ''}); return

        if p == '/api/silent/config':
            cfg = set_silent_config(b.get('enabled', True), b.get('roots') or [])
            self.send_json({'ok': True, 'config': cfg}); return

        if p == '/api/silent/scan':
            roots = _norm_drives(b.get('roots') or get_silent_config()['roots'])
            if not roots:
                self.send_json({'ok': False, 'error': '请先选择要扫描的磁盘'}, 400); return
            scan_engine.configure(DB_PATH, classify_file)
            r = scan_engine.scan(DB_PATH, roots, classify_file,
                                 with_meta=b.get('meta', True), with_tag=b.get('tag', True))
            learn_synonyms_quiet()
            self.send_json(r); return

        if p == '/api/silent/scan-pending':
            self.send_json(scan_pending()); return

        if p == '/api/info/dismiss':
            cid = str(b.get('id') or '')
            if cid:
                _INFO_DISMISSED.add(cid)
            self.send_json({'ok': True, 'id': cid}); return

        if p == '/api/searchmap/learn':
            self.send_json(dict({'ok': True}, **(SYNONYMS.learn(DB_PATH) or {}))); return

        if p == '/api/searchmap/add':
            self.send_json(SYNONYMS.add(b.get('zh'), b.get('en'))); return

        if p == '/api/searchmap/diag':
            errlog.log('online search front diag',
                       RuntimeError(str(b.get('message') or '')),
                       extra='q=%s seq=%s offline=%s' % (b.get('q'), b.get('seq'), b.get('offline')))
            self.send_json({'ok': True}); return

        if p == '/api/online/search':
            try:
                items = online_sources.search(b.get('q') or '',
                                              b.get('source') or 'ccmixter',
                                              int(b.get('limit') or 20),
                                              terms=SYNONYMS.expand(b.get('q') or ''))
                self.send_json({'ok': True, 'items': items, 'source': b.get('source') or 'ccmixter'}); return
            except Exception as ex:
                errlog.log('api/online/search', ex, extra='q=%s' % (b.get('q') or ''))
                self.send_json({'ok': False, 'error': str(ex)[:300]}); return

        if p == '/api/online/source':
            src = str(b.get('source') or '')
            ok = online_sources.set_source(src, bool(b.get('enabled')))
            self.send_json({'ok': ok, 'sources': online_sources.list_sources()}); return

        if p == '/api/online/resolve':
            r = online_sources.resolve(int(b.get('id') or 0))
            self.send_json(r or {'ok': False, 'error': '在线结果不存在或链接不可用'}); return

        if p == '/api/online/import':
            path, err = online_sources.download(int(b.get('id') or 0), os.path.dirname(DB_PATH))
            if err:
                self.send_json({'ok': False, 'error': err}); return
            scan_engine.configure(DB_PATH, classify_file)
            rr = scan_engine.scan_files([path])
            online_sources.mark_imported(int(b.get('id') or 0), path,
                                         scan_engine.content_hash(path))
            self.send_json({'ok': True, 'path': path, 'scan': rr}); return

        if p == '/api/scan':
            r = scan_roots(b.get('paths'))
            learn_synonyms_quiet()
            self.send_json(r); return

        if p == '/api/scan/probe':
            roots = [os.path.normpath(x) for x in (b.get('roots') or []) if x]
            roots = [x for x in roots if os.path.isdir(x)]
            if not roots:
                self.send_json({'ok': False, 'error': '请先选择要扫描的目录或磁盘'}, 400); return
            self.send_json(scan_engine.probe(DB_PATH, roots)); return

        if p == '/api/scan/start':
            roots = _norm_drives(b.get('roots') or [])
            roots = [x for x in roots if os.path.isdir(x)]
            if not roots:
                self.send_json({'ok': False, 'error': '请先选择要扫描的磁盘'}, 400); return
            scan_engine.configure(DB_PATH, classify_file)
            r = scan_engine.scan(DB_PATH, roots, classify_file,
                                 with_meta=b.get('meta', True), with_tag=b.get('tag', True))
            self.send_json(r); return

        if p == '/api/scan/cancel':
            self.send_json(scan_engine.cancel()); return

        if p == '/api/scan/refresh':
            roots = [x for x in get_silent_config()['roots'] if os.path.isdir(x)]
            if not roots:
                self.send_json({'ok': False, 'error': '请先选择要扫描的磁盘'}, 400); return
            what = b.get('what')
            r = scan_engine.scan(DB_PATH, roots, classify_file,
                                 with_meta=(what != 'tag'), with_tag=(what != 'meta'),
                                 force_meta=(what == 'meta'), force_tag=(what == 'tag'))
            self.send_json(r); return

        if p == '/api/meta/run':
            batch_meta(b.get('full', False))
            self.send_json({'ok': True}); return

        if p == '/api/tag/run':
            batch_tag(b.get('category'))
            self.send_json({'ok': True}); return

        if p == '/api/annotate':
            # FE-007 / FR-11：采纳建议标签（与既有手动保存逻辑兼容）
            if 'accept_tags' in b:
                ok = plugin_framework.accept_suggestion(DB_PATH, b.get('id'),
                                                        b.get('accept_tags') or [])
                self.send_json({'ok': bool(ok),
                                'accepted': list(b.get('accept_tags') or [])}); return
            fid = b.get('id')
            fields, args = [], []
            touched = False
            for k in ('description', 'category', 'tags', 'note', 'cn_name', 'custom_name', 'moods'):
                if k in b:
                    fields.append(k + '=?'); args.append(b[k])
                    if k != 'note':
                        touched = True
            if 'starred' in b:
                fields.append('starred=?'); args.append(1 if b['starred'] else 0)
            if touched:
                # 人工改过的记录，后续自动扫描不再覆盖
                fields.append('manual=1')
            if fields:
                con = db()
                con.execute('UPDATE files SET ' + ','.join(fields) + ' WHERE id=?', args + [fid])
                con.commit(); con.close()
            self.send_json({'ok': True}); return

        # ----- 标签体系维护 -----
        if p == '/api/tags/rename':
            old = (b.get('old') or '').strip()
            new = (b.get('new') or '').strip()
            if not old or not new:
                self.send_json({'ok': False, 'error': '标签名不能为空'}, 400); return
            con = db()
            rows = con.execute('SELECT id, tags FROM files WHERE tags != ""').fetchall()
            hit = 0
            for r in rows:
                parts = [x.strip() for x in (r['tags'] or '').split(',')]
                if old not in parts:
                    continue
                out, seen = [], set()
                for x in parts:
                    y = new if x == old else x
                    if y and y not in seen:
                        seen.add(y); out.append(y)
                con.execute('UPDATE files SET tags=? WHERE id=?', (','.join(out), r['id']))
                hit += 1
            con.commit(); con.close()
            self.send_json({'ok': True, 'updated': hit}); return

        if p == '/api/tags/delete':
            name = (b.get('name') or '').strip()
            if not name:
                self.send_json({'ok': False, 'error': '缺少标签名'}, 400); return
            con = db()
            rows = con.execute('SELECT id, tags FROM files WHERE tags != ""').fetchall()
            hit = 0
            for r in rows:
                parts = [x.strip() for x in (r['tags'] or '').split(',')]
                if name not in parts:
                    continue
                con.execute('UPDATE files SET tags=? WHERE id=?',
                            (','.join([x for x in parts if x and x != name]), r['id']))
                hit += 1
            con.commit(); con.close()
            self.send_json({'ok': True, 'updated': hit}); return

        # ----- 批量标注（多选后统一收藏 / 加标签 / 改分类）-----
        if p == '/api/bulk/annotate':
            ids = [int(x) for x in (b.get('ids') or []) if str(x).isdigit()]
            if not ids:
                self.send_json({'ok': False, 'error': '未选中素材'}, 400); return
            starred = b.get('starred', None)
            add_tags = [t.strip() for t in (b.get('add_tags') or '').split(',') if t.strip()]
            category = (b.get('category') or '').strip()
            con = db()
            n = 0
            for fid in ids:
                fields, args = [], []
                if starred is not None:
                    fields.append('starred=?'); args.append(1 if starred else 0)
                if category:
                    fields.append('category=?'); args.append(category)
                if add_tags:
                    row = con.execute('SELECT tags FROM files WHERE id=?', (fid,)).fetchone()
                    if row:
                        cur = [x.strip() for x in (row['tags'] or '').split(',') if x.strip()]
                        for t in add_tags:
                            if t not in cur:
                                cur.append(t)
                        fields.append('tags=?'); args.append(','.join(cur))
                if fields:
                    con.execute('UPDATE files SET ' + ','.join(fields) + ' WHERE id=?', args + [fid])
                    n += 1
            con.commit(); con.close()
            self.send_json({'ok': True, 'updated': n}); return

        # ----- 打开文件位置 / 数据目录 / 使用说明 -----
        if p == '/api/open':
            what = (b.get('what') or '').strip()
            target = (b.get('path') or '').strip()
            try:
                if what == 'folder':
                    if not target:
                        self.send_json({'ok': False, 'error': '没有拿到文件路径'}, 400); return
                    t = os.path.normpath(target)
                    # 文件名不允许出现双引号，出现即视为异常路径（也防参数注入）
                    if '"' in t or '\n' in t or '\r' in t:
                        self.send_json({'ok': False, 'error': '路径不合法'}, 400); return
                    # 文件还在 -> 打开目录并选中它；只剩目录 -> 打开目录；都没有 -> 明确报错
                    if os.path.isfile(t):
                        if sys.platform.startswith('win'):
                            subprocess.Popen('explorer /select,"%s"' % t)
                        elif sys.platform == 'darwin':
                            subprocess.Popen(['open', '-R', t])
                        else:
                            subprocess.Popen(['xdg-open', os.path.dirname(t)])
                        self.send_json({'ok': True, 'mode': 'select'}); return
                    d = t if os.path.isdir(t) else os.path.dirname(t)
                    if d and os.path.isdir(d):
                        if sys.platform.startswith('win'):
                            os.startfile(d)
                        elif sys.platform == 'darwin':
                            subprocess.Popen(['open', d])
                        else:
                            subprocess.Popen(['xdg-open', d])
                        self.send_json({'ok': True, 'mode': 'folder', 'path': d, 'missing': True}); return
                    self.send_json({'ok': False, 'error': '文件所在目录已不存在：' + (d or t)}, 404); return
                if what == 'data':
                    path = DATA_DIR
                elif what == 'readme':
                    path = os.path.join(APP_DIR, '使用说明.txt')
                elif what == 'lists':
                    path = LISTS_DIR
                else:
                    self.send_json({'ok': False, 'error': '未知目标'}, 400); return
                if os.path.isdir(path):
                    if sys.platform.startswith('win'):
                        os.startfile(path)
                    elif sys.platform == 'darwin':
                        subprocess.Popen(['open', path])
                    else:
                        subprocess.Popen(['xdg-open', path])
                elif os.path.isfile(path):
                    if sys.platform.startswith('win'):
                        os.startfile(path)
                    elif sys.platform == 'darwin':
                        subprocess.Popen(['open', path])
                    else:
                        subprocess.Popen(['xdg-open', path])
                else:
                    self.send_json({'ok': False, 'error': '路径不存在：' + path}, 404); return
                self.send_json({'ok': True, 'path': path}); return
            except Exception as ex:
                self.send_json({'ok': False, 'error': str(ex)}, 500); return

        # ----- FE-007 插件管理 / 自动打标 -----
        if p == '/api/plugins/install':
            import base64
            name = str(b.get('name') or 'plugin.kbplugin')
            data_b64 = str(b.get('data') or '')
            if not data_b64:
                self.send_json({'ok': False, 'error': '缺少插件包数据'}, 400); return
            try:
                raw = base64.b64decode(data_b64)
                fd, tmp = tempfile.mkstemp(suffix='.kbplugin')
                os.close(fd)
                with open(tmp, 'wb') as f:
                    f.write(raw)
                try:
                    ok, msg, pid = plugin_host.install_package(tmp)
                finally:
                    os.remove(tmp)
                if ok and PLUGIN_HOST:
                    PLUGIN_HOST.reload()
                self.send_json({'ok': ok, 'message': msg, 'id': pid}); return
            except Exception as ex:
                self.send_json({'ok': False, 'error': str(ex)}, 500); return

        if p == '/api/plugins/uninstall':
            pid = str(b.get('id') or '')
            ok, msg = plugin_host.uninstall_plugin(pid)
            if ok and PLUGIN_HOST:
                PLUGIN_HOST.reload()
            self.send_json({'ok': ok, 'message': msg}); return

        if p == '/api/plugins/rescan':
            n = 0
            if PLUGIN_HOST:
                n = len(PLUGIN_HOST.reload())
            self.send_json({'ok': True, 'count': n}); return

        if p == '/api/plugins/config':
            path = os.path.normpath((b.get('path') or '').strip().strip('"'))
            if not path or not os.path.isdir(path) or not _writable(path):
                self.send_json({'ok': False, 'error': '插件目录不存在或不可写'}, 400); return
            cfg = load_cfg()
            cfg['plugins_dir'] = path
            save_cfg(cfg)
            self.send_json({'ok': True, 'path': path}); return

        if p == '/api/plugins/toggle':
            pid = str(b.get('id') or '')
            if not pid:
                self.send_json({'ok': False, 'error': '缺少插件 id'}, 400); return
            enabled = bool(b.get('enabled'))
            cfg = load_cfg()
            pm = cfg.get('plugins_enabled')
            if not isinstance(pm, dict):
                pm = {}
            pm[pid] = enabled
            cfg['plugins_enabled'] = pm
            if pid == 'autotag' and b.get('topk') is not None:
                try:
                    cfg['autotag_topk'] = max(1, min(20, int(b.get('topk'))))
                except Exception:
                    pass
            save_cfg(cfg)
            self.send_json({'ok': True, 'id': pid, 'enabled': enabled}); return

        if p == '/api/plugins/engine/toggle':
            # v2.0 / Spec §11.6：写 engines/<id>.json 的 enabled。
            eid = str(b.get('id') or '').strip()
            if not eid:
                self.send_json({'ok': False, 'error': '缺少引擎 id'}, 400); return
            enabled = bool(b.get('enabled'))
            cfg = load_cfg()
            ok, err = plugin_framework.update_engine_config(
                _tagger_plugin_dir(cfg), eid, {'enabled': enabled})
            if not ok:
                self.send_json({'ok': False, 'error': err}, 400); return
            self.send_json({'ok': True, 'id': eid, 'enabled': enabled}); return

        if p == '/api/plugins/engine/config':
            # v2.0 / Spec §11.6：在线引擎 endpoint/auth/format/timeout 等配置。
            eid = str(b.get('id') or '').strip()
            if not eid:
                self.send_json({'ok': False, 'error': '缺少引擎 id'}, 400); return
            cfg = load_cfg()
            patch = {k: v for k, v in b.items() if k in plugin_framework.ENGINE_PATCH_RULES}
            if 'endpoint' in patch:
                ep = str(patch['endpoint'] or '').strip()
                if ep and not ep.startswith(('http://', 'https://')):
                    self.send_json({'ok': False,
                                    'error': 'endpoint 必须以 http:// 或 https:// 开头'}, 400)
                    return
                patch['endpoint'] = ep
            if 'auth_header' in patch:
                ah = '' if patch['auth_header'] is None else str(patch['auth_header'])
                if '\n' in ah or '\r' in ah:
                    self.send_json({'ok': False, 'error': 'auth_header 不得包含换行'}, 400)
                    return
                patch['auth_header'] = ah
            ok, err = plugin_framework.update_engine_config(
                _tagger_plugin_dir(cfg), eid, patch)
            if not ok:
                self.send_json({'ok': False, 'error': err}, 400); return
            self.send_json({'ok': True, 'error': '', 'id': eid}); return

        if p == '/api/autotag/run':
            cfg = load_cfg()
            batch_id = 'at' + str(int(time.time() * 1000))
            AUTOTAG_STATE[batch_id] = {'done': 0, 'total': 0,
                                       'state': 'QUEUED', 'last_error': ''}
            with AUTOTAG_LOCK:
                AUTOTAG_LAST.update(batch_id=batch_id, done=0, total=0,
                                    state='QUEUED', last_error='')
                AUTOTAG_LAST.pop('preview', None)
            # v2.0：engine_ids 优先，plugin_ids 保留兼容（语义同为引擎 id）。
            engine_ids = b.get('engine_ids') or b.get('plugin_ids') or []
            threading.Thread(target=_autotag_worker,
                             args=(batch_id, b.get('ids') or [],
                                   engine_ids, cfg),
                             daemon=True).start()
            self.send_json({'ok': True, 'queued': True,
                            'batch_id': batch_id, 'state': 'QUEUED'}); return

        self.send_error(404)

    def api_transcode_stream(self, q):
        """按需转码 WMA/APE → mp3：幂等缓存 + Range 206 + 并发 202 + LRU 2GB。"""
        fid = str(q.get('id') or '')
        if not fid.isdigit():
            self.send_json({'ok': False, 'error': 'id 参数无效'}, 400); return
        con = db()
        row = con.execute('SELECT id,path,mtime,size,ext FROM files WHERE id=?', (fid,)).fetchone()
        con.close()
        if not row:
            self.send_json({'ok': False, 'error': '文件不存在'}, 404); return

        cache = _transcode_cache_path(fid, row['mtime'], row['size'])
        if not os.path.isfile(cache):
            # 并发同 id：转码中不重复起 ffmpeg，直接返回 202 pending
            with _TRANSCODE_LOCK:
                if fid in _TRANSCODE_PENDING:
                    self.send_json({'pending': True}, 202); return
                ev = threading.Event()
                _TRANSCODE_PENDING[fid] = ev
            try:
                src = row['path']
                if not src or not os.path.isfile(src):
                    raise RuntimeError('源文件不存在：%s' % (src or ''))
                exe, _source = find_ffmpeg()
                if not exe:
                    raise RuntimeError('未找到可用的 ffmpeg，请在「转码器设置」中指定路径')
                os.makedirs(TRANSCODE_CACHE_DIR, exist_ok=True)
                # 临时文件也必须以 .mp3 结尾，否则 ffmpeg 无法推断 mp3 封装格式
                tmp = cache[:-4] + '.tmp_%d_%d.mp3' % (os.getpid(), threading.get_ident())
                cmd = [exe, '-y', '-i', src, '-codec:a', 'libmp3lame',
                       '-b:a', '128k', '-ar', '44100', tmp]
                flags = 0x08000000 if sys.platform == 'win32' else 0
                try:
                    cp = subprocess.run(cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, timeout=900,
                                        creationflags=flags)
                    if (cp.returncode != 0 or not os.path.isfile(tmp)
                            or os.path.getsize(tmp) == 0):
                        tail = (cp.stdout or b'').decode('utf-8', 'replace')[-800:]
                        raise RuntimeError('ffmpeg 转码失败：%s' %
                                           (tail or ('退出码 %d' % cp.returncode)))
                    os.replace(tmp, cache)  # 原子落盘，失败不留坏缓存
                finally:
                    try:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    except OSError:
                        pass
                _prune_transcode_cache(cache)
            except Exception as e:
                errlog.log('api/transcode/stream id=%s' % fid, e,
                           extra='src=%s' % (row['path'] or ''))
                self.send_json({'ok': False, 'error': str(e)[:500]}, 400); return
            finally:
                with _TRANSCODE_LOCK:
                    _TRANSCODE_PENDING.pop(fid, None)
                    ev.set()
        # 命中缓存：复用现有 Range 流（stream 本身未改动）
        self.stream(cache)

    def stream(self, real):
        size = os.path.getsize(real)
        ctype = mimetypes.guess_type(real)[0] or 'application/octet-stream'
        rg = self.headers.get('Range')
        start, end, status = 0, size - 1, 200
        if rg:
            m = re.match(r'bytes=(\d+)-(\d*)', rg)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            with open(real, 'rb') as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk: break
                    self.wfile.write(chunk); remaining -= len(chunk)
        except Exception:
            pass

def port_busy(port):
    """Windows 上 SO_REUSEADDR 可能让第二个实例也绑定成功，所以先主动探测一次。"""
    import socket as _s
    sk = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
    sk.settimeout(0.4)
    try:
        return sk.connect_ex(('127.0.0.1', port)) == 0
    finally:
        sk.close()


def make_server(port=None):
    """建库并绑定端口，返回已就绪的 ThreadingHTTPServer（不进入事件循环）。"""
    port = int(port or PORT)
    init_db()
    online_sources.init(DB_PATH)
    scan_engine.configure(DB_PATH, classify_file)
    global PLUGIN_HOST
    plugin_host.install_bundled(RES_DIR)
    PLUGIN_HOST = plugin_host.PluginHost(DB_PATH, load_cfg())
    PLUGIN_HOST.load_all()
    srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    srv.daemon_threads = True
    return srv


def main():
    URL = 'http://127.0.0.1:%d/' % PORT
    no_browser = '--no-browser' in sys.argv or os.environ.get('KB_NO_BROWSER') == '1'

    def open_browser():
        if no_browser:
            return
        try:
            webbrowser.open(URL)
        except Exception:
            pass

    if port_busy(PORT):
        print('本地曲库已经在运行：%s' % URL)
        print('已为你打开浏览器；如需重启，请先关闭之前那个服务窗口。')
        open_browser()
        try:
            input('\n按回车键关闭本窗口…')
        except Exception:
            pass
        sys.exit(0)
    try:
        srv = make_server(PORT)
    except OSError as e:
        print('启动失败：%s' % e)
        print('端口 %d 可能被别的程序占用。' % PORT)
        try:
            input('\n按回车键关闭本窗口…')
        except Exception:
            pass
        sys.exit(1)
    print('本地曲库运行于 %s' % URL)
    print('数据目录 %s' % DATA_DIR)
    print('关闭本窗口即停止服务。')
    threading.Timer(1.2, open_browser).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止服务。')


if __name__ == '__main__':
    main()
