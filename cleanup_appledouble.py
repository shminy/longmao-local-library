# -*- coding: utf-8 -*-
"""FE-003 存量清理：删除库内 AppleDouble 假音频记录。

用法：
    python cleanup_appledouble.py --dry-run     # 只报告将要删除什么，不改动
    python cleanup_appledouble.py --apply       # 备份后真正删除（要求应用已退出）

安全设计：
- 备份：删除前把 library.db 复制为 library.db.bak_FE003_<时间戳>。
- 精确条件：name LIKE '._%' AND size IN (120,4096) AND duration=0，三重同时满足。
- 保护样本：显式断言 .美国民间舞.mp3（真音频）不在删除名单；若在则整体中止。
- 数量闸门：预览/实际删除数必须 == 196，总数必须从 40224 -> 40028，否则回滚。
- 可回滚：打印备份路径，回滚只需用备份覆盖。
"""
import os, sys, sqlite3, shutil, argparse, datetime

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), '本地曲库_App', 'data', 'library.db')
DB = os.path.normpath(DB)

# 注意：SQL LIKE 中 '_' 是通配符（匹配任一字符），会误命中 '.Xfoo.mp3' 这类单字符前缀。
# 改用 substr 做字面量比较，与 A 层 startswith('._') 语义完全一致，杜绝误删真音频。
COND = "substr(name,1,2)='._' AND size IN (120,4096) AND duration=0"
PROTECT = '.美国民间舞.mp3'
EXPECT_DEL = 196
EXPECT_TOTAL_BEFORE = 40224
EXPECT_TOTAL_AFTER = EXPECT_TOTAL_BEFORE - EXPECT_DEL


def preview(con):
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    rows = con.execute("SELECT id,name,size,duration,manual,starred,note FROM files WHERE " + COND).fetchall()
    return total, rows


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--dry-run', action='store_true')
    g.add_argument('--apply', action='store_true')
    args = ap.parse_args()

    if not os.path.isfile(DB):
        print('FAIL: 数据库不存在', DB); return 2

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        total, rows = preview(con)
        print('DB:', DB)
        print('当前总数:', total)
        print('命中删除条件:', len(rows))
        # 分布核对
        sizes = {}
        macosx = 0
        for r in rows:
            sizes[r['size']] = sizes.get(r['size'], 0) + 1
            try:
                if '__macosx' in (r['name'] or '').lower():
                    macosx += 1
            except Exception:
                pass
        print('大小分布:', sizes)

        # 闸门 1：保护样本不能被命中
        names = [r['name'] for r in rows]
        if PROTECT in names:
            print('FAIL: 保护样本 %s 命中删除条件，中止（会误伤真音频）' % PROTECT)
            return 3
        p = con.execute("SELECT size,duration FROM files WHERE name=?", (PROTECT,)).fetchone()
        print('保护样本 %s: %s' % (PROTECT, dict(p) if p else '不在库中'))

        # 闸门 2：删除数精确
        if len(rows) != EXPECT_DEL:
            print('FAIL: 命中数 %d != 预期 %d，中止（条件可能过宽/过窄）' % (len(rows), EXPECT_DEL))
            return 4
        if total != EXPECT_TOTAL_BEFORE:
            print('WARN: 当前总数 %d != 基线 %d（库可能已有其它变动，需人工确认）' % (total, EXPECT_TOTAL_BEFORE))

        if args.dry_run:
            print('DRY-RUN 完成：以上 %d 条将被删除，未做任何改动。' % len(rows))
            return 0

        # ---- apply ----
        ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        bak = DB + '.bak_FE003_' + ts
        con.close()
        shutil.copy2(DB, bak)
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        print('备份已生成:', bak)

        con.execute('BEGIN')
        cur = con.execute("DELETE FROM files WHERE " + COND)
        deleted = cur.rowcount
        after = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        print('实际删除:', deleted, ' 删除后总数:', after)

        if deleted != EXPECT_DEL or after != EXPECT_TOTAL_AFTER:
            con.execute('ROLLBACK')
            print('FAIL: 删除数或总数不符预期，已回滚。备份:', bak)
            return 5
        # 完整性检查
        ic = con.execute('PRAGMA integrity_check').fetchone()[0]
        if ic != 'ok':
            con.execute('ROLLBACK')
            print('FAIL: integrity_check =', ic, '已回滚。备份:', bak)
            return 6
        con.commit()
        # 提交后再验一次保护样本
        p2 = con.execute("SELECT size,duration FROM files WHERE name=?", (PROTECT,)).fetchone()
        if not p2:
            print('FAIL: 提交后保护样本丢失，请用备份回滚:', bak)
            return 7
        print('COMMIT_OK. 备份:', bak)
        print('回滚命令: cp "%s" "%s"' % (bak, DB))
        return 0
    finally:
        con.close()


if __name__ == '__main__':
    sys.exit(main())
