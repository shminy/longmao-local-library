# -*- coding: utf-8 -*-
"""独立错误日志工具。

server.py 与 scan_engine.py 共用同一个模块，避免二者互相 import 造成循环依赖。
未调用 set_path 时 log() 静默返回；任何写入失败都被吞掉，绝不影响业务调用方。
"""
import os
import threading
import time
import traceback

_lock = threading.Lock()
_path = None


def set_path(path):
    """设置日志文件路径（由 server 在 DATA_DIR 确定后调用，或由 scan 入口兜底调用）。"""
    global _path
    with _lock:
        _path = path
    if path:
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def get_path():
    """返回当前日志路径，未设置则为 None。"""
    with _lock:
        return _path


def log(where, exc=None, extra=''):
    """追加一条 ERROR 记录。

    where : 模块/位置标识，例如 'do_GET /api/files'
    exc   : 异常对象（可为空）
    extra : 额外上下文字符串
    """
    try:
        with _lock:
            path = _path
            if not path:
                return
            text = '%s ERROR [%s]' % (time.strftime('%Y-%m-%d %H:%M:%S'), where)
            if extra:
                text += ' | extra=%s' % extra
            text += '\n'
            if exc is not None:
                if isinstance(exc, BaseException):
                    tb = exc.__traceback__
                    if tb is not None:
                        try:
                            # 输出中含完整 traceback 及末尾的异常类型与消息
                            text += ''.join(traceback.format_exception(type(exc), exc, tb))
                        except Exception:
                            text += '%s: %s\n' % (type(exc).__name__, exc)
                    else:
                        text += '%s: %s\n' % (type(exc).__name__, exc)
                else:
                    text += '%s: %s\n' % (type(exc).__name__, exc)
            text += '\n'
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, 'a', encoding='utf-8') as f:
                f.write(text)
    except Exception:
        pass
