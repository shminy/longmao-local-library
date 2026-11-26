# -*- coding: utf-8 -*-
"""FE-005 存量库 media_type 迁移（备份 → dry-run → DDL/DML → 校验 → 回滚提示）。

用法：
    python migrate_media_type.py --db <library.db>                 # 运行库：严格计数闸门
    python migrate_media_type.py --db <library.db> --no-count-gate # 开发库：只校验内部一致
    python migrate_media_type.py --db <library.db> --dry-run       # 只统计，不改库
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime

VIDEO_EXTS = ('.mp4', '.mov', '.webm', '.m4v')
TRANSCODE_EXTS = ('.wma', '.ape')
EXPECT = {'total': 40011, 'video': 417, 'needs_transcode': 3219, 'audio': 36375}
DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'data', 'library.db')


def _ext_counts(con):
    """按 ext 映射统计三档；total 为全表行数。"""
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    ph_v = ','.join('?' * len(VIDEO_EXTS))
    ph_t = ','.join('?' * len(TRANSCODE_EXTS))
    video = con.execute('SELECT COUNT(*) FROM files WHERE LOWER(ext) IN (' + ph_v + ')',
                        VIDEO_EXTS).fetchone()[0]
    transcode = con.execute('SELECT COUNT(*) FROM files WHERE LOWER(ext) IN (' + ph_t + ')',
                            TRANSCODE_EXTS).fetchone()[0]
    return {'total': total, 'video': video,
            'needs_transcode': transcode, 'audio': total - video - transcode}


def _type_counts(con):
    rows = con.execute('SELECT media_type, COUNT(*) n FROM files GROUP BY media_type').fetchall()
    out = {'video': 0, 'needs_transcode': 0, 'audio': 0, 'other': 0}
    for k, n in rows:
        out[k if k in out else 'other'] += n
    out['total'] = sum(out[k] for k in ('video', 'needs_transcode', 'audio', 'other'))
    return out


def _fmt(c):
    return 'total=%(total)d video=%(video)d needs_transcode=%(needs_transcode)d audio=%(audio)d' % c


def _rollback_hint(db, backup):
    print('\n--- 回滚命令（如需撤销）---')
    print('1) 删列（SQLite 3.35+）：')
    print('   sqlite3 "%s" "ALTER TABLE files DROP COLUMN media_type;"' % db)
    print('2) 或从备份恢复整个库文件：')
    print('   copy /Y "%s" "%s"' % (backup, db))
    print('   cp "%s" "%s"   # Git Bash / Linux' % (backup, db))


def main(argv=None):
    ap = argparse.ArgumentParser(description='FE-005 media_type 存量迁移')
    ap.add_argument('--db', default=DEFAULT_DB, help='要迁移的 library.db 路径')
    ap.add_argument('--dry-run', action='store_true', help='只统计并校验，不修改数据库')
    ap.add_argument('--no-count-gate', action='store_true',
                    help='跳过 40011/417/3219/36375 固定闸门（源码开发库用），仅校验内部一致')
    args = ap.parse_args(argv)

    db = os.path.abspath(args.db)
    if not os.path.isfile(db):
        print('错误：数据库不存在：%s' % db)
        return 2

    # 1) 备份（dry-run 也备份，保证可回滚）
    backup = db + '.bak_MEDIA_' + datetime.now().strftime('%Y%m%d-%H%M%S')
    try:
        shutil.copy2(db, backup)
        print('备份完成：%s' % backup)
    except Exception as e:
        print('错误：备份失败，中止：%s' % e)
        return 2

    con = sqlite3.connect(db)
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
        has_col = 'media_type' in cols

        # 2) dry-run：按 ext 统计三档并比对期望
        plan = _ext_counts(con)
        print('dry-run（按 ext）：%s' % _fmt(plan))
        ok = (plan['total'] == plan['video'] + plan['needs_transcode'] + plan['audio'])
        if not args.no_count_gate:
            ok = ok and all(plan[k] == v for k, v in EXPECT.items())
            print('固定闸门期望：%s' % _fmt(EXPECT))
        if not ok:
            print('错误：dry-run 计数不符，已中止，数据库未修改。')
            _rollback_hint(db, backup)
            return 3
        if plan['total'] == 0:
            print('错误：files 表为空，已中止。')
            return 3

        if args.dry_run:
            print('dry-run 模式：校验通过，未修改数据库。')
            _rollback_hint(db, backup)
            return 0

        # 3) DDL + 三条 UPDATE
        if not has_col:
            con.execute("ALTER TABLE files ADD COLUMN media_type TEXT NOT NULL DEFAULT 'audio'")
            con.commit()
            print('已添加列 media_type TEXT NOT NULL DEFAULT audio')
        else:
            print('media_type 列已存在，跳过 ADD COLUMN')

        con.execute('UPDATE files SET media_type=? WHERE LOWER(ext) IN (%s)' %
                    ','.join('?' * len(VIDEO_EXTS)), ('video',) + VIDEO_EXTS)
        con.execute('UPDATE files SET media_type=? WHERE LOWER(ext) IN (%s)' %
                    ','.join('?' * len(TRANSCODE_EXTS)), ('needs_transcode',) + TRANSCODE_EXTS)
        con.execute('UPDATE files SET media_type=? WHERE COALESCE(LOWER(ext),\'\') NOT IN (%s) '
                    'AND COALESCE(LOWER(ext),\'\') NOT IN (%s)' %
                    (','.join('?' * len(VIDEO_EXTS)), ','.join('?' * len(TRANSCODE_EXTS))),
                    ('audio',) + VIDEO_EXTS + TRANSCODE_EXTS)
        con.commit()
        print('三条 UPDATE 完成')

        # 4) 校验
        actual = _type_counts(con)
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        print('校验（按 media_type）：%s integrity_check=%s' % (_fmt(actual), integrity))
        ok = (integrity == 'ok' and actual['other'] == 0
              and actual['total'] == plan['total'])
        if not args.no_count_gate:
            ok = ok and all(actual[k] == v for k, v in EXPECT.items())
        else:
            ok = ok and all(actual[k] == plan[k]
                            for k in ('video', 'needs_transcode', 'audio'))
        if not ok:
            print('错误：迁移后校验失败，请从备份恢复。')
            con.close()
            _rollback_hint(db, backup)
            return 4

        print('迁移成功：%s' % db)
        _rollback_hint(db, backup)
        return 0
    except Exception as e:
        print('错误：迁移异常：%s' % e)
        _rollback_hint(db, backup)
        return 4
    finally:
        try:
            con.close()
        except Exception:
            pass


if __name__ == '__main__':
    sys.exit(main())
