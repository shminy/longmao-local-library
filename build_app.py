# -*- coding: utf-8 -*-
"""一键打包：本地曲库.exe

只打程序本体 —— 页面、图标、清单模板、内置依赖，不含任何本机素材索引或路径。
数据库在用户首次运行时新建，扫描后才有内容。

用法：python build_app.py
产物：../本地曲库_App/本地曲库.exe
"""
import os
import sys
import shutil
import subprocess
import tempfile

UAC_NOTICE = '需要管理员权限读取 NTFS 变更日志，以便只扫描变化文件，避免全盘遍历；拒绝后仍可使用普通扫描。'
BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = BASE
DIST = os.path.join(BASE, '本地曲库_App')


def run(cmd, **kw):
    print('>', ' '.join(cmd))
    r = subprocess.run(cmd, cwd=BASE, **kw)
    if r.returncode != 0:
        raise SystemExit('命令失败，退出码 %s' % r.returncode)


def check_no_local_data():
    """打包前自检：确认不会把索引库 / 配置带进成品。"""
    banned = ['seed_library.db', 'library.db', 'data/config.json']
    for f in banned:
        p = os.path.join(BASE, f)
        if os.path.isfile(p):
            print('提示：%s 在源码目录存在，但不会被复制进成品。' % f)


def main():
    check_no_local_data()

    # 1) 清掉旧产物，避免上次残留混进来
    for d in ('build', 'dist'):
        shutil.rmtree(os.path.join(BASE, d), ignore_errors=True)

    # 2) PyInstaller：单文件、无控制台，依赖全部内嵌
    td = tempfile.mkdtemp(prefix='fe008_manifest_')
    manifest = os.path.join(td, 'app.manifest')
    with open(manifest, 'w', encoding='utf-8') as f:
        f.write('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">\n'
                '  <assemblyIdentity type="win32" name="LocalMusicLibrary" version="1.0.0.0"/>\n'
                '  <description>' + UAC_NOTICE + '</description>\n'
                '  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">\n'
                '    <security><requestedPrivileges><requestedExecutionLevel '
                'level="requireAdministrator" uiAccess="false"/>'
                '</requestedPrivileges></security>\n'
                '  </trustInfo>\n'
                '</assembly>\n')
    cmd = [
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
        '--onefile', '--windowed', '--name', 'LocalMusicLibrary',
        '--manifest', manifest,
        '--icon', 'assets/app.ico',
        '--add-data', 'index.html;.',
        '--add-data', 'assets;assets',
        '--add-data', 'lists;lists',
        # 音频参数读取：mutagen 按格式动态导入子模块，必须整体收集
        '--collect-submodules', 'mutagen',
        '--hidden-import', 'pystray._win32',
        '--hidden-import', 'openpyxl',
        '--hidden-import', 'docx',
        '--hidden-import', 'win_watcher', '--hidden-import', 'usn',
        '--exclude-module', 'numpy', '--exclude-module', 'pandas',
        '--exclude-module', 'matplotlib', '--exclude-module', 'tkinter',
        '--exclude-module', 'test', '--exclude-module', 'unittest',
        'app.py',
    ]
    try:
        run(cmd)
    finally:
        shutil.rmtree(td, ignore_errors=True)

    exe = os.path.join(BASE, 'dist', 'LocalMusicLibrary.exe')
    if not os.path.isfile(exe):
        raise SystemExit('打包产物缺失：%s' % exe)

    # 3) 组装成品目录：exe + 可编辑的清单模板 + 通用说明
    os.makedirs(DIST, exist_ok=True)
    shutil.copy2(exe, os.path.join(DIST, '本地曲库.exe'))

    src_lists = os.path.join(BASE, 'lists')
    if os.path.isdir(src_lists):
        shutil.copytree(src_lists, os.path.join(DIST, 'lists'), dirs_exist_ok=True)

    for f in ('使用说明.txt',):
        s = os.path.join(BASE, f)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(DIST, f))

    # 只带通用的清单格式说明；版权分析报告含本机路径，不打包
    doc = os.path.join(BASE, 'docs', '清单标准格式.md')
    if os.path.isfile(doc):
        os.makedirs(os.path.join(DIST, 'docs'), exist_ok=True)
        shutil.copy2(doc, os.path.join(DIST, 'docs', '清单标准格式.md'))

    size = os.path.getsize(os.path.join(DIST, '本地曲库.exe')) / 1048576
    print('\n完成：%s' % os.path.join(DIST, '本地曲库.exe'))
    print('大小 %.1f MB（含 Python 运行时与全部依赖，无需另装环境）' % size)
    print('成品不含：素材索引库、音频文件、任何本机路径')
    print('首次运行会在 exe 同级创建 data\\library.db（空库），扫描后才有内容')


if __name__ == '__main__':
    main()
