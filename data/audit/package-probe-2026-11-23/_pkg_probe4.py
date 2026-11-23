# -*- coding: utf-8 -*-
import os, io, glob, zipfile

out = []
def P(s=''):
    out.append(str(s))

S = r"D:\BaiduNetdiskDownload\股票历史数据"
year_zips = sorted(glob.glob(os.path.join(S, '全A日K', '*.zip')))
per_year = {}
for zp in year_zips:
    y = os.path.basename(zp)[:4]
    z = zipfile.ZipFile(zp)
    per_year[y] = set(n.split('/')[-1][:-4] for n in z.namelist() if n.lower().endswith('.csv') and '__MACOSX' not in n)
all_codes = set().union(*per_year.values())
vanished = sorted(all_codes - per_year['2026'])
P(f"vanished_after_2025 n={len(vanished)} sample={vanished[:20]}")

def member_lines(zp, member):
    z = zipfile.ZipFile(zp)
    with z.open(member) as fh:
        return fh.read().decode('utf-8-sig').splitlines()

def factor_map(zp, code):
    ls = member_lines(zp, f'{code}.csv')
    d = {}
    for ln in ls[1:]:
        parts = ln.split(',')
        if len(parts) >= 3:
            d[parts[1]] = float(parts[2])
    return d

for code in ('000001.SZ', '600519.SH'):
    hf = factor_map(os.path.join(S, '复权因子', '复权因子_后复权.zip'), code)
    qf = factor_map(os.path.join(S, '复权因子', '复权因子_前复权.zip'), code)
    dates = sorted(hf)
    last = dates[-1]
    t = '2020-01-02'
    P(f"{code} hfq(t)={hf.get(t)} hfq(last={last})={hf.get(last)} qfq(t)={qf.get(t)}")
    if t in hf and t in qf:
        P(f"   hfq_ratio={hf[t]/hf[last]:.12f}  qfq={qf[t]:.12f}  equal={abs(hf[t]/hf[last]-qf[t])<1e-9}")
    P(f"   hfq first={dates[0]}:{hf[dates[0]]}  qfq first={qf.get(dates[0])}  qfq last={qf.get(last)}")

# 2026 stock max date
z = zipfile.ZipFile(os.path.join(S, '全A日K', '2026.zip'))
with z.open('2026/000001.SZ.csv') as fh:
    t = fh.read().decode('utf-8-sig')
ls = t.strip().splitlines()
P(f"000001 2026 rows={len(ls)-1} first={ls[1].split(',')[1]} last={ls[-1].split(',')[1]}")

# ETF sample 510300
E = r"D:\BaiduNetdiskDownload\ETF历史数据"
for sub in (r"ETF日线\ETF_Daily_2005_2025", r"ETF日线\ETF_Daily_2026"):
    p = os.path.join(E, sub, '510300.SH.csv')
    P(f"exists {sub}/510300.SH.csv = {os.path.exists(p)}")
    if os.path.exists(p):
        b = open(p, 'rb').read()
        try:
            txt = b.decode('utf-8-sig'); enc = 'utf-8-sig'
        except Exception:
            txt = b.decode('gbk', 'replace'); enc = 'gbk'
        lines = txt.strip().splitlines()
        P(f"  enc={enc} rows={len(lines)-1} first={lines[1][:120]}")
        P(f"  last={lines[-1][:120]}")

z = zipfile.ZipFile(os.path.join(E, r"基金_复权因子\ETF_复权因子_后复权.zip"))
names = [n for n in z.namelist() if n.lower().endswith('.csv') and '__MACOSX' not in n]
P(f"[ETF-HFQ] entries={len(names)} has510300={'510300.SH.csv' in names}")
if '510300.SH.csv' in names:
    with z.open('510300.SH.csv') as fh:
        ls = fh.read().decode('utf-8-sig').splitlines()
    P(f"  head={ls[:2]}")
    P(f"  tail={ls[-1:]}")

# BEIJING/ Shanghai minute naming
P("[MIN] sample naming: sh600099 (minute) vs 600099.SH (daily) -> normalize by prefix")

with io.open(r"D:\code\investment\data\_pkg_report4.txt", 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out))
print("OK", len(out))
