# -*- coding: utf-8 -*-
"""
音频技术元数据 + 版权分类 引擎
- 用 mutagen 提取：格式 / 比特率 / 采样率(Hz) / 声道 / 时长
- 按素材库目录规则判定版权：公共领域(PD) / 免版税可商用(RF) / CC署名(BY) / 待核实
- 解析库内自带的 许可信息 txt/xlsx/docx，提取署名出处 URL
"""
import os, re, json, sqlite3, time

BASE = os.path.dirname(os.path.abspath(__file__))
# 库路径由调用方注入（打包后 _MEIPASS 是只读的，不能把库写在那里）
DB_PATH = os.path.join(BASE, 'library.db')


def set_db(path):
    """指定本次运行使用的索引库。"""
    global DB_PATH
    DB_PATH = path
    return DB_PATH

# ---------------- 元数据 ----------------
def extract_meta(path, ext=None, size=None):
    """返回 dict: fmt, bitrate_kbps, samplerate, channels, duration"""
    out = {'fmt': '', 'bitrate_kbps': 0, 'samplerate': 0, 'channels': 0, 'duration': 0.0}
    ext = (ext or os.path.splitext(path)[1]).lower().lstrip('.')
    out['fmt'] = ext.upper()
    try:
        import mutagen
        m = mutagen.File(path)
        if m is not None:
            i = m.info
            out['duration'] = round(float(getattr(i, 'length', 0) or 0), 3)
            out['samplerate'] = int(getattr(i, 'sample_rate', 0) or 0)
            out['channels'] = int(getattr(i, 'channels', 0) or 0)
            br = int(getattr(i, 'bitrate', 0) or 0)
            if br > 0:
                out['bitrate_kbps'] = round(br / 1000.0)
    except Exception:
        pass
    # 位率兜底：用文件大小 / 时长推算（WAV/AIFF/部分 OGG/M4A 的 mutagen bitrate 为 0）
    if out['bitrate_kbps'] == 0 and out['duration'] > 0:
        try:
            sz = size if size is not None else os.path.getsize(path)
            out['bitrate_kbps'] = round(sz * 8 / out['duration'] / 1000.0)
        except Exception:
            pass
    return out

# ---------------- 版权分类 ----------------
# H 盘库三大版权根 + J 盘项目素材
LIC_PD       = '公共领域'
LIC_RF       = '免版税可商用'
LIC_CC       = 'CC署名'
LIC_MIX      = '公共领域(含CC署名)'
LIC_UNKNOWN  = '来源待核实'

LIC_INFO = {
    LIC_PD:  {'short':'PD',       'color':'#2e7d5b', 'need':'无需署名',
              'desc':'公共领域（Public Domain），可商用、可改编，无需署名。'},
    LIC_RF:  {'short':'RF',       'color':'#2f6fb5', 'need':'无需署名',
              'desc':'免版税可商用（Royalty Free），按库方授权可商用，无需逐条署名。'},
    LIC_CC:  {'short':'CC BY',    'color':'#b8860b', 'need':'需署名',
              'desc':'知识共享署名 4.0 国际（CC BY 4.0），可商用可改编，但必须署名出处。'},
    LIC_MIX: {'short':'PD+CC',    'color':'#a0662a', 'need':'需逐条核对',
              'desc':'该素材包以公共领域为主，但混有少量 CC 署名曲目，需按文件名逐条核对。'},
    LIC_UNKNOWN:{'short':'?',     'color':'#8a5a9e', 'need':'需核实',
              'desc':'来源不明或来自第三方站点（耳聆网/爱给网等），需按原站授权自行核实。'},
}

def classify_license(path):
    """按路径/目录名中的授权标记判定版权类别，返回 (license, 说明/注意事项)。

    不依赖任何特定盘符或本机目录名——只要素材目录按常见命名放好就能识别；
    识别不到的统一归为「来源待核实」，由使用者按原站授权确认。
    """
    p = (path or '').replace('/', '\\')
    low = p.lower()

    # 1) 明确的公共领域标记
    if ('公共领域' in p or 'public domain' in low or '公有领域' in p
            or re.search(r'(^|[\\_\-\s])pd([\\_\-\s.]|$)', low)):
        # 混合包：目录名写明 "X首公共领域 + Y首CC署名"
        if re.search(r'\d+\s*(?:首|个)?\s*CC署名|CC署名\s*\d+|[+＋]\s*\d+\s*首?\s*CC署名', p):
            return LIC_MIX, '该包目录名标注含 CC 署名曲目，请对照包内授权文件逐条确认。'
        return LIC_PD, LIC_INFO[LIC_PD]['desc']

    # 2) 免版税 / 可直接商用
    if ('免版税' in p or 'royalty free' in low or 'royalty-free' in low
            or re.search(r'(^|[\\_\-\s])rf([\\_\-\s.]|$)', low)):
        return LIC_RF, LIC_INFO[LIC_RF]['desc']

    # 3) CC 授权
    if 'CC授权' in p or 'CC署名' in p or 'creativecommons' in low or 'cc by' in low:
        return LIC_CC, LIC_INFO[LIC_CC]['desc'] + ' 署名信息见同目录的授权/许可说明文件。'

    # 4) 未识别：给出可执行的核对提示
    note = LIC_INFO[LIC_UNKNOWN]['desc']
    if '耳聆网' in p:
        note += ' 文件名含「耳聆网」标识，授权以原站为准。'
    if '爱给网' in p or 'aigei' in low:
        note += ' 文件名含「爱给网」标识，授权以原站为准。'
    return LIC_UNKNOWN, note

