import zipfile
from pathlib import Path

p = Path(r"D:/BaiduNetdiskDownload/股票历史数据/复权因子/复权因子_后复权.zip")
with zipfile.ZipFile(p) as z:
    names = z.namelist()
    print("members", len(names), names[:5])
    target = [n for n in names if "000004" in n]
    print("target", target)
    for name in target[:1]:
        with z.open(name) as fh:
            lines = fh.read().decode("utf-8", "replace").splitlines()
        print("header", lines[0])
        print("first", lines[1] if len(lines) > 1 else None)
        print("last3", lines[-3:])
        bad = [ln for ln in lines[1:] if float(ln.split(",")[-1]) <= 0]
        print("non_positive", len(bad), bad[:5])
