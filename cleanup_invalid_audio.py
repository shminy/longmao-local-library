# -*- coding: utf-8 -*-
"""优化三 B' 存量清理：删除库内 17 条"三项元数据全空 + 魔数判假"的假音频。

用法：
    python cleanup_invalid_audio.py --dry-run     # 只报告，不改动
    python cleanup_invalid_audio.py --apply       # 备份后真正删除（要求应用已退出）

两级筛选（避免全盘读头）：
  第1级 SQL：duration=0 AND bitrate=0 AND samplerate=0 AND missing=0 → 57 条候选
  第2级 魔数：对这 57 条调 audio_sniff.is_fake() 读头16字节 → 17 假 / 40 真

安全设计：
- 备份：删除前 copy2 为 library.db.bak_INVALID_<时间戳>。
- 单一判据：调用共享的 audio_sniff.py，与 A' 源头守门同一判据，绝不复制实现。
- 三重闸门：①判假名单必须与预先核实的 17 个 id 逐个一致；②判真恰好 40 条；
            ③删除后总数 40028 -> 40011；任一不符即回滚。
- 完整性：事务内 PRAGMA integrity_check='ok' 才提交。
- 可回滚：打印备份路径与回滚命令。
"""
import os, sys, sqlite3, shutil, argparse, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.normpath(os.path.join(HERE, '..', '本地曲库_App', 'data', 'library.db'))
sys.path.insert(0, HERE)
import audio_sniff

CAND = "coalesce(duration,0)=0 AND coalesce(bitrate_kbps,0)=0 AND coalesce(samplerate,0)=0 AND coalesce(missing,0)=0"

# 预先逐一读头核实的 17 条假音频 id（10 全零 + 4 HTML + 3 乱码）
EXPECT_FAKE_IDS = sorted([
    20829, 20830,             # HTML 错误页 (FS_swing_001/002 音乐-乐器目录)
    22983,                    # 全零 -n-a.wav
    29412, 29413, 29414, 29415, 29416, 29417, 29418, 29419,  # 全零 Track10~17
    32335, 32336,             # HTML 错误页 (FS_swing_001/002 脚步目录)
    34156, 34157, 34158,      # 乱码 22/23/24.wav
    36201,                    # 全零 ____1~1.WAV
])
EXPECT_FAKE = len(EXPECT_FAKE_IDS)   # 17
EXPECT_REAL = 40
EXPECT_TOTAL_BEFORE = 40028
EXPECT_TOTAL_AFTER = EXPECT_TOTAL_BEFORE - EXPECT_FAKE   # 40011


def classify(con):
    """返回 (total, fake_rows, real_rows)。"""
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    rows = con.execute(
        "SELECT id,name,path,size,duration,bitrate_kbps,samplerate,fmt,manual,starred,note FROM files WHERE " + CAND
    ).fetchall()
    fake, real = [], []
    for r in rows:
        isfake, reason, fmt = audio_sniff.is_fake(r['path'])
        (fake if isfake else real).append((r, reason, fmt))
    return total, fake, real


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
        total, fake, real = classify(con)
        fake_ids = sorted(r[0]['id'] for r in fake)
        print('DB:', DB)
        print('当前总数:', total)
        print('第1级候选(三项元数据全空):', len(fake) + len(real))
        print('第2级判定: 假=%d 真=%d（预期 假%d 真%d）' % (len(fake), len(real), EXPECT_FAKE, EXPECT_REAL))

        # 分类明细
        print('\n--- 判定为假（待清理）---')
        for r, reason, fmt in fake:
            print('  id=%-6s [%s] %-28s size=%s' % (r['id'], reason, r['name'][:28], r['size']))
        from collections import Counter
        print('\n--- 判定为真（保留）格式分布 ---', dict(Counter(fmt for _, _, fmt in real)))

        # 闸门 1：判假 id 名单必须与预核实清单逐个一致（最强校验，防判据漂移）
        if fake_ids != EXPECT_FAKE_IDS:
            print('\nFAIL: 判假 id 名单与预核实清单不一致，中止。')
            print('  实际:', fake_ids)
            print('  预期:', EXPECT_FAKE_IDS)
            return 3
        # 闸门 2：真音频数量
        if len(real) != EXPECT_REAL:
            print('\nFAIL: 判真数量 %d != 预期 %d，中止（可能误伤真音频）' % (len(real), EXPECT_REAL))
            return 4
        # 闸门 3：假音频不得带人工标注
        risky = [r['id'] for r, _, _ in fake if r['manual'] or r['starred'] or (r['note'] or '').strip()]
        if risky:
            print('\nFAIL: 拟删除记录含人工标注 %s，中止' % risky)
            return 5
        print('\n闸门1(id名单一致)/闸门2(真音频40)/闸门3(无人工标注) 全部通过')

        if total != EXPECT_TOTAL_BEFORE:
            print('WARN: 当前总数 %d != 基线 %d（库可能有其它变动，需人工确认）' % (total, EXPECT_TOTAL_BEFORE))

        if args.dry_run:
            print('\nDRY-RUN 完成：以上 %d 条将被删除，未做任何改动。' % len(fake))
            return 0

        # ---- apply ----
        ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        bak = DB + '.bak_INVALID_' + ts
        con.close()
        shutil.copy2(DB, bak)
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        print('\n备份已生成:', bak)

        con.execute('BEGIN')
        ph = ','.join('?' * len(fake_ids))
        cur = con.execute("DELETE FROM files WHERE id IN (%s)" % ph, fake_ids)
        deleted = cur.rowcount
        after = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
        print('实际删除:', deleted, ' 删除后总数:', after)

        if deleted != EXPECT_FAKE or after != EXPECT_TOTAL_AFTER:
            con.execute('ROLLBACK')
            print('FAIL: 删除数/总数不符预期，已回滚。备份:', bak)
            return 6
        ic = con.execute('PRAGMA integrity_check').fetchone()[0]
        if ic != 'ok':
            con.execute('ROLLBACK')
            print('FAIL: integrity_check =', ic, '已回滚。备份:', bak)
            return 7
        con.commit()
        print('\nCOMMIT_OK. 备份:', bak)
        print('回滚命令: cp "%s" "%s"' % (bak, DB))
        return 0
    finally:
        con.close()


if __name__ == '__main__':
    sys.exit(main())
