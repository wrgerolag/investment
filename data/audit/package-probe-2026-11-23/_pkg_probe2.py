# -*- coding: utf-8 -*-
import os, io, zipfile, zipfile as zf

out = []
def P(s=''):
    out.append(str(s))

def read_member(z, name):
    with z.open(name) as fh:
        b = fh.read(20000)
    for enc in ('utf-8-sig', 'gbk'):
        try:
            return enc, b.decode(enc)
        except Exception:
            pass
    return 'latin-1', b.decode('latin-1', 'replace')

def peek_csv(path, k=3, width=300):
    b = open(path, 'rb').read(20000)
    enc = 'utf-8-sig'
    try:
        t = b.decode(enc)
    except Exception:
        enc = 'gbk'; t = b.decode(enc, 'replace')
    t = t.lstrip('\ufeff')
    lines = t.splitlines()
    P(f"[CSV] {os.path.basename(path)} enc={enc} size={os.path.getsize(path)//1024}KB")
    for ln in lines[:k]:
        P("  | " + ln[:width])
    return lines

S = r"D:\BaiduNetdiskDownload\股票历史数据"
for zp, member in ((r"全A日K\2000.zip", None), (r"全A日K\2026.zip", None), (r"复权因子\复权因子_前复权.zip", None)):
    path = os.path.join(S, zp)
    z = zf.ZipFile(path)
    names = [n for n in z.namelist() if n.lower().endswith('.csv') and '__MACOSX' not in n]
    P(f"[ZIP] {zp} csv_entries={len(names)}")
    if names:
        enc, t = read_member(z, names[0])
        t = t.lstrip('\ufeff'); lines = t.splitlines()
        P(f"  member={names[0]} enc={enc}")
        for ln in lines[:3]:
            P("  | " + ln[:300])
    P()
    if '2000' in zp:
        delist = [n for n in names if '000003' in n or '600001' in n]
        P(f"  delisted-probe(000003/600001 in 2000.zip)={delist[:4]}")
    if '2026' in zp:
        codes = set(n.split('/')[-1].replace('.csv','') for n in names)
        P(f"  distinct codes={len(codes)} sample={sorted(codes)[:5]}")
    P()

for zp in (r"全A日K\2002.zip", r"全A日K\2009.zip"):
    z = zf.ZipFile(os.path.join(S, zp))
    names = [n for n in z.namelist() if n.endswith('.csv') and '__MACOSX' not in n]
    hit = [n for n in names if '000003' in n or '600001' in n]
    P(f"[DELIST] {zp} codes={len(names)} hit={hit[:4]}")
P()

E = r"D:\BaiduNetdiskDownload\ETF历史数据"
for sub, fname in ((r"ETF日线\ETF_Daily_2026", '159001.SZ.csv'), (r"ETF日线\ETF_Daily_2005_2025", '159001.SZ.csv')):
    p = os.path.join(E, sub, fname)
    if os.path.exists(p):
        lines = peek_csv(p, k=2)
        P(f"  first={lines[1][:60] if len(lines)>1 else ''}")
        allb = open(p, 'rb').read()
        t = allb.decode('utf-8-sig', 'replace') if allb[:3] == b'\xef\xbb\xbf' else allb.decode('utf-8', 'replace')
        tail = [x for x in t.strip().splitlines()[-1:]]
        P(f"  last={tail[0][:60]}")
        P(f"  total_lines≈{len(t.splitlines())}")
        P()

z = zf.ZipFile(os.path.join(E, r"基金_复权因子\ETF_复权因子_前复权.zip"))
names = [n for n in z.namelist() if n.lower().endswith('.csv') and '__MACOSX' not in n]
P(f"[ETF-FAC] entries={len(names)} sample={names[:3]}")
if names:
    enc, t = read_member(z, names[0]); t = t.lstrip('\ufeff'); ls = t.splitlines()
    for ln in ls[:3]:
        P("  | " + ln[:200])
P()

M = os.path.join(S, r"沪深分钟数据\Stock_15min_2000-now\2000_15min.zip")
z = zf.ZipFile(M)
names = [n for n in z.namelist() if n.endswith('.csv') and '__MACOSX' not in n]
P(f"[MIN] 2000_15min entries={len(names)} sample={names[:3]}")
if names:
    enc, t = read_member(z, names[0]); t = t.lstrip('\ufeff'); ls = t.splitlines()
    P(f"  enc={enc}")
    for ln in ls[:3]:
        P("  | " + ln[:200])
P()

with io.open(r"D:\code\investment\data\_pkg_report2.txt", 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out))
print("OK", len(out))
