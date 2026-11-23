# -*- coding: utf-8 -*-
import os, io, re, zipfile, glob

out = []
def P(s=''):
    out.append(str(s))

S = r"D:\BaiduNetdiskDownload\股票历史数据"
year_zips = sorted(glob.glob(os.path.join(S, '全A日K', '*.zip')))
all_codes = set()
per_year = {}
for zp in year_zips:
    y = os.path.basename(zp)[:4]
    z = zipfile.ZipFile(zp)
    codes = set(n.split('/')[-1].replace('.csv','') for n in z.namelist()
                if n.lower().endswith('.csv') and '__MACOSX' not in n)
    per_year[y] = codes
    all_codes |= codes
P(f"years={len(per_year)} union_codes={len(all_codes)}")
P("per-year counts: " + ", ".join(f"{y}:{len(c)}" for y, c in sorted(per_year.items())))

probe = ['600001.SH','000003.SZ','600005.SH','000418.SZ','600087.SH','600002.SH','000508.SZ','600849.SH']
for code in probe:
    yrs = [y for y, cs in sorted(per_year.items()) if code in cs]
    P(f"  delisted-probe {code}: years={yrs[:4]}{'...' if len(yrs)>4 else ''} n={len(yrs)}")

# factor formula probe for 000001.SZ
def zip_member_csv(zp, member):
    z = zipfile.ZipFile(zp)
    with z.open(member) as fh:
        t = fh.read().decode('utf-8-sig')
    return t.splitlines()

raw_lines = zip_member_csv(os.path.join(S, '全A日K', '2020.zip'), '2020/000001.SZ.csv')
raw = [l for l in raw_lines if l.startswith('000001.SZ,2020-01-02')]
P(f"raw 000001 2020-01-02: {raw[:1]}")
fq = zip_member_csv(os.path.join(S, '复权因子', '复权因子_前复权.zip'), '000001.SZ.csv')
hq = zip_member_csv(os.path.join(S, '复权因子', '复权因子_后复权.zip'), '000001.SZ.csv')
P(f"qfq-factor head: {fq[:2]}")
P(f"hfq-factor head: {hq[:2]}")
hit_q = [l for l in fq if '2020-01-02' in l]
hit_h = [l for l in hq if '2020-01-02' in l]
P(f"qfq 2020-01-02: {hit_q[:1]}")
P(f"hfq 2020-01-02: {hit_h[:1]}")

# DB compare
pwd = None
try:
    for line in io.open(r"D:\code\investment\.env", encoding='utf-8', errors='ignore'):
        if 'PASSWORD' in line and '=' in line:
            pwd = line.split('=', 1)[1].strip().strip('"').strip("'")
except Exception as e:
    P(f"env-read-err {e}")
drv = None
try:
    import psycopg
    drv = 'psycopg'
except Exception:
    try:
        import psycopg2
        drv = 'psycopg2'
    except Exception as e:
        P(f"no-driver {e}")
P(f"driver={drv} pwd_present={bool(pwd)}")
if drv and pwd:
    dsn = dict(host='127.0.0.1', port=5432, user='postgres', password=pwd, dbname='ashare_fund')
    try:
        if drv == 'psycopg':
            import psycopg
            conn = psycopg.connect(**dsn)
        else:
            import psycopg2 as psycopg2
            conn = psycopg2.connect(**dsn)
        cur = conn.cursor()
        cur.execute("select trade_date, adjust, close from daily_bars where code=%s and trade_date=%s order by adjust", ('000001','2020-01-02'))
        P("db rows 000001 2020-01-02: " + repr(cur.fetchall()[:6]))
        cur.execute("select min(trade_date), max(trade_date), count(*) from daily_bars where code=%s and adjust='qfq'", ('000001',))
        P("db qfq range 000001: " + repr(cur.fetchall()))
        conn.close()
    except Exception as e:
        P(f"db-err {type(e).__name__}: {e}")

with io.open(r"D:\code\investment\data\_pkg_report3.txt", 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(out))
print("OK", len(out))
