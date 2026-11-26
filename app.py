# -*- coding: utf-8 -*-
"""
本地曲库 · 桌面应用外壳
- 启动内置 HTTP 服务（127.0.0.1）
- 用 Edge/Chrome 的 --app 模式打开无地址栏窗口，看起来就是一个本地应用
- 托盘图标常驻：打开界面 / 打开数据目录 / 打开清单目录 / 退出
- 单实例：已在运行则只把窗口唤到前台，不再起第二份服务
- 数据目录：exe 同级的 data/（不可写时退回 %LOCALAPPDATA%\\LocalMusicLibrary）
"""
import os
import sys
import json
import time
import socket
import shutil
import threading
import subprocess
import traceback
import tempfile

import server as core

APP_NAME = '本地曲库'
URL_PATH = '/'
AUMI = 'LocalMusicLibrary.App'   # 外壳进程 / Edge --app 窗口 / 快捷方式 共用，任务栏合并为一个龙猫图标


# ---------------------------------------------------------------- 基础工具
def log(msg):
    try:
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + str(msg)
        with open(os.path.join(core.DATA_DIR, 'app.log'), 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def fatal(msg):
    log('FATAL ' + msg)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, APP_NAME, 0x10)
    except Exception:
        pass


def acquire_instance_lock():
    """进程级单实例锁：Windows 命名互斥量，进程存活期间一直持有。

    返回 (locked, handle)。locked=False 表示已有实例正在运行。
    降级：非 Windows 或 API 异常时返回 True（不阻断启动），避免锁本身把应用锁死。
    """
    if os.name != 'nt':
        return True, None
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        name = 'Local\\LocalMusicLibrary_SingleInstance'
        k32.GetLastError.restype = ctypes.c_uint32
        h = k32.CreateMutexW(None, 1, name)   # bInitialOwner=1：创建即持有
        if not h:
            return True, None
        err = k32.GetLastError()              # 必须紧跟 CreateMutexW 调用
        if err == 183:                        # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False, None
        return True, h                        # 句柄必须留引用，随进程存活
    except Exception:
        return True, None


def release_instance_lock(h):
    if not h or os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass


def focus_running_window():
    """把已运行实例的应用窗口唤到前台：按标题匹配 Edge/Chrome --app 窗口。"""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        hits = []

        def cb(hwnd, _):
            if not u32.IsWindowVisible(hwnd):
                return True
            n = u32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value or ''
            if ('本地曲库' in title) and ('频谱' not in title):
                hits.append(hwnd)
            return True

        u32.EnumWindows(EnumWindowsProc(cb), 0)
        if not hits:
            return False
        hwnd = hits[0]
        SW_RESTORE = 9
        if u32.IsIconic(hwnd):
            u32.ShowWindow(hwnd, SW_RESTORE)
        u32.SetForegroundWindow(hwnd)
        u32.BringWindowToTop(hwnd)
        return True
    except Exception:
        return False


def http_ok(port, timeout=0.6):
    """端口上跑的是不是本应用（/api/stats 能返回文件数）。"""
    try:
        s = socket.create_connection(('127.0.0.1', port), timeout)
        s.settimeout(timeout)
        s.sendall(b'GET /api/stats HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n')
        buf = b''
        while len(buf) < 4096:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        return b'"files"' in buf or b'"total"' in buf
    except Exception:
        return False


def free_port(start=18770, end=18830):
    for p in range(start, end):
        if not core.port_busy(p):
            return p
    return start


# ---------------------------------------------------------------- 数据准备
def seed_data():
    """首次运行时把打包内附的种子库放到数据目录。"""
    db = core.DB_PATH
    if os.path.exists(db) and os.path.getsize(db) > 0:
        return
    seed = os.path.join(core.RES_DIR, 'seed_library.db')
    if not os.path.exists(seed):
        log('没有种子库，将创建空库')
        return
    os.makedirs(os.path.dirname(db), exist_ok=True)
    shutil.copy2(seed, db)
    log('已从种子库初始化：%s' % db)


