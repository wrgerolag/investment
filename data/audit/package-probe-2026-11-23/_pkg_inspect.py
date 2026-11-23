# -*- coding: utf-8 -*-
import os, glob, zipfile, io

out = []
def P(s=''):
    out.append(str(s))

def sniff(path, nbytes=16384):
    b = open(path, 'rb').read(nbytes)
    if b[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return 'utf-16', b.decode('utf-16')
    for enc in ('utf-8-sig', 'gbk'):
        try:
            return enc, b.decode(enc)
        except Exception:
            pass
    return 'latin-1', b.decode('latin-1', 'replace')

def show_csv(path, rows=3, width=260):
    try:
        enc, text = sniff(path)
    except Exception as e:
        P(f"[CSV-ERR] {path}: {e}"); return
    text = text.lstrip('\ufeff')
    lines = text.splitlines()
    P(f"[CSV] {os.path.basename(path)}  enc={enc} bytes={os.path.getsize(path)} lines={len(lines)}")
    for ln in lines[:rows]:
        P("  | " + ln[:width])
    P()

base = r"D:\BaiduNetdiskDownload\样本数据+"
for f in sorted(glob.glob(os.path.join(base, '*.csv'))):
    show_csv(f, rows=3)
    P()

etf = r"D:\BaiduNetdiskDownload\ETF历史数据"
for sub in ('ETF日线', 'ETF日线/ETF_Daily_2005_2025', 'ETF日线/ETF_Daily_2026', '基金_复权因子', 'ETF分钟线'):
    d = os.path.join(etf, sub)
    if os.path.isdir(d):
        files = sorted(os.listdir(d))
        P(f"[DIR] {sub}  n={len(files)}  sample={files[:5]}")

kd = os.path.join(etf, 'ETF日线', 'ETF_Daily_2005_2025')
fs = sorted(glob.glob(os.path.join(kd, '*.csv'))) if os.path.isdir(kd) else []
if fs:
    show_csv(fs[0], rows=2)
fac = os.path.join(etf, '基金_复权因子')
fs2 = sorted(glob.glob(os.path.join(fac, '*.*'))) if os.path.isdir(fac) else []
P(f"[FAC] n={len(fs2)} sample={[os.path.basename(x) for x in fs2[:4]]}")
if fs2 and fs2[0].lower().endswith('.csv'):
    show_csv(fs2[0], rows=3)
P()

def zip_peek(path, k=8):
    try:
        z = zipfile.ZipFile(path)
        names = z.namelist()
        P(f"[ZIP] {os.path.basename(path)} entries={len(names)} size={os.path.getsize(path)//1048576}MB")
        for n in names[:k]:
            P("   - " + n)
        return z, names
    except Exception as e:
        P(f"[ZIP-ERR] {os.path.basename(path)}: {e}")
        return None, []

stock = r"D:\BaiduNetdiskDownload\股票历史数据"
for sub in sorted(os.listdir(stock)):
    d = os.path.join(stock, sub)
    if not os.path.isdir(d):
        continue
    zs = sorted(glob.glob(os.path.join(d, '*.zip')))
    P(f"[STOCKDIR] {sub} zips={len(zs)} sample={[os.path.basename(x) for x in zs[:3]]}")
    for z in zs[:1] + zs[-1:]:
        zip_peek(z, 6)
    for root, dirs, files in os.walk(d):
        if root == d:
            continue
        zz = sorted(f for f in files if f.lower().endswith('.zip'))
        if zz:
            P(f"  [NESTED] {os.path.relpath(root, d)} n_zip={len(zz)} first={zz[0]}")
            zip_peek(os.path.join(root, zz[0]), 4)
        break
    P()

with io.open(r"D:\code\investment\data\_pkg_report.txt", 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out))
print("OK lines=", len(out))
