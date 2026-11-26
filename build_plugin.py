# -*- coding: utf-8 -*-
"""把 plugins/kb.cart 打成 kb.cart.kbplugin（本质是 zip），供手动安装/分发。

用法：python build_plugin.py
产物：kb.cart.kbplugin（放在源码根目录）
"""
import os, zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, 'plugins', 'kb.cart')
OUT = os.path.join(BASE, 'kb.cart.kbplugin')
SKIP = {'__pycache__', '.pyc', 'cart.db'}


def main():
    if not os.path.isdir(SRC):
        raise SystemExit('插件目录不存在: ' + SRC)
    with zipfile.ZipFile(OUT, 'w', zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(SRC):
            dirs[:] = [d for d in dirs if d not in SKIP]
            for fn in files:
                if fn.endswith('.pyc') or fn == 'cart.db':
                    continue
                full = os.path.join(root, fn)
                z.write(full, os.path.relpath(full, SRC).replace('\\', '/'))
    print('完成：%s（%.1f KB）' % (OUT, os.path.getsize(OUT) / 1024))


if __name__ == '__main__':
    main()
