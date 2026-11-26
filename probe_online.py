# -*- coding: utf-8 -*-
"""源码级在线搜索探针：起独立 server，打真实 API，打印每条返回的原始内容。

用法：
  python probe_online.py                     # 默认测 众人说话 / rain / 脚步
  python probe_online.py 关键词1 关键词2     # 指定词
环境变量 KB_DATA_DIR 控制数据目录；默认用临时目录（不碰正式库）。
不改代码、不打包即可复现在线搜索链路问题。
"""
import os
import sys
import json
import time
import socket
import tempfile
import subprocess

BASE = os.path.dirname(os.path.abspath(__file__))


def pick_port():
    for p in range(18991, 18996):
        s = socket.socket()
        try:
            s.bind(('127.0.0.1', p))
            return p
        except OSError:
            pass
        finally:
            s.close()
    return None


def request(url, data=None, timeout=40):
    import urllib.request
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode('utf-8', 'replace')


def main():
    qs = sys.argv[1:] or ['众人说话', 'rain', '脚步']
    port = pick_port()
    if not port:
        print('NO_PORT')
        return 1
    data_dir = os.environ.get('KB_DATA_DIR') or os.path.join(tempfile.gettempdir(), 'kb_probe_online')
    os.makedirs(data_dir, exist_ok=True)
    env = os.environ.copy()
    env.update({'KB_NO_BROWSER': '1', 'KB_DATA_DIR': data_dir,
                'KB_PORT': str(port), 'PYTHONDONTWRITEBYTECODE': '1'})
    flags = 0x08000000 if sys.platform == 'win32' else 0
    proc = subprocess.Popen([sys.executable, 'server.py'], cwd=BASE, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=flags)
    try:
        base = 'http://127.0.0.1:%d' % port
        deadline = time.time() + 15
        while time.time() < deadline:
            if proc.poll() is not None:
                print('SERVER_EXIT', proc.stdout.read().decode('utf-8', 'replace')[-1500:])
                return 1
            try:
                request(base + '/api/stats', timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        else:
            print('SERVER_TIMEOUT')
            return 1

        print('SOURCES', request(base + '/api/online/sources')[1])
        print('SEARCHMAP', request(base + '/api/searchmap')[1][:220])
        for q in qs:
            body = json.dumps({'q': q, 'limit': 10}).encode()
            try:
                st, raw = request(base + '/api/online/search', body)
                d = json.loads(raw)
                items = d.get('items') or []
                print('\nQ', q, 'HTTP', st, 'ok', d.get('ok'), 'items', len(items),
                      'error', d.get('error'))
                for it in items[:3]:
                    print('  ', it.get('cn_name'), '|', (it.get('title') or '')[:50])
            except Exception as ex:
                print('\nQ', q, 'EXC', type(ex).__name__, str(ex)[:300])
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == '__main__':
    sys.exit(main())
