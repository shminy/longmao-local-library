# -*- coding: utf-8 -*-
"""workspace 插件宿主（最小可用版）。

只做四件事：发现/校验 manifest、加载 register(ctx)、注册路由、提供静态 UI 资源。
插件数据全部在自身目录（%APPDATA%/本地曲库/plugins/<id>/），本体不碰插件库。
失败隔离：任何插件异常都记 errlog 并跳过，不影响主程序。
"""
import os, sys, json, sqlite3, importlib.util, re, shutil, threading, zipfile, tempfile

import errlog

API_VERSION = 1
KIND = 'workspace'
REQUIRED = ('id', 'name', 'version', 'kind', 'apiVersion', 'entry', 'ui')
ALLOWED_KINDS = (KIND,)
_SAFE_ID = re.compile(r'^[A-Za-z0-9_.-]+$')


def plugins_root():
    """插件根目录：%APPDATA%/本地曲库/plugins，可用 KB_PLUGINS_DIR 覆盖（便于测试）。"""
    env = os.environ.get('KB_PLUGINS_DIR')
    if env:
        return env
    appdata = os.environ.get('APPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming')
    return os.path.join(appdata, '本地曲库', 'plugins')


class HostContext:
    """注入给插件的宿主能力（最小集）。"""

    def __init__(self, plugin_dir, plugin_id, lib_db, cfg, manifest=None):
        self.plugin_dir = plugin_dir
        self.plugin_id = plugin_id
        self.lib_db = lib_db
        self.cfg = cfg
        self.manifest = manifest or {}
        self.routes = {}          # (method, path) -> fn(ctx, q, b) -> (status, obj)
        self.db = None
        self._con = None
        self.lock = threading.RLock()

    def register_route(self, method, path, fn):
        self.routes[(method.upper(), path)] = fn

    def plugin_path(self, sub=''):
        """插件目录内路径；禁止 .. 越界。"""
        if not sub:
            return self.plugin_dir
        norm = os.path.normpath(sub).replace('\\', '/')
        if norm.startswith('..') or os.path.isabs(norm):
            raise ValueError('plugin_path 越界: %s' % sub)
        return os.path.join(self.plugin_dir, norm)

    def library_query(self, sql, args=()):
        """只读查询主库 files 表。禁止任何写操作。"""
        s = (sql or '').strip().lower()
        if not s.startswith('select ') or ';' in sql:
            raise ValueError('仅允许只读单条 SELECT')
        if re.search(r'\b(insert|update|delete|drop|alter|create|attach|replace)\b', s):
            raise ValueError('禁止写操作')
        con = sqlite3.connect('file:' + self.lib_db + '?mode=ro', uri=True)
        try:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql, tuple(args))]
        finally:
            con.close()

    def library_path_of(self, file_id):
        rows = self.library_query('SELECT path FROM files WHERE id=?', (file_id,))
        return rows[0]['path'] if rows else None

    def open_plugin_db(self, name='cart.db'):
        path = self.plugin_path(name)
        con = sqlite3.connect(path, check_same_thread=False)
        con.row_factory = sqlite3.Row
        self.db = con
        self._con = con
        return con


def install_bundled(res_dir, plugins_dir=None):
    """把随程序分发的插件包安装到用户插件目录（已存在则跳过，不覆盖用户数据）。"""
    dst_root = plugins_dir or plugins_root()
    src_root = os.path.join(res_dir, 'bundled_plugins')
    if not os.path.isdir(src_root):
        # 源码开发：直接从 plugins/ 安装 workspace 插件
        src_root = os.path.join(res_dir, 'plugins')
        if not os.path.isdir(src_root):
            return []
        # 只装 workspace 类（有 manifest 且 kind=workspace），跳过打标插件
        names = [n for n in sorted(os.listdir(src_root))
                 if os.path.isfile(os.path.join(src_root, n, 'manifest.json'))]
    else:
        names = sorted(os.listdir(src_root)) if os.path.isdir(src_root) else []
    if not names:
        return []
    installed = []
    os.makedirs(dst_root, exist_ok=True)
    for name in names:
        src = os.path.join(src_root, name)
        dst = os.path.join(dst_root, name)
        if not os.path.isdir(src) or os.path.exists(dst):
            continue
        try:
            shutil.copytree(src, dst)
            installed.append(name)
        except Exception as e:
            errlog.log('plugin_host.install_bundled ' + name, e)
    return installed