# ---------------- 署名来源解析 ----------------
URL_RE = re.compile(r'https?://[^\s，,；;）)\]"\'<>]+')

def _read_text(fp):
    for enc in ('utf-8', 'gbk', 'utf-16', 'latin-1'):
        try:
            with open(fp, 'r', encoding=enc) as f:
                return f.read()
        except Exception:
            continue
    return ''

def parse_license_files(root=None):
    """扫描素材目录里的许可/声明文件，建立 文件名 → {urls, file, lic} 映射。

    root 可为单个目录或目录列表；不传则跳过（不再依赖任何本机固定路径）。
    """
    if not root:
        return {}
    roots = root if isinstance(root, (list, tuple)) else [root]
    result = {}
    for one in roots:
        if not os.path.isdir(one):
            continue
        _scan_license_dir(one, result)
    return result


def _scan_license_dir(root, result):
    key_names = ('许可', '授权', '声明', '许可信息', '自述', 'license', 'readme', '版权', '说明')
    exts = ('.txt', '.xlsx', '.docx', '.md')
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for fn in filenames:
            if not fn.lower().endswith(exts):
                continue
            if not any(k.lower() in fn.lower() for k in key_names):
                continue
            fp = os.path.join(dirpath, fn)
            text = ''
            try:
                if fn.lower().endswith('.xlsx'):
                    import openpyxl
                    wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
                    lines = []
                    for ws in wb.worksheets:
                        for row in ws.iter_rows(values_only=True):
                            cells = [str(x) for x in row if x not in (None, '')]
                            if cells: lines.append(' | '.join(cells))
                    wb.close()
                    text = '\n'.join(lines)
                elif fn.lower().endswith('.docx'):
                    import docx
                    d = docx.Document(fp)
                    lines = [p.text for p in d.paragraphs]
                    for t in d.tables:
                        for row in t.rows:
                            lines.append(' | '.join(c.text for c in row.cells))
                    text = '\n'.join(lines)
                else:
                    text = _read_text(fp)
            except Exception:
                continue
            urls = URL_RE.findall(text)
            urls = [u.rstrip('.,;。') for u in urls]
            # 逐行：若行内含 .mp3/.wav/... 文件名，把该行的 URL 关联到这些文件名
            for line in text.splitlines():
                line_urls = URL_RE.findall(line)
                if not line_urls:
                    continue
                names = re.findall(r'[\u4e00-\u9fff\w\-（）()&·\.]+\.(?:mp3|wav|flac|m4a|ogg|aiff?|aac)', line, re.I)
                for nm in names:
                    result.setdefault(nm.strip(), {'urls': [], 'file': fp, 'lic': ''})
                    for u in line_urls:
                        if u not in result[nm.strip()]['urls']:
                            result[nm.strip()]['urls'].append(u.rstrip('.,;。'))
            # 整篇若含 CC BY 链接，标记许可类型
            blob = ' '.join(urls)
            share_lic = ''
            if 'creativecommons.org/licenses/by/' in blob or 'CC BY' in text:
                share_lic = 'CC BY 4.0'
            elif 'creativecommons.org/publicdomain' in blob or '公共领域' in text:
                share_lic = '公共领域'
            if share_lic:
                for nm in list(result.keys()):
                    if os.path.normpath(result[nm]['file']) == os.path.normpath(fp) and not result[nm]['lic']:
                        result[nm]['lic'] = share_lic
    return result

# ---------------- 入库 ----------------
def ensure_cols(con):
    cols = {r[1] for r in con.execute('PRAGMA table_info(files)').fetchall()}
    ddl = {
        'fmt': "TEXT DEFAULT ''", 'bitrate_kbps': 'INTEGER DEFAULT 0',
        'samplerate': 'INTEGER DEFAULT 0', 'channels': 'INTEGER DEFAULT 0',
        'duration': 'REAL DEFAULT 0', 'license': "TEXT DEFAULT ''",
        'license_note': "TEXT DEFAULT ''", 'license_src': "TEXT DEFAULT ''",
    }
    for c, t in ddl.items():
        if c not in cols:
            con.execute('ALTER TABLE files ADD COLUMN %s %s' % (c, t))
    con.commit()

