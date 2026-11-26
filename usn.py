# -*- coding: utf-8 -*-
"""FE-008 · NTFS USN Journal 增量读取（需管理员，失败由调用方降级）。"""
import os
import sys
import struct
import ctypes
from ctypes import wintypes

AUDIO_EXTS = {'.wav', '.mp3', '.flac', '.aif', '.aiff', '.m4a',
              '.aac', '.ogg', '.wma', '.ape', '.opus', '.mp4'}
SKIP_DIRS = {'$recycle.bin', 'system volume information', '.git', '__pycache__',
             '.workbuddy', 'node_modules', '.svn', '.idea', '.vscode', '__macosx'}

FSCTL_QUERY_USN_JOURNAL = 0x000900f4
FSCTL_READ_USN_JOURNAL = 0x000900bb
USN_REASON_DATA_OVERWRITE = 0x00000001
USN_REASON_DATA_EXTEND = 0x00000002
USN_REASON_DATA_TRUNCATION = 0x00000004
USN_REASON_FILE_CREATE = 0x00000100
USN_REASON_RENAME_OLD_NAME = 0x00001000
USN_REASON_RENAME_NEW_NAME = 0x00002000
REASON_MASK = (USN_REASON_DATA_OVERWRITE | USN_REASON_DATA_EXTEND |
               USN_REASON_DATA_TRUNCATION | USN_REASON_FILE_CREATE |
               USN_REASON_RENAME_OLD_NAME | USN_REASON_RENAME_NEW_NAME)
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
ERROR_NO_MORE_FILES = 38
BUFFER_SIZE = 64 * 1024
LAST_REASON = ''
_FRN_CACHE = {}


class READ_USN_JOURNAL_DATA_V0(ctypes.Structure):
    _fields_ = [('StartUsn', ctypes.c_longlong), ('ReasonMask', wintypes.DWORD),
                ('ReturnOnlyOnClose', wintypes.DWORD), ('Timeout', ctypes.c_ulonglong),
                ('BytesToWaitFor', ctypes.c_ulonglong), ('UsnJournalID', ctypes.c_ulonglong)]


def _kernel():
    if sys.platform != 'win32':
        return None
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                              wintypes.HANDLE]
    k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                  wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _open(k, drive):
    path = '\\\\.\\' + drive.rstrip('\\/') + ':'
    fh = k.CreateFileW(path, 0, 0x00000003, None, 3, 0, None)
    return None if fh == wintypes.HANDLE(-1).value else fh


def _journal(k, fh):
    out = ctypes.create_string_buffer(128)
    got = wintypes.DWORD()
    if not k.DeviceIoControl(fh, FSCTL_QUERY_USN_JOURNAL, None, 0, out, len(out),
                             ctypes.byref(got), None):
        return None
    if got.value < 24:
        return None
    vals = struct.unpack_from('<QQq', out.raw, 0)
    return {'journal_id': vals[0], 'first_usn': vals[2], 'next_usn': vals[1]}


def probe():
    global LAST_REASON
    k = _kernel()
    if not k:
        LAST_REASON = 'PLATFORM'
        return False
    try:
        admin = ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        admin = 0
    if not admin:
        LAST_REASON = 'PERMISSION_DENIED'
        return False
    ok = False
    for i in range(26):
        drive = chr(ord('A') + i)
        fh = _open(k, drive)
        if not fh:
            continue
        try:
            if _journal(k, fh):
                ok = True
                break
        finally:
            k.CloseHandle(fh)
    if not ok:
        LAST_REASON = 'NO_NTFS_JOURNAL'
    return ok


def _path_for(drive, frn, parent, name):
    _FRN_CACHE[frn] = (parent, name)
    parts, cur, n = [name], parent, 0
    while cur and cur in _FRN_CACHE and n < 32:
        p, nm = _FRN_CACHE[cur]
        if nm in SKIP_DIRS:
            return ''
        parts.append(nm)
        cur, n = p, n + 1
    parts.reverse()
    return os.path.normpath(drive + os.sep + os.path.join(*parts))


def _records(buf, size, drive):
    out, pos = [], 0
    while pos + 8 <= size:
        next_usn = struct.unpack_from('<q', buf, pos)[0]
        pos += 8
        break
    while pos + 60 <= size:
        rec_len, major = struct.unpack_from('<IH', buf, pos)
        if rec_len < 60 or pos + rec_len > size:
            break
        if major == 2:
            f = struct.unpack_from('<IHHQQqQIIIIHH', buf, pos)
            frn, parent, usn = str(f[3]), str(f[4]), f[5]
            ts, reason, attr = f[6], f[7], f[11]
            nl, no = f[12], f[13]
        elif major == 3 and pos + 76 <= size:
            f = struct.unpack_from('<IHH16s16sqQIIIIHH', buf, pos)
            frn, parent, usn = f[3].hex(), f[4].hex(), f[5]
            ts, reason, attr = f[6], f[7], f[11]
            nl, no = f[12], f[13]
        else:
            pos += rec_len
            continue
        name = buf[pos + no:pos + no + nl].decode('utf-16le', 'ignore').rstrip('\x00')
        if name and (reason & REASON_MASK):
            path = _path_for(drive, frn, parent, name)
            if path and not (attr & FILE_ATTRIBUTE_DIRECTORY):
                if (os.path.splitext(name)[1].lower() in AUDIO_EXTS and
                        not name.startswith('._')):
                    out.append({'frn': frn, 'parent': parent, 'path': path,
                                'reason': reason, 'ts': ts})
        pos += rec_len
    return out, next_usn if pos >= 8 else 0


def read_since(drive, state):
    global LAST_REASON
    k = _kernel()
    if not k:
        LAST_REASON = 'PLATFORM'
        return [], {**state, 'ok': False, 'reason': LAST_REASON}
    state = state or {}
    fh = _open(k, drive)
    if not fh:
        LAST_REASON = 'PERMISSION_DENIED'
        return [], {**state, 'ok': False, 'reason': LAST_REASON}
    try:
        journal = _journal(k, fh)
        if not journal:
            LAST_REASON = 'NOT_NTFS'
            return [], {**state, 'ok': False, 'reason': LAST_REASON}
        if state.get('journal_id') and int(state['journal_id']) != journal['journal_id']:
            LAST_REASON = 'JOURNAL_ID_CHANGED'
            return [], {**state, 'ok': False, 'reason': LAST_REASON}
        start = int(state.get('next_usn') or journal['first_usn'])
        if start < journal['first_usn']:
            LAST_REASON = 'JOURNAL_WRAP'
            return [], {**state, 'ok': False, 'reason': LAST_REASON}
        req = READ_USN_JOURNAL_DATA_V0(start, REASON_MASK, 0, 0, 0, journal['journal_id'])
        out = ctypes.create_string_buffer(BUFFER_SIZE)
        got = wintypes.DWORD()
        ok = k.DeviceIoControl(fh, FSCTL_READ_USN_JOURNAL, ctypes.byref(req),
                               ctypes.sizeof(req), out, len(out), ctypes.byref(got), None)
        if not ok:
            err = ctypes.get_last_error()
            LAST_REASON = 'NO_MORE_FILES' if err == ERROR_NO_MORE_FILES else 'READ_%d' % err
            return [], {**state, 'ok': False, 'reason': LAST_REASON, 'code': err}
        records, next_usn = _records(out.raw, got.value, drive)
        new_state = {'journal_id': journal['journal_id'], 'next_usn': next_usn, 'ok': True}
        return records, new_state
    finally:
        k.CloseHandle(fh)
