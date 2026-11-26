# -*- coding: utf-8 -*-
"""FE-009 · 在线音频流代理：白名单 / Range / Referer / 并发上限。"""
import threading
import urllib.request
import urllib.error

UA = 'LocalMusicLibrary/1.0'
MAX_BYTES = 64 * 1024 * 1024
_SEM = threading.Semaphore(2)


def stream(handler, meta, method='GET'):
    url = meta.get('url') or ''
    if not url:
        handler.send_json({'ok': False, 'error': '缺少流地址'}, 400)
        return
    if not _SEM.acquire(timeout=10):
        handler.send_json({'ok': False, 'error': '代理并发已满'}, 429)
        return
    try:
        headers = {'User-Agent': UA, 'Accept': 'audio/*,*/*;q=0.8'}
        if meta.get('referer'):
            headers['Referer'] = meta['referer']
        rng = handler.headers.get('Range')
        if rng:
            headers['Range'] = rng
        req = urllib.request.Request(url, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=25)
        except urllib.error.HTTPError as ex:
            handler.send_json({'ok': False, 'error': 'upstream %d' % ex.code,
                               'range': bool(rng)}, 502)
            return
        except Exception as ex:
            handler.send_json({'ok': False, 'error': str(ex)[:200], 'range': bool(rng)}, 502)
            return
        with resp:
            ctype = resp.headers.get('Content-Type') or 'application/octet-stream'
            total = int(resp.headers.get('Content-Length') or 0)
            if total > MAX_BYTES:
                handler.send_json({'ok': False, 'error': '文件超过代理体积上限'}, 413)
                return
            handler.send_response(resp.status)
            handler.send_header('Content-Type', ctype)
            handler.send_header('Accept-Ranges', resp.headers.get('Accept-Ranges') or 'bytes')
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('Connection', 'close')
            if resp.headers.get('Content-Range'):
                handler.send_header('Content-Range', resp.headers['Content-Range'])
            if resp.headers.get('Content-Length'):
                handler.send_header('Content-Length', resp.headers['Content-Length'])
            handler.end_headers()
            if method == 'HEAD' or handler.command == 'HEAD':
                return
            sent = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                sent += len(chunk)
                if sent > MAX_BYTES:
                    break
                handler.wfile.write(chunk)
    except Exception as ex:
        try:
            if not handler._headers_sent:
                handler.send_json({'ok': False, 'error': str(ex)[:200]}, 502)
        except Exception:
            pass
    finally:
        _SEM.release()
