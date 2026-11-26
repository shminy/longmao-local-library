# -*- coding: utf-8 -*-
"""FE-010 · 通用中英搜索词表：系统内置层 + 本机补充层。

- 系统层：随程序发布，从主库挖掘 + 常用词种子（assets/search_synonyms.json）
- 本机层：每台机器按自身扫描结果增量补充（data/search_synonyms.local.json）
- expand(q)：本地搜索与在线搜索共用，把中文查询词扩成英文检索词
"""
import os
import re
import json
import time
import sqlite3
import threading
from collections import defaultdict, Counter

ZH_RE = re.compile(r'[\u4e00-\u9fff]+')
EN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'\-]{1,}")
TABLE_VERSION = 1
MAX_TERMS = 6
MAX_NGRAM = 4
STOP_EN = {
    'the', 'and', 'for', 'with', 'from', 'into', 'your', 'this', 'that', 'but', 'not',
    'www', 'http', 'https', 'com', 'org', 'net', 'vol', 'disc', 'cd', 'vbr', 'hq',
    'mp3', 'wav', 'flac', 'ogg', 'm4a', 'aac', 'wma', 'ape', 'opus', 'mp4',
}
STOP_ZH = {'的', '了', '和', '与', '在', '是', '有', '及', '或'}
SEED_PAIRS = {
    '脚步': ['footsteps', 'footstep', 'step'],
    '脚步声': ['footsteps', 'footstep'],
    '雨': ['rain'],
    '市集': ['market', 'bazaar'],
    '众人说话': ['crowd', 'talking', 'chatter', 'voices'],
    '人群': ['crowd', 'people'],
    '说话': ['talking', 'speech', 'voice'],
    '交谈': ['conversation', 'talking'],
    '机械': ['mechanical', 'machine'],
    '金属': ['metal'],
    '雨声': ['rain'],
    '风声': ['wind'],
    '水声': ['water'],
    '海浪': ['ocean', 'wave'],
    '鸟叫': ['bird', 'birds'],
    '爆炸': ['explosion', 'blast'],
    '汽车': ['car', 'vehicle'],
    '枪声': ['gunshot', 'gun'],
}


def _zh_ngrams(text):
    out = set()
    for seg in ZH_RE.findall(text or ''):
        n = len(seg)
        for size in range(2, min(MAX_NGRAM, n) + 1):
            for i in range(n - size + 1):
                tok = seg[i:i + size]
                if tok not in STOP_ZH:
                    out.add(tok)
    return out


def _en_words(text):
    out = []
    for w in EN_RE.findall(text or ''):
        w = w.lower().strip("'-")
        if len(w) >= 2 and w not in STOP_EN and not w.isdigit() and w not in out:
            out.append(w)
    return out


def mine(db_path, limit=0, min_count=3, top_k=2, dominance=0.35):
    """从本地库 cn_name ↔ name 共现挖掘「中文词 → 英文词」映射。

    dominance：某英文词的共现次数须占该中文词总共现的该比例，滤掉"on/esm"类噪音。
    """
    con = sqlite3.connect(db_path, timeout=30)
    pairs = defaultdict(Counter)
    try:
        sql = 'SELECT name, cn_name FROM files WHERE cn_name IS NOT NULL AND cn_name<>?'
        args = ['']
        if limit:
            sql += ' ORDER BY id DESC LIMIT ?'
            args.append(int(limit))
        for name, cn in con.execute(sql, args):
            zhs = _zh_ngrams(cn)
            ens = _en_words(name)
            if not zhs or not ens:
                continue
            for z in zhs:
                for e in ens[:8]:
                    pairs[z][e] += 1
    finally:
        con.close()
    out = {}
    for z, cnt in pairs.items():
        total = sum(cnt.values())
        floor = max(min_count, total * dominance)
        top = [e for e, c in cnt.most_common(top_k) if c >= floor]
        if top:
            out[z] = top
    return out


