# -*- coding: utf-8 -*-
"""FE-008 · ReadDirectoryChangesW 目录监听（零第三方依赖）。"""
import os
import sys
import time
import threading
import ctypes
from ctypes import wintypes

AUDIO_EXTS = {'.wav', '.mp3', '.flac', '.aif', '.aiff', '.m4a',
              '.aac', '.ogg', '.wma', '.ape', '.opus', '.mp4'}
SKIP_DIRS = {'$recycle.bin', 'system volume information', '.git', '__pycache__',
             '.workbuddy', 'node_modules', '.svn', '.idea', '.vscode', '__macosx'}

FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE = 0x00000007
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_ACTION_ADDED = 0x00000001
FILE_ACTION_RENAMED_NEW_NAME = 0x00000005
BUFFER_SIZE = 64 * 1024
WAIT_TIMEOUT = 500


class OVERLAPPED(ctypes.Structure):
    _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p),
                ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD),
                ('hEvent', wintypes.HANDLE)]


class _Handle:
    def __init__(self):
        self.threads = []
        self.events = []
        self.handles = []
        self.errors = []
        self.reconcile_needed = False
        self.running = True


def _kernel():
    if sys.platform != 'win32':
        return None
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                              wintypes.HANDLE]
    k.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                        wintypes.BOOL, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD),
                                        ctypes.c_void_p, ctypes.c_void_p]
    k.CreateEventW.restype = wintypes.HANDLE
    k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                               wintypes.LPCWSTR]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                      ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    k.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _wanted(path):
    name = os.path.basename(path)
    if name.startswith('._') or os.path.splitext(name)[1].lower() not in AUDIO_EXTS:
        return False
    parts = os.path.dirname(path).lower().split(os.sep)
    return not any(p in SKIP_DIRS for p in parts)


def _parse(buf, size, root):
    out, pos = [], 0
    while pos + 12 <= size:
        nxt = ctypes.c_uint32.from_buffer_copy(buf[pos:pos + 4]).value
        act = ctypes.c_uint32.from_buffer_copy(buf[pos + 4:pos + 8]).value
        ln = ctypes.c_uint32.from_buffer_copy(buf[pos + 8:pos + 12]).value
        name = bytes(buf[pos + 12:pos + 12 + ln]).decode('utf-16le', 'ignore').rstrip('\x00')
        if act in (FILE_ACTION_ADDED, FILE_ACTION_RENAMED_NEW_NAME) and name:
            full = os.path.normpath(os.path.join(root, name))
            if _wanted(full):
                out.append({'path': full, 'action': str(act)})
        if nxt <= 0:
            break
        pos += nxt
    return out


def _watch(root, on_batch, on_error, h, k):
    ev = k.CreateEventW(None, True, False, None)
    h.events.append(ev)
    fh = k.CreateFileW(root, FILE_LIST_DIRECTORY, FILE_SHARE, None, OPEN_EXISTING,
                       FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED, None)
    if fh == wintypes.HANDLE(-1).value:
        h.errors.append({'code': 'OPEN', 'root': root})
        h.reconcile_needed = True
        if on_error:
            on_error('OPEN:' + root)
        return
    h.handles.append(fh)
    buf = ctypes.create_string_buffer(BUFFER_SIZE)
    ov = OVERLAPPED()
    while h.running:
        ctypes.memset(ctypes.byref(ov), 0, ctypes.sizeof(OVERLAPPED))
        ov.hEvent = ev
        ok = k.ReadDirectoryChangesW(fh, buf, BUFFER_SIZE, True,
                                     FILE_ACTION_ADDED | FILE_ACTION_RENAMED_NEW_NAME,
                                     None, ctypes.byref(ov), None)
        if not ok:
            h.errors.append({'code': 'READ', 'root': root,
                             'error': ctypes.get_last_error()})
            h.reconcile_needed = True
            if on_error:
                on_error('READ:' + root)
            time.sleep(1)
            continue
        if k.WaitForSingleObject(ev, WAIT_TIMEOUT) != 0:
            continue
        got = wintypes.DWORD()
        if not k.GetOverlappedResult(fh, ctypes.byref(ov), ctypes.byref(got), False):
            h.errors.append({'code': 'RESULT', 'root': root,
                             'error': ctypes.get_last_error()})
            h.reconcile_needed = True
            if on_error:
                on_error('RESULT:' + root)
            continue
        if got.value <= 0 or got.value > BUFFER_SIZE:
            h.errors.append({'code': 'OVERFLOW', 'root': root, 'bytes': got.value})
            h.reconcile_needed = True
            if on_error:
                on_error('OVERFLOW:' + root)
            continue
        batch = _parse(buf.raw, got.value, root)
        if batch and on_batch:
            on_batch(batch)
    k.CancelIoEx(fh, None)
    k.CloseHandle(fh)


def start(roots, on_batch, on_error=None):
    h = _Handle()
    k = _kernel()
    if not k:
        h.errors.append({'code': 'PLATFORM'})
        h.reconcile_needed = True
        if on_error:
            on_error('PLATFORM')
        return h
    for root in roots or []:
        t = threading.Thread(target=_watch,
                             args=(os.path.normpath(root), on_batch, on_error, h, k),
                             name='kb-watch-' + str(len(h.threads)), daemon=True)
        h.threads.append(t)
        t.start()
    return h


def stop(handle):
    if not handle:
        return
    handle.running = False
    for t in handle.threads:
        t.join(timeout=5)
