# Shows only the SHAPE of the ERP Users API (column names, row count). Values are masked.
import json, requests, config
name = getattr(config, "ERP_USERS_REPORT", "")
if not name:
    raise SystemExit("Set ERP_USERS_REPORT in config.py first.")
r = requests.get(config.ERP_API_URL, params={"ReportName": name, "Apikey": config.ERP_API_KEY}, timeout=120)
print("HTTP", r.status_code, "bytes", len(r.text))
t = r.text.split("</style>", 1)[-1].strip()
try:
    d = json.loads(t)
    if isinstance(d, str): d = json.loads(d)
except Exception as e:
    raise SystemExit("Not JSON: " + t[:80].replace("\n", " ") + " ...")
if isinstance(d, dict):
    print("dict keys:", list(d.keys())[:10])
    d = next((v for v in d.values() if isinstance(v, list)), [])
print("rows:", len(d))
if d:
    f = d[0]
    if isinstance(f, dict):
        print("columns:", list(f.keys()))
    else:
        print("positional row, columns:", len(f))
        print("masked:", ["x" * min(len(str(v)), 6) for v in f])