# ---------------------------------------------------------------- 任务栏图标 / AppUserModelID
def set_process_aumi():
    """给本进程声明 AppUserModelID，使托盘/窗口与快捷方式归为同一应用。"""
    if os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(AUMI)
    except Exception:
        pass


def ensure_taskbar_shortcut():
    """在开始菜单放一个带龙猫图标的快捷方式，供用户固定到任务栏。

    窗口图标由 index.html 的 favicon（龙猫）+ Edge --app-user-model-id 统一，
    不再出现额外的 Edge 地球图标。
    """
    if os.name != 'nt':
        return
    try:
        start_menu = os.path.join(os.environ.get('APPDATA', ''),
                                  'Microsoft', 'Windows', 'Start Menu', 'Programs')
        link_dir = os.path.join(start_menu, APP_NAME)
        os.makedirs(link_dir, exist_ok=True)
        link = os.path.join(link_dir, APP_NAME + '.lnk')
        if os.path.isfile(link):
            return
        exe = sys.executable
        ico = os.path.join(core.RES_DIR, 'assets', 'app.ico')
        ps_file = os.path.join(tempfile.gettempdir(), 'kb_make_shortcut.ps1')
        with open(ps_file, 'w', encoding='utf-8') as f:
            f.write(
                "param($link,$exe,$ico)\n"
                "$ws = New-Object -ComObject WScript.Shell\n"
                "$sc = $ws.CreateShortcut($link)\n"
                "$sc.TargetPath = $exe\n"
                "$sc.WorkingDirectory = Split-Path $exe\n"
                "$sc.IconLocation = $ico\n"
                "$sc.Description = '本地曲库 · 音效素材管理'\n"
                "$sc.Save()\n"
            )
        subprocess.run(['powershell', '-NoProfile', '-NonInteractive',
                        '-ExecutionPolicy', 'Bypass', '-File', ps_file,
                        link, exe, ico + ',0'],
                       capture_output=True, creationflags=0x08000000)
        log('已生成开始菜单快捷方式：%s' % link)
    except Exception:
        log('生成快捷方式失败：\n' + traceback.format_exc())


# ---------------------------------------------------------------- 浏览器窗口
def find_browser():
    cands = [
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    ]
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


class AppWindow:
    def __init__(self, url):
        self.url = url
        self.proc = None
        self.browser = find_browser()

    def open(self):
        if self.browser:
            base = os.environ.get('LOCALAPPDATA') or core.DATA_DIR
            prof = os.path.join(base, 'LocalMusicLibrary', 'window-profile')
            os.makedirs(prof, exist_ok=True)
            args = [self.browser, '--app=' + self.url + URL_PATH,
                    '--user-data-dir=' + prof,
                    '--app-user-model-id=' + AUMI,
                    '--window-size=1560,960',
                    '--no-first-run', '--no-default-browser-check',
                    '--disable-features=Translate,msEdgeSidebarV2',
                    '--disable-extensions']
            try:
                self.proc = subprocess.Popen(args, close_fds=True)
                log('已用 %s 打开应用窗口' % os.path.basename(self.browser))
                return
            except Exception:
                log('打开应用窗口失败：\n' + traceback.format_exc())
        # 兜底：系统默认浏览器
        try:
            import webbrowser
            webbrowser.open(self.url + URL_PATH)
        except Exception:
            pass

    def close(self):
        if not self.proc:
            return
        try:
            subprocess.run(['taskkill', '/PID', str(self.proc.pid), '/T', '/F'],
                           capture_output=True, creationflags=0x08000000)
        except Exception:
            pass
        self.proc = None


# ---------------------------------------------------------------- 托盘
def make_image():
    """托盘图标：优先用 assets/app.png（用户提供的 logo），失败再绘制兜底。"""
    from PIL import Image
    p = os.path.join(core.RES_DIR, 'assets', 'app.png')
    if os.path.isfile(p):
        try:
            return Image.open(p).convert('RGBA')
        except Exception:
            pass
    from PIL import ImageDraw
    S = 256
    img = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([6, 6, S - 6, S - 6], fill=(18, 15, 12, 255), outline=(240, 200, 106, 255), width=10)
    bars = [(0.34, 0.26), (0.43, 0.52), (0.52, 0.78), (0.61, 0.44), (0.70, 0.22)]
    w = 22
    for cx, h in bars:
        x = int(S * cx - w / 2)
        top = int(S * (0.5 - h / 2))
        bot = int(S * (0.5 + h / 2))
        d.rounded_rectangle([x, top, x + w, bot], radius=11, fill=(245, 203, 108, 255))
    return img