def install_package(pkg_path, plugins_dir=None):
    """安装 .kbplugin（zip）到插件目录。返回 (ok, message, plugin_id)。"""
    dst_root = plugins_dir or plugins_root()
    try:
        if not zipfile.is_zipfile(pkg_path):
            return False, '不是有效的 .kbplugin 包（zip 格式）', ''
        with zipfile.ZipFile(pkg_path) as z:
            names = z.namelist()
            mf = next((n for n in names if n.count('/') <= 1 and n.rstrip('/').endswith('manifest.json')), None)
            if not mf:
                return False, '包内缺少 manifest.json', ''
            try:
                m = json.loads(z.read(mf).decode('utf-8'))
            except Exception as e:
                return False, 'manifest.json 解析失败: %s' % e, ''
            pid = m.get('id') or ''
            if not _SAFE_ID.match(pid):
                return False, '插件 id 非法: %s' % pid, ''
            if m.get('apiVersion') != API_VERSION or m.get('kind') not in ALLOWED_KINDS:
                return False, '插件 apiVersion/kind 不兼容', ''
            root_folder = mf.split('/')[0] if '/' in mf else ''
            dst = os.path.join(dst_root, pid)
            if os.path.exists(dst):
                return False, '插件 %s 已安装（先卸载再装）' % pid, pid
            tmp = tempfile.mkdtemp(prefix='kb_install_')
            try:
                z.extractall(tmp)
                src = os.path.join(tmp, root_folder) if root_folder else tmp
                shutil.move(src, dst)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            return True, '已安装 %s %s' % (m.get('name') or pid, m.get('version') or ''), pid
    except Exception as e:
        errlog.log('plugin_host.install_package', e)
        return False, '安装失败: %s' % e, ''


def uninstall_plugin(pid, plugins_dir=None):
    """卸载插件代码，保留数据目录（plugin_data/<id>）。"""
    if not _SAFE_ID.match(pid or ''):
        return False, '插件 id 非法'
    d = os.path.join(plugins_dir or plugins_root(), pid)
    if not os.path.isdir(d):
        return False, '插件未安装'
    try:
        shutil.rmtree(d)
        return True, '已卸载 %s（数据保留）' % pid
    except Exception as e:
        errlog.log('plugin_host.uninstall_plugin', e)
        return False, '卸载失败: %s' % e


