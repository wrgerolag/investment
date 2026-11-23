
import zipfile, io, pathlib
root = pathlib.Path("D:/BaiduNetdiskDownload/股票历史数据/全A日K")
for y in (2000, 2005, 2010, 2020, 2026):
    zp = root / f"{y}.zip"
    with zipfile.ZipFile(zp) as z:
        names = [n for n in z.namelist() if not n.endswith("/") and "__MACOSX" not in n]
        sample = sorted(names)[0]
        head = z.read(sample).split(b"\n")[0].decode("utf-8-sig")
        print(y, "members_csv:", len(names), "sample:", sample, "cols:", len(head.split(",")))
        print("   ", head[:400])
        # prefixes
        prefixes = {n.split("/")[0] for n in names if "/" in n}
        print("   prefixes:", list(prefixes)[:3], "no-slash:", sum(1 for n in names if "/" not in n))