def run_tray(window, srv, port):
    import pystray
    from pystray import MenuItem as Item

    def on_open(icon=None, item=None):
        window.open()

    def on_data(icon=None, item=None):
        os.startfile(core.DATA_DIR)

    def on_lists(icon=None, item=None):
        d = core.LISTS_DIR
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def on_about(icon=None, item=None):
        # pystray 菜单回调里同步弹模态框会被菜单抢走输入，确定按钮点不动。
        # 延迟到菜单关闭后再弹，确保「确定 / X」都能关掉。
        import ctypes
        msg = ('本地曲库\n\n服务地址：%s\n数据目录：%s\n清单目录：%s\n\n关闭窗口不会退出，'
               '可从托盘图标重新打开；要完全退出请点「退出」。' % (
                   window.url + URL_PATH, core.DATA_DIR, core.LISTS_DIR))

        def show():
            try:
                ctypes.windll.user32.MessageBoxW(0, msg, APP_NAME, 0x40)
            except Exception:
                pass

        threading.Timer(0.25, show).start()

    quit_flag = {'v': False}

    def on_quit(icon=None, item=None):
        quit_flag['v'] = True          # 先置标志，主流程据此真正退出
        log('用户退出')
        try:
            window.close()
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass
            icon.stop()

    menu = pystray.Menu(
        Item('打开界面', on_open, default=True),
        Item('打开数据目录', on_data),
        Item('打开清单目录', on_lists),
        pystray.Menu.SEPARATOR,
        Item('关于', on_about),
        Item('退出', on_quit),
    )
    icon = pystray.Icon(APP_NAME, make_image(), APP_NAME, menu)
    icon.run()
    return quit_flag['v']


def selftest():
    """--selftest：检查打包后依赖与资源是否齐全（结果弹窗 + 落到临时文件）。"""
    import importlib
    lines = []
    for m in ('server', 'scan_engine', 'win_watcher', 'usn', 'tagger', 'audio_meta',
              'mutagen', 'PIL', 'pystray', 'openpyxl', 'docx'):
        try:
            mod = importlib.import_module(m)
            ver = getattr(mod, '__version__', '') or ''
            lines.append('OK   %-12s %s' % (m, ver))
        except Exception as e:
            lines.append('FAIL %-12s %s' % (m, e))
    for f in ('index.html', 'assets/logo.png', 'assets/carbon.png', 'assets/app.ico'):
        p = os.path.join(core.RES_DIR, f)
        lines.append(('OK   ' if os.path.isfile(p) else 'FAIL ') + f)
    lines.append('')
    lines.append('RES_DIR = ' + core.RES_DIR)
    lines.append('DATA_DIR = ' + core.DATA_DIR)
    lines.append('LISTS_DIR = ' + core.LISTS_DIR)
    msg = '\n'.join(lines)
    try:
        out = os.path.join(os.environ.get('TEMP') or '.', 'kb_selftest.txt')
        with open(out, 'w', encoding='utf-8') as fh:
            fh.write(msg)
    except Exception:
        pass
    if '--quiet' in sys.argv:
        print(msg)
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, '本地曲库 · 自检', 0x40)
    except Exception:
        print(msg)


# ---------------------------------------------------------------- FE-008 静默监听
_WATCH_HANDLE = None
_USN_STOP = threading.Event()


def _enqueue(batch):
    paths = [x.get('path') if isinstance(x, dict) else x for x in batch or []]
    try:
        core.enqueue_pending(paths)
    except Exception as ex:
        core.errlog.log('silent enqueue', ex)


def _watch_error(reason):
    try:
        core.mark_reconcile_needed(reason)
    except Exception as ex:
        core.errlog.log('silent watch error', ex)