def batch_update(update_license=True, parse_attribution=True, only_missing=True, roots=None):
    """批量补全元数据 + 版权。返回统计 dict"""
    con = sqlite3.connect(DB_PATH, timeout=60)
    con.row_factory = sqlite3.Row
    ensure_cols(con)
    where = "WHERE fmt='' OR fmt IS NULL" if only_missing else ''
    rows = con.execute('SELECT id,path,name,ext,size,dir FROM files ' + where).fetchall()
    attr = parse_license_files(roots) if (update_license and parse_attribution) else {}
    t0 = time.time()
    batch, lic_n = [], 0
    for r in rows:
        meta = extract_meta(r['path'], r['ext'], r['size'])
        lic, note, src = '', '', ''
        if update_license:
            lic, note = classify_license(r['path'])
            hit = attr.get(r['name']) or attr.get(os.path.splitext(r['name'])[0])
            if hit:
                src = json.dumps(hit, ensure_ascii=False)
            lic_n += 1
        batch.append((meta['fmt'], meta['bitrate_kbps'], meta['samplerate'], meta['channels'],
                      meta['duration'], lic, note, src, r['id']))
        if len(batch) >= 400:
            con.executemany('''UPDATE files SET fmt=?,bitrate_kbps=?,samplerate=?,channels=?,
                duration=?,license=?,license_note=?,license_src=? WHERE id=?''', batch)
            con.commit(); batch = []
    if batch:
        con.executemany('''UPDATE files SET fmt=?,bitrate_kbps=?,samplerate=?,channels=?,
            duration=?,license=?,license_note=?,license_src=? WHERE id=?''', batch)
        con.commit()
    # 补版权（元数据已有但版权为空的）
    if update_license:
        more = con.execute("SELECT id,path,name FROM files WHERE license='' OR license IS NULL").fetchall()
        mb = []
        for r in more:
            lic, note = classify_license(r['path'])
            hit = attr.get(r['name']) or attr.get(os.path.splitext(r['name'])[0])
            src = json.dumps(hit, ensure_ascii=False) if hit else ''
            mb.append((lic, note, src, r['id']))
        if mb:
            con.executemany('UPDATE files SET license=?,license_note=?,license_src=? WHERE id=?', mb)
            con.commit()
    con.close()
    return {'meta_rows': len(rows), 'license_rows': lic_n, 'attribution_entries': len(attr),
            'seconds': round(time.time() - t0, 2)}

