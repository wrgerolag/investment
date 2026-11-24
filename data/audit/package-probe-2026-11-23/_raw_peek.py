import io
import zipfile

p = "D:/BaiduNetdiskDownload/股票历史数据/复权因子/复权因子_后复权.zip"
with zipfile.ZipFile(p) as z:
    names = z.namelist()
    print("members", len(names), names[:3])
    target = next((n for n in names if n.startswith("600000") or "600000" in n), None)
    print("target", target)
    if target:
        raw = z.read(target).decode("utf-8-sig", errors="replace").splitlines()
        print("lines", len(raw))
        for line in raw[:3]:
            print("  head:", line)
        for line in raw[-4:]:
            print("  tail:", line)

p2 = "D:/BaiduNetdiskDownload/ETF历史数据/基金_复权因子/ETF_复权因子_后复权.zip"
with zipfile.ZipFile(p2) as z:
    names = z.namelist()
    t2 = names[2]
    raw = z.read(t2).decode("utf-8-sig", errors="replace").splitlines()
    print("etf member", t2, len(raw))
    print("  head:", raw[0])
    print("  first:", raw[1])
    print("  tail:", raw[-1])
