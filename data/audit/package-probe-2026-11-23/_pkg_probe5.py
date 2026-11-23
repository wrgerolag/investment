# -*- coding: utf-8 -*-
import os, io, glob, zipfile
out = []
def P(s=''): out.append(str(s))

S = r"D:\BaiduNetdiskDownload\股票历史数据"
year_zips = sorted(glob.glob(os.path.join(S, '全A日K', '*.zip')))
per_year = {}
for zp in year_zips:
    y = os.path.basename(zp)[:4]
    z = zipfile.ZipFile(zp)
    per_year[y] = set(n.split('/')[-1][:-4] for n in z.namelist() if n.lower().endswith('.csv') and '__MACOSX' not in n)
all_codes = set().union(*per_year.values())
vanished = sorted(all_codes - per_year['2026'])
last_year = {}
for c in vanished:
    ys = [y for y, cs in per_year.items() if c in cs]
    last_year[c] = max(ys) if ys else '-'
from collections import Counter
P("vanished last-year distribution: " + repr(Counter(last_year.values())))
pref = Counter(c.split('.')[-1] for c in all_codes)
P("exchange suffix: " + repr(pref))
bshare = [c for c in all_codes if c.startswith(('900','200'))]
P(f"B-share-like codes: {len(bshare)} sample={bshare[:5]}")

z = zipfile.ZipFile(os.path.join(S, '全A日K', '2020.zip'))
with z.open('2020/000001.SZ.csv') as fh:
    t = fh.read().decode('utf-8-sig')
rows = [r.split(',') for r in t.strip().splitlines()[1:]]
P(f"000001 2020 rows={len(rows)}")
bad_pct = 0; zero_vol = 0
for r in rows:
    try:
        close = float(r[5]); pre = float(r[6]); pct = float(r[8]); vol = float(r[9]); amt = float(r[10])
    except Exception:
        continue
    if pre and abs((close/pre-1)*100 - pct) > 0.05:
        bad_pct += 1
    if vol == 0:
        zero_vol += 1
P(f"pct_chg inconsistent rows={bad_pct} zero-volume rows={zero_vol}")
if rows:
    r = rows[0]
    P(f"unit check: close={r[5]} pre={r[6]} vol(手)={r[9]} amt(千元)={r[10]} amt/vol={float(r[10])/float(r[9]):.3f} close/10={float(r[5])/10:.3f}")

E = r"D:\BaiduNetdiskDownload\ETF历史数据"
p = os.path.join(E, 'ETF日线', 'ETF_Daily_2005_2025', '159001.SZ.csv')
b = open(p, 'rb').read()
ok_utf8 = True
try:
    txt = b.decode('utf-8-sig')
except Exception as e:
    ok_utf8 = False; txt = b.decode('gbk', 'replace')
P(f"159001 2005_2025 full-decode utf-8-sig ok={ok_utf8} rows={len(txt.strip().splitlines())-1}")

# ETF中文列尾确认 + 停牌/涨跌停
z = zipfile.ZipFile(os.path.join(S, '全A日K', '2026.zip'))
with z.open('2026/000001.SZ.csv') as fh:
    P("2026 header: " + fh.read(400).decode('utf-8-sig').splitlines()[0])

# index presence
idx_dirs = [d for d in os.listdir(r"D:\BaiduNetdiskDownload") if '指数' in d]
P(f"index dirs under download root: {idx_dirs}")

with io.open(r"D:\code\investment\data\_pkg_report5.txt", 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out))
print("OK")
