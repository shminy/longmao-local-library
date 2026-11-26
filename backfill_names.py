# -*- coding: utf-8 -*-
"""FE-006 存量回填：编码型文件名取目录中文名。

流程：备份 → dry-run 统计/闸门 → 回填（manual=0 且 custom_name 为空）→ 校验 → 回滚命令。

用法：
    python backfill_names.py                            # 默认运行库，按期望计数放行
    python backfill_names.py --dry-run                  # 只统计，不改库
    python backfill_names.py --db <library.db> --force  # 源码开发库（计数不符时强制继续）

不覆盖 custom_name（用户手改，优先级最高），不覆盖 manual=1 记录，不碰磁盘文件。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import server  # 复用修好的 clean_name / is_code_name / dir_cn_name / classify_file

DEFAULT_DB = r'C:\Users\Administrator\WorkBuddy\2026-11-16-20-20-19\本地曲库_App\data\library.db'
# Spec §一 / FR-05 的期望值；实际偏差在容差内只告警，明显不符需 --force
EXPECT = {'total': 40011, 'coded': 11018, 'dir_cjk': 10934, 'dir_nocjk': 84}
TOLERANCE = 100  # 编码型条数容差（判定算法宽严差异，例如 11038 vs 11018）


def _fingerprint(con, where):
    """对指定行集合的 description/cn_name/custom_name 做摘要，用于证明手改/人工记录未被触碰。"""
    h = hashlib.sha1()
    for r in con.execute('SELECT id,description,cn_name,custom_name FROM files '
                         + where + ' ORDER BY id'):
        h.update(('|'.join('' if v is None else str(v) for v in r) + '\n').encode('utf-8'))
    return h.hexdigest()


def _rollback_hint(db, backup):
    print('\n--- 回滚命令（如需撤销）---')
    print('1) 从备份恢复整个库文件（最稳妥）：')
    print('   copy /Y "%s" "%s"' % (backup, db))
    print('   cp "%s" "%s"   # Git Bash / Linux' % (backup, db))
    print('2) 仅清空手改名与回填的中文名（保留其它标注）：')
    print('   sqlite3 "%s" "UPDATE files SET custom_name=\'\', cn_name=\'\' "' % db)
    print('   注意：第 2 条会同时清掉原本已有的 cn_name，请优先用第 1 条。')


def main(argv=None):
    ap = argparse.ArgumentParser(description='FE-006 编码型文件名目录中文回填')
    ap.add_argument('--db', default=DEFAULT_DB, help='要回填的 library.db 路径（默认运行库）')
    ap.add_argument('--dry-run', action='store_true', help='只统计并校验闸门，不修改数据库')
    ap.add_argument('--force', action='store_true', help='计数明显不符时仍继续（源码开发库用）')
    args = ap.parse_args(argv)

    db = os.path.abspath(args.db)
    if not os.path.isfile(db):
        print('错误：数据库不存在：%s' % db)
        return 2

    # 1) 备份（dry-run 也备份，保证任意时刻都有回滚点）
    backup = db + '.bak_CUSTOMNAME_' + datetime.now().strftime('%Y%m%d-%H%M%S')
    try:
        shutil.copy2(db, backup)
        print('备份完成：%s' % backup)
    except Exception as e:
        print('错误：备份失败，中止：%s' % e)
        return 2

    con = sqlite3.connect(db, timeout=30)
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
        has_custom = 'custom_name' in cols
        total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            print('错误：integrity_check=%s，中止，数据库未修改。' % integrity)
            _rollback_hint(db, backup)
            return 3
        if total == 0:
            print('错误：files 表为空，中止。')
            return 3

        # 2) dry-run：统计编码型条数、目录中文兜底覆盖、无中文待手改清单
        rows = con.execute('SELECT id,name,dir,cn_name,description,manual FROM files').fetchall()
        targets = []
        for r in rows:
            if r[5]:  # manual=1 人工标注过，绝不碰
                continue
            name = r[1] or ''
            if server.is_code_name(name):
                targets.append((r[0], name, r[2] or '', server.dir_cn_name(name, r[2] or '')))
        coded = len(targets)
        cjk = [t for t in targets if t[3]]
        nocjk = [t for t in targets if not t[3]]
        print('dry-run：total=%d coded=%d dir_cjk=%d dir_nocjk=%d custom_name列=%s'
              % (total, coded, len(cjk), len(nocjk), '有' if has_custom else '无（回填时补）'))
        print('期望（Spec）：total=%d coded≈%d dir_cjk≈%d dir_nocjk=%d'
              % (EXPECT['total'], EXPECT['coded'], EXPECT['dir_cjk'], EXPECT['dir_nocjk']))

        warn = []
        if total != EXPECT['total']:
            warn.append('总数 %d ≠ %d' % (total, EXPECT['total']))
        if coded != EXPECT['coded']:
            warn.append('编码型 %d ≠ %d' % (coded, EXPECT['coded']))
        if len(cjk) != EXPECT['dir_cjk']:
            warn.append('目录含中文 %d ≠ %d' % (len(cjk), EXPECT['dir_cjk']))
        if len(nocjk) != EXPECT['dir_nocjk']:
            warn.append('无中文待手改 %d ≠ %d' % (len(nocjk), EXPECT['dir_nocjk']))
        if warn:
            print('警告：%s' % '；'.join(warn))

        print('\n待手改清单（目录无中文，前 20 条 / 共 %d）：' % len(nocjk))
        for t in nocjk[:20]:
            print('  id=%s name=%s dir=%s' % (t[0], t[1], t[2]))
        print('目录兜底样例（前 10 条）：')
        for t in cjk[:10]:
            print('  id=%s  %s  ->  %s' % (t[0], t[1], t[3]))

        hard_fail = (len(nocjk) != EXPECT['dir_nocjk']
                     or abs(coded - EXPECT['coded']) > TOLERANCE)
        if hard_fail and not args.force:
            print('错误：计数明显不符，已中止，数据库未修改。如确认继续请加 --force。')
            _rollback_hint(db, backup)
            return 3

        if args.dry_run:
            print('dry-run 模式：闸门通过，未修改数据库。')
            _rollback_hint(db, backup)
            return 0

        # 3) 补列（备份之后），再回填；显式 WHERE 双重保护 manual / custom_name
        if not has_custom:
            con.execute("ALTER TABLE files ADD COLUMN custom_name TEXT DEFAULT ''")
            con.commit()
            print('已添加列 custom_name TEXT DEFAULT ""')

        before_manual = _fingerprint(con, 'WHERE COALESCE(manual,0)=1')
        before_custom = _fingerprint(con, 'WHERE COALESCE(custom_name,\'\')<>\'\'')

        sql = ("UPDATE files SET description=?, cn_name=? WHERE id=? "
               "AND COALESCE(manual,0)=0 AND COALESCE(custom_name,'')=''")
        batch, updated = [], 0
        for t in targets:
            fid, name, dirpath, fallback = t
            d = server.classify_file(name, name, dirpath)
            batch.append((d.get('description', ''), d.get('cn_name', ''), fid))
            if len(batch) >= 300:
                cur = con.executemany(sql, batch)
                updated += cur.rowcount
                con.commit()
                batch = []
        if batch:
            cur = con.executemany(sql, batch)
            updated += cur.rowcount
            con.commit()
        print('回填完成：尝试 %d 条，实际 UPDATE %d 条' % (coded, updated))

        # 4) 校验：总数不变、完整性 ok、人工记录与手改名未被触碰
        total_after = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        integrity_after = con.execute('PRAGMA integrity_check').fetchone()[0]
        after_manual = _fingerprint(con, 'WHERE COALESCE(manual,0)=1')
        after_custom = _fingerprint(con, 'WHERE COALESCE(custom_name,\'\')<>\'\'')
        problems = []
        if total_after != total:
            problems.append('总数 %d → %d' % (total, total_after))
        if integrity_after != 'ok':
            problems.append('integrity_check=%s' % integrity_after)
        if before_manual != after_manual:
            problems.append('manual=1 记录的 description/cn_name/custom_name 被改动')
        if before_custom != after_custom:
            problems.append('已有 custom_name 被改动')
        if problems:
            print('错误：回填后校验失败：%s，请从备份恢复。' % '；'.join(problems))
            _rollback_hint(db, backup)
            return 4
        print('校验通过：total=%d（不变）integrity_check=ok，manual=1 与 custom_name 均未改动' % total_after)
        print('回填成功：%s' % db)
        _rollback_hint(db, backup)
        return 0
    except Exception as e:
        print('错误：回填异常：%s' % e)
        traceback = __import__('traceback')
        print(traceback.format_exc(limit=4))
        _rollback_hint(db, backup)
        return 4
    finally:
        try:
            con.close()
        except Exception:
            pass


if __name__ == '__main__':
    sys.exit(main())
