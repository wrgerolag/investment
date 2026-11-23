
import io, sys, zipfile
from pathlib import Path

def show_zip(p, n=6):
    print("==", p)
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        print("members:", len(names), "sample:", names[:n])
        mac = [x for x in names if "__MACOSX" in x]
        print("macosx members:", len(mac))
        # pick a real csv
        cand = [x for x in names if x.endswith(".csv") and "__MACOSX" not in x and not Path(x).name.startswith("._")]
        if cand:
            raw = z.read(cand[0])
            print("first member:", cand[0], "bytes:", len(raw))
            text = raw.decode("utf-8-sig")
            lines = text.splitlines()
            print("lines:", len(lines))
            for ln in lines[:3]:
                print(repr(ln[:300]))
            print("header cols:", len(lines[0].split(",")))

def show_csv(p, n=3):
    print("==", p, p.stat().st_size)
    raw = p.read_bytes()[:4000]
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    print("head lines:", len(lines))
    for ln in lines[:n]:
        print(repr(ln[:300]))
    print("header cols:", len(lines[0].split(",")))

show_zip(Path("D:/BaiduNetdiskDownload/股票历史数据/全A日K/2020.zip"))
import os
fa = Path("D:/BaiduNetdiskDownload/股票历史数据/复权因子")
print("factor dir listing:", [x.name for x in fa.iterdir()])
for z in sorted(fa.glob("*.zip")):
    show_zip(z, 4)

etf = Path("D:/BaiduNetdiskDownload/ETF历史数据")
for sub in ("ETF_Daily_2005_2025", "ETF_Daily_2026"):
    d = etf / "ETF日线" / sub
    files = sorted(d.glob("*.csv"))
    print("==", sub, "count:", len(files), "sample:", [f.name for f in files[:5]])
    if files:
        show_csv(files[0], 3)
        t = [f for f in files if f.name.startswith("510300")]
        print("510300 matches:", [f.name for f in t])
        if t:
            show_csv(t[0], 3)
for z in sorted((etf / "基金_复权因子").glob("*.zip")):
    show_zip(z, 4)