class PluginHost:
    def __init__(self, lib_db, cfg=None):
        self.lib_db = lib_db
        self.cfg = cfg or {}
        self.root = plugins_root()
        self.plugins = {}     # id -> {'dir', 'manifest', 'ctx'}

    def read_manifest(self, plugin_dir):
        path = os.path.join(plugin_dir, 'manifest.json')
        if not os.path.isfile(path):
            return None, ['缺少 manifest.json']
        try:
            with open(path, encoding='utf-8') as f:
                m = json.load(f)
        except Exception as e:
            return None, ['manifest.json 解析失败: %s' % e]
        miss = [k for k in REQUIRED if not m.get(k)]
        if m.get('apiVersion') != API_VERSION:
            miss.append('apiVersion 不匹配（期望 %s）' % API_VERSION)
        if m.get('kind') not in ALLOWED_KINDS:
            miss.append('kind 不支持: %s' % m.get('kind'))
        pid = m.get('id') or ''
        if not _SAFE_ID.match(pid):
            miss.append('id 含非法字符')
        entry = m.get('entry') or ''
        if entry and not os.path.isfile(os.path.join(plugin_dir, entry)):
            miss.append('入口文件不存在: %s' % entry)
        ui = m.get('ui') or {}
        uientry = ui.get('entry') or ''
        if uientry and not os.path.isfile(os.path.join(plugin_dir, uientry)):
            miss.append('UI 入口不存在: %s' % uientry)
        return m, miss

    def discover(self):
        """扫描插件目录，返回 (可用列表, 问题列表)。不执行任何插件代码。"""
        ok, bad = [], []
        if not os.path.isdir(self.root):
            return ok, bad
        for name in sorted(os.listdir(self.root)):
            d = os.path.join(self.root, name)
            if not os.path.isdir(d):
                continue
            mf = os.path.join(d, 'manifest.json')
            if os.path.isfile(mf):
                try:
                    raw = json.load(open(mf, encoding='utf-8'))
                    if raw.get('type') == 'tagger' or raw.get('kind') == 'tagger':
                        continue  # 旧打标插件由 plugin_framework 处理
                except Exception:
                    pass
            m, miss = self.read_manifest(d)
            if miss:
                bad.append({'id': name, 'dir': d, 'missing': miss})
            else:
                ok.append({'id': m['id'], 'name': m.get('name') or m['id'],
                           'dir': d, 'manifest': m})
        return ok, bad

    def load_all(self):
        """加载所有可用插件，调 register(ctx)。失败隔离。"""
        ok, bad = self.discover()
        for item in ok:
            pid = item['id']
            try:
                entry = os.path.join(item['dir'], item['manifest']['entry'])
                spec = importlib.util.spec_from_file_location('kbplugin_' + pid.replace('.', '_'), entry)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if not hasattr(mod, 'register'):
                    raise RuntimeError('缺少 register(ctx)')
                ctx = HostContext(item['dir'], pid, self.lib_db, self.cfg, item['manifest'])
                mod.register(ctx)
                self.plugins[pid] = {'dir': item['dir'], 'manifest': item['manifest'], 'ctx': ctx}
            except Exception as e:
                errlog.log('plugin_host.load_all ' + pid, e)
                bad.append({'id': pid, 'dir': item['dir'], 'missing': ['加载失败: %s' % e]})
        return bad

    def all_plugins(self):
        """统一列表：workspace 插件（本宿主）+ 打标插件（旧框架）。"""
        result = []
        ok, bad = self.discover()
        loaded = set(self.plugins)
        for item in ok:
            m = item['manifest']
            result.append({'id': m['id'], 'name': m.get('name') or m['id'],
                           'kind': m.get('kind') or 'workspace',
                           'version': m.get('version') or '',
                           'ready': m['id'] in loaded,
                           'missing': [], 'enabled': True,
                           'builtin': os.path.basename(os.path.dirname(item['dir'])) == 'bundled_plugins'})
        for item in bad:
            m = item.get('missing') or []
            result.append({'id': item['id'], 'name': item['id'], 'kind': 'workspace',
                           'version': '', 'ready': False, 'missing': m,
                           'enabled': False, 'builtin': False})
        # 打标插件（旧框架）
        try:
            import plugin_framework
            dirs = []
            cfg_dir = self.cfg.get('plugins_dir')
            if cfg_dir:
                dirs.append(cfg_dir)
            dirs.append(plugin_framework.DEFAULT_PLUGINS_DIR)
            res_plugins = os.path.join(getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__))), 'plugins')
            if os.path.isdir(res_plugins):
                dirs.append(res_plugins)
            seen = {x['id'] for x in result}
            for pdir in dirs:
                for x in plugin_framework.discover_plugins(pdir):
                    if x['id'] in seen:
                        continue
                    seen.add(x['id'])
                    result.append({'id': x['id'], 'name': x.get('name') or x['id'],
                                   'kind': 'tagger', 'version': x.get('version') or '',
                                   'ready': bool(x.get('ready')), 'missing': x.get('missing') or [],
                                   'enabled': bool(x.get('enabled')), 'builtin': False})
        except Exception:
            pass
        return result

    def reload(self):
        """重载插件（安装/卸载后调用）。"""
        self.plugins.clear()
        return self.load_all()

    def ui_entries(self):
        return [
            {'id': pid, 'name': p['manifest'].get('name') or pid,
             'icon': p['manifest'].get('ui', {}).get('icon') or '◫',
             'entry': '/plugins/%s/ui' % pid}
            for pid, p in self.plugins.items()
        ]

    def route(self, method, path):
        """查插件路由。path 形如 /plugins/kb.cart/api/cart。"""
        if not path.startswith('/plugins/'):
            return None, None
        parts = path.split('/')
        if len(parts) < 3:
            return None, None
        pid = parts[2]
        p = self.plugins.get(pid)
        if not p:
            return None, None
        sub = '/' + '/'.join(parts[3:]) if len(parts) > 3 else '/'
        return p['ctx'], sub

    def dispatch(self, method, path, q, b):
        """返回 (status, obj)；无路由返回 (None, None)。"""
        ctx, sub = self.route(method, path)
        if not ctx:
            return None, None
        fn = ctx.routes.get((method.upper(), sub))
        if not fn:
            return 404, {'ok': False, 'error': '插件路由不存在: %s' % sub}
        try:
            with ctx.lock:
                r = fn(ctx, q, b)
            if isinstance(r, tuple) and len(r) == 2:
                return r
            return 200, r
        except Exception as e:
            errlog.log('plugin_host.dispatch ' + path, e)
            return 500, {'ok': False, 'error': '插件内部错误（详见 errors.log）'}

    def static_ui(self, path):
        """返回 (content, ctype)；非 UI 路径返回 (None, None)。"""
        ctx, sub = self.route('GET', path)
        if not ctx:
            return None, None
        ui = ctx.manifest.get('ui', {})
        ui_entry = (ui.get('entry') or 'ui/index.html').split('/')[0]
        if sub in ('/' + ui_entry, '/' + ui_entry + '/'):
            rel = 'index.html'
        elif sub.startswith('/' + ui_entry + '/'):
            rel = sub[len('/' + ui_entry + '/'):]
        else:
            return None, None
        if not rel or '.' in os.path.basename(rel) and not os.path.basename(rel).endswith(('.html', '.js', '.css', '.png', '.svg')):
            return None, None
        real = ctx.plugin_path(os.path.join(ui_entry, rel))
        if not os.path.isfile(real):
            return None, None
        data = open(real, 'rb').read()
        ctype = 'text/html; charset=utf-8' if real.endswith('.html') else \
                'application/javascript; charset=utf-8' if real.endswith('.js') else \
                'text/css; charset=utf-8' if real.endswith('.css') else \
                'image/png' if real.endswith('.png') else 'image/svg+xml' if real.endswith('.svg') else \
                'application/octet-stream'
        return data, ctype
