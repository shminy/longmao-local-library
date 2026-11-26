# -*- coding: utf-8 -*-
"""从策划Excel提取57条声音需求，生成标准化购物清单JSON模板。"""
import os, re, json, openpyxl

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
SRC = os.path.join(ROOT, '资料', '源表')
XLSX_V2 = os.path.join(SRC, '寒冬终会开花_声音素材CC0匹配清单_免注册版.xlsx')
XLSX_SCH = os.path.join(SRC, '寒冬终会开花_声音统筹跟踪表.xlsx')
OUT = os.path.join(BASE, 'lists')
os.makedirs(OUT, exist_ok=True)

def cellstr(v):
    if v is None: return ''
    return str(v).strip()

def parse_tc(s):
    """'0:00–0:20' -> (0,20); '0:12' -> (12,12)"""
    s = cellstr(s).replace('—','–').replace('-','–')
    parts = re.split(r'–|~|至', s)
    def sec(x):
        x = x.strip()
        m = re.match(r'(?:(\d+):)?(\d+(?:\.\d+)?)', x)
        if not m: return None
        return int(m.group(1) or 0)*60 + float(m.group(2))
    if len(parts)>=2:
        return sec(parts[0]), sec(parts[1])
    v = sec(parts[0])
    return (v, v) if v is not None else (None, None)

# --- 读免注册版：需求/搜索词/Au操作 ---
info = {}
wb = openpyxl.load_workbook(XLSX_V2, read_only=True, data_only=True)
cat_map = {'①背景音乐BGM':'BGM', '②环境背景音':'AMB', '③音效SFX':'SFX'}
for sn, ctype in cat_map.items():
    ws = wb[sn]
    for r in ws.iter_rows(min_row=3, values_only=True):
        code = cellstr(r[0])
        if not code: continue
        start, end = parse_tc(r[1])
        info[code] = {
            'timecode': cellstr(r[1]),
            'start': start, 'end': end,
            'scene': cellstr(r[2]),
            'desc': cellstr(r[3]),
            'keywords': cellstr(r[4]),
            'note': cellstr(r[11]),
            'au_track': cellstr(r[12]),
            'au_actions': cellstr(r[13]),
            'key_params': cellstr(r[14]),
        }
wb.close()

# --- 读统筹跟踪表：台词时间轴（用于让每条待购项带上台词原文）---
dialogues = []
wb = openpyxl.load_workbook(XLSX_SCH, read_only=True, data_only=True)
ws_d = wb['②台词时间规划']
for r in ws_d.iter_rows(min_row=2, values_only=True):
    no = cellstr(r[0])
    if not re.match(r'^\d+$', no):
        continue
    st, en = parse_tc(cellstr(r[1]) + '–' + cellstr(r[2]))
    dialogues.append({
        'no': int(no),
        'timecode': cellstr(r[1]) + '–' + cellstr(r[2]),
        'start': st, 'end': en,
        'dur': cellstr(r[3]),
        'scene': cellstr(r[4]),
        'kind': cellstr(r[5]),
        'role': cellstr(r[6]),
        'hint': cellstr(r[7]),
        'text': cellstr(r[8]),
        'covers': cellstr(r[9]),
    })
wb.close()

def cover_range(s):
    """'1-11' -> (1,11); '12' -> (12,12)"""
    nums = [int(x) for x in re.findall(r'\d+', cellstr(s))]
    if not nums: return None
    return (nums[0], nums[-1]) if len(nums) >= 2 else (nums[0], nums[0])

def lines_for(cover):
    rg = cover_range(cover)
    if not rg: return []
    a, b = rg
    return [d for d in dialogues if a <= d['no'] <= b]

# --- 读统筹跟踪表：类别/时长/覆盖台词/候选路径 ---
wb = openpyxl.load_workbook(XLSX_SCH)
ws = wb['③声音元素清单']
rows = []
for r in range(2, ws.max_row+1):
    code = cellstr(ws.cell(row=r, column=1).value)
    if not code: continue
    ctype = cellstr(ws.cell(row=r, column=2).value)
    t0 = cellstr(ws.cell(row=r, column=3).value)
    t1 = cellstr(ws.cell(row=r, column=4).value)
    dur = ws.cell(row=r, column=5).value
    cover = cellstr(ws.cell(row=r, column=6).value)
    nlines = ws.cell(row=r, column=7).value
    cover_text = cellstr(ws.cell(row=r, column=8).value)
    sdesc = cellstr(ws.cell(row=r, column=9).value)
    refs = []
    for c in (10,11,12):
        cell = ws.cell(row=r, column=c)
        path = cell.hyperlink.target if cell.hyperlink else ''
        if path and os.path.isfile(path):
            refs.append(path)
    base = info.get(code, {})
    st, en = parse_tc(t0+'–'+t1)
    cl = lines_for(cover)
    if cl:
        cover_text = ' ／ '.join(d['text'] for d in cl[:3])[:90] + ('…' if len(cl) > 3 else '')
        nlines = len(cl)
    item = {
        'code': code,
        'category': 'BGM' if 'BGM' in ctype.upper() else ('AMB' if ctype in ('AMB','环境') else ('SFX' if ctype in ('SFX','音效') else ctype)),
        'timecode': base.get('timecode') or (t0+'–'+t1),
        'start': st if st is not None else base.get('start'),
        'end': en if en is not None else base.get('end'),
        'duration': dur,
        'scene': base.get('scene','') or (cl[0]['scene'] if cl else ''),
        'description': sdesc or base.get('desc',''),
        'keywords': base.get('keywords',''),
        'cover_lines': cover,
        'cover_count': nlines,
        'cover_text': cover_text,
        'au_track': base.get('au_track',''),
        'au_actions': base.get('au_actions',''),
        'key_params': base.get('key_params',''),
        'note': base.get('note',''),
        'ref_candidates': refs,
    }
    rows.append(item)
wb.close()

# 排序 B/A/S，编号数字
def sk(it):
    p = {'BGM':0,'B':0,'AMB':1,'A':1,'SFX':2,'S':2}.get(it['category'],3)
    m = re.search(r'(\d+)', it['code'])
    return (p, int(m.group(1)) if m else 0)
rows.sort(key=sk)

# 每条待购项附上覆盖的台词（供清单页直接显示）
for it in rows:
    it['lines'] = [{'no': d['no'], 'timecode': d['timecode'], 'scene': d['scene'],
                    'kind': d['kind'], 'role': d['role'], 'text': d['text']}
                   for d in lines_for(it['cover_lines'])]

tpl = {
    'id': 'handong_2026',
    'name': '寒冬终会开花 · 声音采购清单',
    'source': '寒冬终会开花_声音素材CC0匹配清单_免注册版.xlsx + 声音统筹跟踪表.xlsx',
    'version': '1.1',
    'total_duration': '7:45',
    'note': '按剧情时间轴规划的背景音乐/环境音/音效需求清单。每条 items[].lines 为其覆盖的台词；dialogues 为全片台词表。',
    'dialogues': dialogues,
    'items': rows,
}
path = os.path.join(OUT, 'handong_2026.json')
json.dump(tpl, open(path,'w',encoding='utf-8'), ensure_ascii=False, indent=2)
print('written', path, 'items=', len(rows), 'dialogues=', len(dialogues))
from collections import Counter
print(Counter(r['category'] for r in rows))
print('with ref candidates:', sum(1 for r in rows if r['ref_candidates']))
print('items with lines:', sum(1 for r in rows if r['lines']))
print('sample:', rows[1]['code'], rows[1]['cover_lines'], '->', [d['text'][:18] for d in rows[1]['lines']][:3])