# ---------------- 报告 ----------------
def write_report(out_path=None):
    out_path = out_path or os.path.join(BASE, '版权分析报告.md')
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    rows = con.execute('SELECT license, COUNT(*) n, SUM(size) sz FROM files GROUP BY license ORDER BY n DESC').fetchall()
    fmt = con.execute('SELECT fmt, COUNT(*) n FROM files GROUP BY fmt ORDER BY n DESC').fetchall()
    # 当前项目购物车版权：购物车已插件化，数据只读插件库（主库不再有 cart 表）
    cart = []
    plugin_db = os.path.join(os.environ.get('KB_PLUGINS_DIR') or
                             os.path.join(os.environ.get('APPDATA') or
                                          os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming'),
                                          '本地曲库', 'plugins'), 'kb.cart', 'cart.db')
    if os.path.isfile(plugin_db):
        pc = sqlite3.connect('file:' + plugin_db + '?mode=ro', uri=True)
        pc.row_factory = sqlite3.Row
        raw = pc.execute("SELECT slot_code,category,selected_path,selected_file_id FROM cart "
                         "WHERE selected_path!='' ORDER BY order_idx,id").fetchall()
        pc.close()
        lic_map = {}
        fids = [r['selected_file_id'] for r in raw if r['selected_file_id']]
        if fids:
            qs = ','.join('?' * len(fids))
            for fr in con.execute('SELECT id,license,name FROM files WHERE id IN (%s)' % qs, fids):
                lic_map[fr['id']] = (fr['license'], fr['name'])
        for r in raw:
            lic, name = lic_map.get(r['selected_file_id'], (LIC_UNKNOWN, ''))
            cart.append({'slot_code': r['slot_code'], 'category': r['category'],
                         'selected_path': r['selected_path'], 'license': lic,
                         'name': name or os.path.basename(r['selected_path'])})
    con.close()

    L = []
    L.append('# 本地曲库 · 版权情况整理与分析\n')
    L.append('> 基于素材实际存放路径与库内自带授权说明文件自动归类，生成时间：%s\n' % time.strftime('%Y-%m-%d %H:%M'))
    L.append('## 一、总体结论\n')
    L.append('- 索引音频共 **%d** 条；版权归属由目录结构自动判定，逐条保留来源出处。\n' % total)
    safe = sum(r['n'] for r in rows if r['license'] in (LIC_PD, LIC_RF))
    cc = sum(r['n'] for r in rows if r['license'] == LIC_CC)
    mix = sum(r['n'] for r in rows if r['license'] == LIC_MIX)
    unk = sum(r['n'] for r in rows if r['license'] == LIC_UNKNOWN)
    L.append('- **无需署名可直接商用**：%d 条（公共领域 + 免版税可商用）。\n' % safe)
    L.append('- **必须署名（CC BY 4.0）**：%d 条。\n' % cc)
    L.append('- **混合包需逐条核对**：%d 条。\n' % mix)
    L.append('- **来源待核实**：%d 条（主要是 J 盘项目素材）。\n' % unk)
    L.append('\n## 二、按版权类别统计\n')
    L.append('| 版权类别 | 数量 | 是否需署名 | 说明 |\n|---|---:|---|---|')
    for r in rows:
        lic = r['license'] or LIC_UNKNOWN
        inf = LIC_INFO.get(lic, LIC_INFO[LIC_UNKNOWN])
        L.append('| %s | %d | %s | %s |' % (lic, r['n'], inf['need'], inf['desc']))
    L.append('\n## 三、三类素材库的原始授权规则\n')
    L.append('1. **公共领域音乐与音效「无需任何声明」**：`H:\\可商用音频库\\公共领域音乐与音效「无需任何声明」`。')
    L.append('   公共领域作品可自由商用、改编，无需署名。注：其中若干子包名为「N首公共领域 + M首CC署名」，')
    L.append('   这些包内混有 CC 署名曲目，已单独标为「公共领域(含CC署名)」，需按包内 `readme_and_license.txt` 逐条核对。\n')
    L.append('2. **免版税音乐与音效「无需任何声明」**：可商用、无需逐条署名；仍建议保留来源截图以备查。\n')
    L.append('3. **CC授权署名音乐作品库「需声明音乐信息」**：按 `CC BY 4.0` 授权，')
    L.append('   可商用可改编，**必须注明作者/曲名/出处链接**。每个子目录都带有 `许可信息.txt`、`授权声明信息.xlsx` 或 `自述文件和许可证.txt`，')
    L.append('   其中列出了逐条曲目的出处 URL——本工具已尝试解析并在列表「版权来源」中展示。\n')
    L.append('4. **J 盘项目素材**：文件名含「耳聆网 / 爱给网」等第三方站点标识，授权条款以原站为准，**需单独核实**后再商用作品发布。\n')
    L.append('\n## 四、格式分布\n')
    L.append('| 格式 | 数量 |\n|---|---:|')
    for r in fmt:
        L.append('| %s | %d |' % (r['fmt'] or '?', r['n']))
    L.append('\n## 五、当前项目购物车所用素材的版权清单\n')
    if not cart:
        L.append('_（购物车为空）_\n')
    else:
        L.append('| 槽位 | 类别 | 文件名 | 版权 | 备注 |\n|---|---|---|---|---|')
        for c in cart:
            L.append('| %s | %s | %s | %s | %s |' % (
                c['slot_code'], c['category'] or '', (c['name'] or os.path.basename(c['selected_path']))[:48],
                c['license'] or LIC_UNKNOWN, LIC_INFO.get(c['license'] or LIC_UNKNOWN, {}).get('need','')))
        need = [c for c in cart if c['license'] in (LIC_CC, LIC_MIX, LIC_UNKNOWN)]
        L.append('\n> 其中 **%d** 条需要署名或核实。若这条片子要对外发布，请优先替换或按第六节准备署名文件。\n' % len(need))
    L.append('\n## 六、对外发布前的署名模板（CC BY 4.0）\n')
    L.append('```\n曲目名 — 作者/出处（CC BY 4.0）\n来源：<URL>\n本作品基于该素材进行了剪辑/混音处理。\n```\n')
    L.append('建议在片尾字幕或视频简介放一份完整 sonic credit list；')
    L.append('导出购物车 JSON 时已保存每条素材的绝对路径与来源，可直接据此生成署名表。\n')
    open(out_path, 'w', encoding='utf-8').write('\n'.join(L))
    return out_path

if __name__ == '__main__':
    import sys
    if '--all' in sys.argv:
        st = batch_update(only_missing=False)
    else:
        st = batch_update(only_missing=True)
    print('batch:', st)
    print('report:', write_report())