def _usn_loop(roots):
    import usn
    states = core.get_usn_state()
    while not _USN_STOP.is_set():
        for drive in roots:
            if _USN_STOP.is_set():
                break
            st = states.get(drive) or {}
            records, new = usn.read_since(drive, st)
            if new.get('ok'):
                states[drive] = new
                core.set_usn_state(states)
                if records:
                    _enqueue(records)
            else:
                _watch_error('usn:' + str(new.get('reason') or 'unknown'))
                states[drive] = new
                core.set_usn_state(states)
                return
        _USN_STOP.wait(2)


def start_silent():
    global _WATCH_HANDLE
    try:
        cfg = core.get_silent_config()
    except Exception as ex:
        core.errlog.log('silent config', ex)
        return
    if not cfg.get('enabled') or not cfg.get('roots'):
        return
    roots = [r for r in cfg['roots'] if os.path.isdir(r)]
    if not roots:
        return
    import usn
    if usn.probe():
        threading.Thread(target=_usn_loop, args=(roots,), name='kb-usn', daemon=True).start()
    else:
        import win_watcher
        _WATCH_HANDLE = win_watcher.start(roots, _enqueue, on_error=_watch_error)
        if getattr(_WATCH_HANDLE, 'reconcile_needed', False):
            _watch_error('watcher:' + str(_WATCH_HANDLE.errors[:2]))
    try:
        core.run_reconcile()
    except Exception as ex:
        core.errlog.log('silent reconcile', ex)


def stop_silent():
    global _WATCH_HANDLE
    _USN_STOP.set()
    if _WATCH_HANDLE:
        try:
            import win_watcher
            win_watcher.stop(_WATCH_HANDLE)
        except Exception:
            pass
        _WATCH_HANDLE = None


# ---------------------------------------------------------------- 主流程
def main():
    if '--selftest' in sys.argv:
        selftest()
        return
    if '--console' in sys.argv:
        pass

    # 单实例锁必须最先判定：早于任何窗口/数据初始化，避免第二次启动留下痕迹
    locked, lock_handle = acquire_instance_lock()
    if not locked:
        ok = focus_running_window()
        log('检测到已有实例，已唤起窗口=%s；本次启动退出' % ok)
        if not ok:
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    0, '本地曲库已在运行，请查看任务栏窗口。', APP_NAME, 0x40)
            except Exception:
                pass
        return

    log('启动，DATA_DIR=%s RES_DIR=%s' % (core.DATA_DIR, core.RES_DIR))
    set_process_aumi()
    ensure_taskbar_shortcut()
    seed_data()

    # 兜底：锁机制失效（如旧版残留进程）时，仍用端口探测避免起第二份服务
    if http_ok(core.PORT):
        ok = focus_running_window()
        log('端口 %d 已有本应用服务，已唤起窗口=%s；本次启动退出' % (core.PORT, ok))
        release_instance_lock(lock_handle)
        return

    port = core.PORT if not core.port_busy(core.PORT) else free_port()
    try:
        srv = core.make_server(port)
    except Exception:
        fatal('服务启动失败：\n\n' + traceback.format_exc())
        return

    url = 'http://127.0.0.1:%d' % port
    threading.Thread(target=srv.serve_forever, name='http', daemon=True).start()
    log('服务已启动 %s（库文件 %d 字节）' % (url, os.path.getsize(core.DB_PATH)))
    start_silent()

    window = AppWindow(url)
    window.open()
    try:
        user_quit = run_tray(window, srv, port)
        if user_quit is True:
            # 用户点托盘「退出」：真正收尾，进程结束释放端口与 exe 占用
            log('用户已退出，正在关闭服务与窗口')
            return
        # 托盘消息循环意外返回（无托盘环境 / 图标被系统回收）时，服务仍常驻
        log('托盘循环意外返回，转入常驻模式')
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    except Exception:
        log('托盘不可用，退化为常驻进程：\n' + traceback.format_exc())
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    finally:
        stop_silent()
        try:
            srv.shutdown()
        except Exception:
            pass
        release_instance_lock(lock_handle)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        fatal('本地曲库启动异常：\n\n' + traceback.format_exc())