def write_table(path, pairs, source, note=''):
    d = {
        'version': TABLE_VERSION,
        'source': source,
        'built_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'note': note,
        'pairs': {k: list(v) for k, v in sorted(pairs.items())},
    }
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def build_system(db_path, out_path, limit=60000):
    """系统层：常用词种子优先 + 本地挖掘 + EN→ZH 词典反查兜底。"""
    pairs = {k: list(v) for k, v in SEED_PAIRS.items()}
    for zh, ens in mine(db_path, limit=limit).items():
        arr = pairs.setdefault(zh, [])
        for en in ens:
            if en not in arr:
                arr.append(en)
    try:
        import tagger
        for en, zh in (tagger.EN_ZH or {}).items():
            if zh and len(zh) >= 2 and zh not in STOP_ZH:
                arr = pairs.setdefault(zh, [])
                if en not in arr:
                    arr.append(en)
    except Exception:
        pass
    return write_table(out_path, pairs, 'system', '常用词种子 + 从主库挖掘 + 离线词典反查')


class SynonymMap:
    def __init__(self, system_path, local_path):
        self.system_path = system_path
        self.local_path = local_path
        self._lock = threading.RLock()
        self._pairs = None
        self._sig = None

    @staticmethod
    def _read(path):
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            raw = d.get('pairs', d) if isinstance(d, dict) else {}
            out = {}
            for k, v in raw.items():
                zh = str(k).strip()
                ens = [str(x).strip().lower() for x in (v if isinstance(v, (list, tuple)) else [v])]
                ens = [x for x in ens if x]
                if zh and ens:
                    out[zh] = ens
            return out
        except Exception:
            return {}

    def _signature(self):
        sig = []
        for p in (self.system_path, self.local_path):
            try:
                st = os.stat(p)
                sig.append((p, st.st_mtime, st.st_size))
            except OSError:
                sig.append((p, 0, 0))
        return tuple(sig)

    def pairs(self):
        sig = self._signature()
        with self._lock:
            if self._pairs is not None and self._sig == sig:
                return self._pairs
            merged = {}
            for p in (self.system_path, self.local_path):
                for zh, ens in self._read(p).items():
                    arr = merged.setdefault(zh, [])
                    for en in ens:
                        if en not in arr:
                            arr.append(en)
            self._pairs = merged
            self._sig = sig
            return merged

    def expand(self, q):
        q = (q or '').strip()
        if not q or re.search(r'[a-zA-Z]', q):
            return []
        hits = []
        for zh, ens in self.pairs().items():
            if zh == q:
                rank = (2, len(zh))
            elif zh in q:
                rank = (1, len(zh))
            elif q in zh:
                rank = (0, len(zh))
            else:
                continue
            hits.append((rank, ens))
        hits.sort(key=lambda x: x[0], reverse=True)
        out = []
        for _, ens in hits[:8]:
            for e in ens:
                if e not in out:
                    out.append(e)
        return out[:MAX_TERMS]

    def stats(self):
        sys_pairs = self._read(self.system_path)
        loc_pairs = self._read(self.local_path)
        return {
            'system': len(sys_pairs),
            'local': len(loc_pairs),
            'merged': len(self.pairs()),
            'system_path': self.system_path,
            'local_path': self.local_path,
        }

    def learn(self, db_path, limit=200000, min_count=3, top_k=2):
        """按本机扫描结果增量补充本机层，返回新增词条数。"""
        found = mine(db_path, limit=limit, min_count=min_count, top_k=top_k)
        cur = self._read(self.local_path)
        added = 0
        for zh, ens in found.items():
            arr = cur.setdefault(zh, [])
            for en in ens:
                if en not in arr:
                    arr.append(en)
                    added += 1
        if added:
            write_table(self.local_path, cur, 'local', '本机扫描结果自动补充')
            with self._lock:
                self._pairs = None
        return {'added': added, 'pairs': len(cur), 'scanned_limit': limit}

    def add(self, zh, en):
        zh, en = str(zh or '').strip(), str(en or '').strip().lower()
        if not zh or not en:
            return {'ok': False, 'error': '词不能为空'}
        cur = self._read(self.local_path)
        arr = cur.setdefault(zh, [])
        exists = en in arr
        if not exists:
            arr.append(en)
            write_table(self.local_path, cur, 'local', '本机扫描结果自动补充 + 手工维护')
            with self._lock:
                self._pairs = None
        return {'ok': True, 'added': not exists, 'zh': zh, 'en': en}
