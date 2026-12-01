# sync.py - pulls GC Pending data from ERP into gc_app.db
import sqlite3, json, re
from datetime import datetime, timedelta, timezone
import requests
import config
from logmask import scrub

DB_PATH = "gc_app.db"

IDX_WO_NO          = 1
IDX_WO_DT          = 2
IDX_CUSTOMER       = 3
IDX_GC_NO          = 4
IDX_GC_DT          = 5
IDX_OPER_INCHARGE  = 6
IDX_UNLOAD_INCHARGE = 7
IDX_BACKEND_EXEC   = 89   # verified with GC 1941938 = Venkatasai
IDX_POSTED_BY      = 65
IDX_UNLOADED_ON    = 55   # Unloaded On [ERP]
IDX_ACK_RECEIVED   = 31   # Ack Received On
IDX_START_DT       = 24   # trip start date (used with Transit Days for Delay Days)
IDX_TRANSIT_DAYS   = 26   # Transit Days [Work Order]
IDX_BILL_VALUE     = 61   # Bill Value [ERP]
IDX_REACHED_GATE   = 80   # Vehicle Reached At Gate (date)
IDX_REACHED_TIME   = 81
IDX_UNLD_PLCMNT    = 53   # Unloading Placement Date [ERP]
IDX_UNLD_PLC_TIME  = 54
IDX_SALES_PERSON   = 57
IDX_LOAD_STATUS    = 87
IDX_EWB_NO          = 41   # EWaybill No
IDX_EWB_DT          = 24   # Ewaybill Dt
IDX_EWB_UPTO        = 25   # Ewaybill Upto (expiry)
IDX_OWNER_MOBILE   = 92   # Vehicle Owner Mobile No
IDX_CUS_LOAD_NAME  = 44   # CUS Loading Contact Person
IDX_CUS_LOAD_MOB   = 45
IDX_CUS_UNL_NAME   = 47   # UnLoading Contact Person (Consignee)
IDX_CUS_UNL_MOB    = 48
IDX_BROKER         = 8
IDX_BROKER_MOBILE  = 9
IDX_BROKER_EMAIL   = 10
IDX_CUS_LOAD_EMAIL = 46
IDX_CUS_UNL_EMAIL  = 49
IDX_DRIVER         = 11
IDX_DRIVER_MOBILE  = 12
IDX_VEHICLE_OWNER  = 13
IDX_GC_STATUS      = 17   # Bal Payment / Acknowledged / UnLoaded / Loaded ...
IDX_VEHICLE_NO     = 18
IDX_ORIGIN         = 19
IDX_DESTINATION    = 20
IDX_PENDING_STATUS = 27   # Post GC(MG less than LQ) / Post GC2(...)
IDX_UNLOADING_DT   = 29
IDX_THREAD_REMARKS = 34   # "Remarks by : ..."
IDX_HOLD_REMARKS   = 33
IDX_FREIGHT_AMT    = 35
IDX_MATERIAL_DESC  = 63
MIN_COLS = 64

COLS = ["gc_no", "gc_date", "from_city", "to_city", "party", "vehicle_no",
        "owner_name", "owner_phone", "driver_name", "driver_phone", "wo_no",
        "wo_date", "gc_status", "freight_amt", "material", "hold_remarks",
        "thread_remarks", "pending_status", "vehicle_owner", "oper_incharge",
        "unloading_date", "unload_incharge", "backend_exec", "posted_by",
        "transit_days", "vehicle_reached", "vehicle_reached_time", "unl_plcmnt", "unl_plcmnt_time",
        "unloaded_on", "ack_received", "bill_value", "sales_person", "load_status", "start_date", "trip_status",
        "owner_mobile", "cus_load_name", "cus_load_mobile", "cus_unl_name", "cus_unl_mobile", "ewb_no", "ewb_date", "ewb_upto",
        "broker_email", "cus_load_email", "cus_unl_email"]


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS gc_pending(
        gc_no TEXT PRIMARY KEY, gc_date TEXT, from_city TEXT, to_city TEXT,
        party TEXT, vehicle_no TEXT, owner_name TEXT, owner_phone TEXT,
        driver_name TEXT, driver_phone TEXT, wo_no TEXT, gc_status TEXT,
        freight_amt TEXT, material TEXT, hold_remarks TEXT, thread_remarks TEXT,
        pending_status TEXT, status TEXT DEFAULT 'Pending', updated_at TEXT)""")
    have = {r[1] for r in con.execute("PRAGMA table_info(gc_pending)")}
    for c in ["wo_date", "vehicle_owner", "oper_incharge", "unloading_date", "pod_file", "unload_incharge", "backend_exec", "posted_by",
              "transit_days", "vehicle_reached", "vehicle_reached_time", "unl_plcmnt", "unl_plcmnt_time",
              "unloaded_on", "ack_received", "bill_value", "sales_person", "load_status", "start_date", "trip_status",
        "owner_mobile", "cus_load_name", "cus_load_mobile", "cus_unl_name", "cus_unl_mobile", "tracking_link", "ewb_no", "ewb_date", "ewb_upto", "broker_email", "cus_load_email", "cus_unl_email"]:
        if c not in have:
            con.execute(f"ALTER TABLE gc_pending ADD COLUMN {c} TEXT")
    for c in ['intu_last_ping', 'intu_location', 'intu_dist_km', 'intu_eta', 'intu_sim', 'intu_operator', 'intu_trip_status', 'intu_reached_at', 'intu_lat', 'intu_lon', 'intu_ewb_upto', 'intu_ewb_ext', 'intu_ewb_list']:
        if c not in have:
            con.execute(f"ALTER TABLE gc_pending ADD COLUMN {c} TEXT")
    for c in ['sjv_no', 'bill_state', 'invoice_no', 'invoice_date', 'lr_date', 'soft_done', 'cancelled_inv', 'intu_end_time', 'intu_ended_by']:
        if c not in have:
            con.execute(f"ALTER TABLE gc_pending ADD COLUMN {c} TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS followup_notes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, gc_no TEXT, note TEXT,
        by_user TEXT, created_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS gc_followup(
        gc_no TEXT PRIMARY KEY, next_date TEXT, set_by TEXT, set_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS vehicles(
        vehicle_no TEXT PRIMARY KEY, driver_name TEXT, driver_phone TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS users(
        username TEXT PRIMARY KEY, password_hash TEXT, full_name TEXT)""")
    ucols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
    for c, d in (("role", "TEXT DEFAULT 'admin'"), ("exec_names", "TEXT DEFAULT ''"), ("view_all", "INTEGER DEFAULT 0"),
                 ("perm_billing", "TEXT DEFAULT 'all'"), ("perm_tracking", "INTEGER DEFAULT 1"), ("perm_eway", "INTEGER DEFAULT 1"), ("perm_ewb_extend", "INTEGER DEFAULT 0"), ("active", "INTEGER DEFAULT 1"),
                 ("erp_userid", "TEXT DEFAULT ''"), ("email", "TEXT DEFAULT ''"), ("intu_login", "TEXT DEFAULT ''"), ("mobile", "TEXT DEFAULT ''"), ("sales_names", "TEXT DEFAULT ''"),
                 ("must_change", "INTEGER DEFAULT 0"),      # 1 = the person must choose their own password at next login
                 ("sections", "TEXT")):                     # menu sections shown to this person, '|' separated; NULL = default (everything their rights allow)
        if c not in ucols:                      # existing logins become admins; new ones are set by the admin
            con.execute(f"ALTER TABLE users ADD COLUMN {c} {d}")
    con.execute("""CREATE TABLE IF NOT EXISTS sync_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_at TEXT, gc_count INTEGER, message TEXT)""")


CHUNK_DAYS = 175   # ERP API allows at most 6 months per request
TOTAL_DAYS = 365   # how far back to load (fetched in several 6-month pieces)

# ---- layout guard for the ERP GC report ----------------------------------------------------------
# The report is read by column POSITION (IDX_* above) and the ERP sends no column names. If the ERP team inserts, removes or
# reorders a column, every later column shifts and the app would silently show wrong data (and could mark live GCs Cleared).
# So before anything is written, a few key columns are checked to still look like what they should be. Adding new columns at the
# END of the report is harmless and passes this check.
_EMPTY = {"", "0", "None", "NONE", "NULL", "null", "00-00-0000", "-", "NA", "N/A"}


def _is_date(v):   return bool(re.match(r"\d{2}-\d{2}-\d{4}", v))
def _is_amount(v): return bool(re.fullmatch(r"[\d,]+(\.\d+)?", v))
def _is_phone(v):  return len(re.sub(r"\D", "", v)) >= 10 and re.sub(r"[\d\s,+/-]", "", v) == ""


LAYOUT_CHECKS = [
    (IDX_GC_NO,        "GC number",         lambda v: bool(re.fullmatch(r"\d{5,9}", v))),
    (IDX_GC_DT,        "GC date",           _is_date),
    (IDX_DRIVER_MOBILE, "driver mobile",    _is_phone),
    (IDX_VEHICLE_NO,   "vehicle number",    lambda v: bool(re.search(r"[A-Za-z]", v) and re.search(r"\d", v) and 5 <= len(v) <= 20)),
    (IDX_ACK_RECEIVED, "ack received date", _is_date),
    (IDX_FREIGHT_AMT,  "freight amount",    _is_amount),
    (IDX_EWB_NO,       "E-way bill number", lambda v: bool(re.fullmatch(r"\d{12}", v))),
    (IDX_UNLOADED_ON,  "unloaded-on date",  _is_date),
    (IDX_BILL_VALUE,   "bill value",        _is_amount),
    (IDX_OWNER_MOBILE, "owner mobile",      _is_phone),
]


def check_layout(rows):
    """Raise (so the whole sync stops and the last good data is kept) when the report no longer looks like the layout we read.
    Normal data passes every check at 95 to 100 percent; a shifted column fails it. The message names only column numbers."""
    weak, wrong = [], []
    for idx, label, ok in LAYOUT_CHECKS:
        vals = [str(g[idx]).strip() for g in rows if len(g) > idx]
        vals = [v for v in vals if v not in _EMPTY]
        if len(vals) < 30:                       # too few filled values to judge
            continue
        ratio = sum(1 for v in vals if ok(v)) / len(vals)
        if ratio < 0.3:
            wrong.append("column %d (%s)" % (idx, label))
        elif ratio < 0.8:
            weak.append("column %d (%s)" % (idx, label))
    if wrong or len(weak) >= 2:
        raise RuntimeError("ERP report layout has changed: " + ", ".join(wrong + weak) +
                           " no longer look as expected. Sync stopped and the last good data is kept; ask the ERP team what changed.")
    for w in weak:
        print("warning: ERP report %s looks unusual" % w)


def fetch_chunk(d1, d2):
    params = {
        "ReportName": config.ERP_REPORT_NAME,
        "d1": d1.strftime("%d-%m-%Y"),
        "d2": d2.strftime("%d-%m-%Y"),
        "Apikey": config.ERP_API_KEY,
        "txt_customerpick": "All",
        "txt_operinchargepick": "All",
        "txt_vehicleowner": "All",
    }
    r = requests.get(config.ERP_API_URL, params=params, timeout=180)
    r.raise_for_status()
    text = r.text
    if "</style>" in text:
        text = text.split("</style>", 1)[1]
    rows = json.loads(text.strip())
    if isinstance(rows, str):              # double-encoded JSON
        rows = json.loads(rows)
    if isinstance(rows, dict):
        if str(rows.get("status", "")).lower() == "failure":
            raise RuntimeError("ERP API error: " + str(rows.get("message")))
        rows = next((v for v in rows.values() if isinstance(v, list)), [])
    good = [g for g in rows
            if isinstance(g, list) and len(g) >= MIN_COLS and str(g[IDX_GC_NO]).strip()]
    if not good and any(isinstance(g, list) and g for g in rows):
        raise RuntimeError("ERP report layout has changed: the rows have fewer than %d columns. "
                           "Sync stopped and the last good data is kept; ask the ERP team what changed." % MIN_COLS)
    return good


def fetch_erp_rows():
    """Load the last TOTAL_DAYS days in 6-month pieces, newest first, then merge (no duplicates).
    If any piece fails the whole sync fails, so nothing is wrongly marked Cleared."""
    today = datetime.now()
    end, limit, merged = today, today - timedelta(days=TOTAL_DAYS), {}
    while end > limit:
        start = max(end - timedelta(days=CHUNK_DAYS), limit)
        for g in fetch_chunk(start, end):
            merged.setdefault(str(g[IDX_GC_NO]).strip(), g)
        end = start - timedelta(days=1)
    rows = list(merged.values())
    check_layout(rows)                 # stop here, before anything is written, if the ERP changed the column order
    return rows


def valid_date(v):
    v = str(v or "").strip()
    return bool(v) and v not in ("00-00-0000", "0000-00-00", "0")


def trip_status(g):
    """'Status As Per Plumbee' - same logic as the Power BI Trip_Status measure."""
    st = str(g[IDX_GC_STATUS]).strip()
    simple = {"Acknowledged": "Bill Pending", "Active": "LR yet to be Booked",
              "Bal Payment": "Bill Pending", "Loaded": "In-Transit", "Truck Placed": "In-Transit",
              "Intu Check Status": "In-Transit", "UnLoaded": "Physical Ack Pending"}
    if st in ("Acknowledged", "Bal Payment") and not valid_date(g[IDX_ACK_RECEIVED]):
        return "Ack Not Received"      # Bill Pending needs "Ack Received On" (SJV check is done in sync_billing)
    if st in simple:
        return simple[st]
    if st == "UnLoad Confirm":
        plc, unl, rch = valid_date(g[IDX_UNLD_PLCMNT]), valid_date(g[IDX_UNLOADED_ON]), valid_date(g[IDX_REACHED_GATE])
        if plc and unl:
            return "Waiting for Ack Soft Copy"
        if plc:
            return "Waiting for Unloading"
        if rch and not unl:
            return "Waiting for Gate-Entry"
    return "Inform to Naidu"


def to_record(g):
    s = lambda i: str(g[i]).strip() if g[i] is not None else ""
    return (s(IDX_GC_NO), s(IDX_GC_DT), s(IDX_ORIGIN), s(IDX_DESTINATION), s(IDX_CUSTOMER),
            s(IDX_VEHICLE_NO), s(IDX_BROKER), s(IDX_BROKER_MOBILE), s(IDX_DRIVER),
            s(IDX_DRIVER_MOBILE), s(IDX_WO_NO), s(IDX_WO_DT), s(IDX_GC_STATUS),
            s(IDX_FREIGHT_AMT), s(IDX_MATERIAL_DESC), s(IDX_HOLD_REMARKS),
            s(IDX_THREAD_REMARKS), s(IDX_PENDING_STATUS), s(IDX_VEHICLE_OWNER),
            s(IDX_OPER_INCHARGE), s(IDX_UNLOADING_DT), s(IDX_UNLOAD_INCHARGE),
            s(IDX_BACKEND_EXEC), s(IDX_POSTED_BY),
            s(IDX_TRANSIT_DAYS), s(IDX_REACHED_GATE), s(IDX_REACHED_TIME), s(IDX_UNLD_PLCMNT),
            s(IDX_UNLD_PLC_TIME), s(IDX_UNLOADED_ON), s(IDX_ACK_RECEIVED), s(IDX_BILL_VALUE),
            s(IDX_SALES_PERSON), s(IDX_LOAD_STATUS), s(IDX_START_DT), trip_status(g),
            s(IDX_OWNER_MOBILE), s(IDX_CUS_LOAD_NAME), s(IDX_CUS_LOAD_MOB), s(IDX_CUS_UNL_NAME), s(IDX_CUS_UNL_MOB),
            s(IDX_EWB_NO), s(IDX_EWB_DT), s(IDX_EWB_UPTO),
            s(IDX_BROKER_EMAIL), s(IDX_CUS_LOAD_EMAIL), s(IDX_CUS_UNL_EMAIL))


def sync_gc(con):
    rows = fetch_erp_rows()
    now = datetime.now().isoformat(timespec="seconds")
    updates = ", ".join(f"{c}=excluded.{c}" for c in COLS[1:])
    sql = (f"INSERT INTO gc_pending({','.join(COLS)}, status, updated_at) "
           f"VALUES({','.join('?' * len(COLS))}, 'Pending', ?) "
           f"ON CONFLICT(gc_no) DO UPDATE SET {updates}, status='Pending', "
           f"updated_at=excluded.updated_at")
    con.executemany(sql, [to_record(g) + (now,) for g in rows])
    # LR date (ERP column 16): empty/00-00-0000 until the LR is booked
    con.executemany("UPDATE gc_pending SET lr_date=? WHERE gc_no=?",
                    [((str(g[16]).strip()[:10] if str(g[16]).strip() not in ("", "0", "None", "00-00-0000") else ""), str(g[IDX_GC_NO]).strip()) for g in rows if len(g) > 16])
    # keep the known billing result while the long sync runs (the upsert above resets trip_status to the Plum-computed value)
    con.execute("UPDATE gc_pending SET trip_status='Bill Completed' WHERE bill_state='Bill Completed'")
    con.execute("UPDATE gc_pending SET trip_status='Bill Not Posted' WHERE bill_state='Bill Not Posted'")

    if rows:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS _cur(gc_no TEXT PRIMARY KEY)")
        con.execute("DELETE FROM _cur")
        con.executemany("INSERT OR IGNORE INTO _cur VALUES(?)",
                        [(str(g[IDX_GC_NO]).strip(),) for g in rows])
        con.execute("UPDATE gc_pending SET status='Cleared', updated_at=? "
                    "WHERE status!='Cleared' AND gc_no NOT IN (SELECT gc_no FROM _cur)", (now,))
    return len(rows)


def sync_vehicles(con):
    """Fetch driver details from the office SQL Server. Failure does not stop GC sync."""
    try:
        import pyodbc
        office = pyodbc.connect(config.OFFICE_DB, timeout=10)
        n = 0
        for v in office.execute("SELECT VehicleNo, DriverName, DriverPhone FROM Vehicles"):
            con.execute("INSERT OR REPLACE INTO vehicles VALUES(?,?,?)",
                        (v.VehicleNo, v.DriverName, v.DriverPhone))
            n += 1
        office.close()
        return f"vehicles: {n}"
    except Exception as e:
        return f"vehicles skip: {e}"


def sync_erp_users(con):
    """Employee list from the ERP Users API (positional rows). Used to find e-mail / mobile for names seen in GC reports."""
    name = getattr(config, "ERP_USERS_REPORT", "")
    if not name:
        return "users skip: not configured"
    try:
        r = requests.get(config.ERP_API_URL, params={"ReportName": name, "Apikey": config.ERP_API_KEY}, timeout=120)
        r.raise_for_status()
        t = re.sub(r"<(script|style).*?</\1>", "", r.text, flags=re.S)
        t = re.sub(r"<[^>]+>", " ", t).strip()
        i, j = t.index("[["), t.rindex("]]") + 2
        rows = [x for x in json.loads(t[i:j]) if isinstance(x, list) and len(x) >= 13]
        if not rows:
            return "users skip: empty"
        con.execute("CREATE TABLE IF NOT EXISTS erp_users(user_id TEXT PRIMARY KEY, entity TEXT, emp_name TEXT, mobile TEXT, email TEXT, backend TEXT, status TEXT)")
        con.execute("DELETE FROM erp_users")
        con.executemany("INSERT OR REPLACE INTO erp_users VALUES(?,?,?,?,?,?,?)",
                        [(str(x[1]).strip(), str(x[2]).strip(), (str(x[10]).strip() if len(x) > 10 and str(x[10]).strip() else str(x[3]).strip()), str(x[7]).strip(),
                          str(x[8]).strip(), str(x[11]).strip(), str(x[12]).strip()) for x in rows])
        con.commit()
        return f"users: {len(rows)}"
    except Exception as e:
        return f"users skip: {e}"


# ---------- IntuTrack live-tracking links (ERP report INTU_TRACK) ----------
INTU_GC_IDX = 26      # GC Control No (same number as in the GC pending report)
INTU_LINK_IDX = 30    # public tracking link


def fetch_intu_chunk(d1, d2):
    params = {
        "ReportName": "INTU_TRACK",
        "Apikey": config.ERP_API_KEY,
        "d1": d1.strftime("%Y-%m-%d"),
        "d2": d2.strftime("%Y-%m-%d"),
        "txt_gccontrolno": "All",
        "txt_marketingperson": "All",
        "txt_customerpick": "All",
        "txt_operinchargepick": "All",
    }
    r = requests.get(config.ERP_API_URL, params=params, timeout=300)
    r.raise_for_status()
    text = r.text
    if "</style>" in text:
        text = text.split("</style>", 1)[1]
    rows = json.loads(text.strip())
    if isinstance(rows, str):
        rows = json.loads(rows)
    if isinstance(rows, dict):
        if str(rows.get("status", "")).lower() == "failure":
            raise RuntimeError("INTU_TRACK error: " + str(rows.get("message")))
        rows = next((v for v in rows.values() if isinstance(v, list)), [])
    return [g for g in rows if isinstance(g, list) and len(g) > INTU_LINK_IDX]


def sync_tracking(con):
    """gc_no -> tracking link. Failure here never stops the GC sync."""
    try:
        today = datetime.now()
        end, limit, links = today, today - timedelta(days=TOTAL_DAYS), {}
        while end > limit:
            start = max(end - timedelta(days=CHUNK_DAYS), limit)
            for g in fetch_intu_chunk(start, end):
                gc, link = str(g[INTU_GC_IDX]).strip(), str(g[INTU_LINK_IDX]).strip()
                if gc and link.lower().startswith("http"):
                    links[gc] = link
            end = start - timedelta(days=1)
        con.execute("UPDATE gc_pending SET tracking_link=''")
        con.executemany("UPDATE gc_pending SET tracking_link=? WHERE gc_no=?",
                        [(l, g) for g, l in links.items()])
        return f"tracking links: {len(links)}"
    except Exception as e:
        return f"tracking skip: {e}"



# ---------- IntuTrack live data (official API: running trips) ----------
INTU_COLS = ["intu_last_ping", "intu_location", "intu_dist_km", "intu_eta", "intu_sim", "intu_operator",
             "intu_trip_status", "intu_reached_at", "intu_lat", "intu_lon", "intu_ewb_upto", "intu_ewb_ext", "intu_ewb_list"]


def intu_get(params, timeout=240, tries=4):
    """IntuTrack sometimes answers 502/503/504 or times out: retry a few times with a growing pause."""
    import time
    last = None
    for i in range(tries):
        try:
            r = requests.get(config.INTUTRACK_API_URL, params=params,
                             headers={"Authorization": config.INTUTRACK_AUTH}, timeout=timeout)
            if r.status_code < 500:
                r.raise_for_status()
                return r
            last = RuntimeError(f"IntuTrack HTTP {r.status_code}")
        except requests.exceptions.RequestException as e:
            if isinstance(e, requests.exceptions.HTTPError):
                raise
            last = e
        time.sleep(5 * (i + 1))
    raise last


def fetch_intu_running():
    r = intu_get({"running": "true"}, timeout=180)
    data = r.json()
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    return data


def norm_valid(v):
    """IntuTrack gives valid-upto either as ISO (UTC) or as 'dd/mm/yyyy hh:mm:ss AM' (India time). Return ISO."""
    v = str(v or "").strip()
    if not v or v[:2].isdigit() and v[2] != "/":
        return v
    for fmt in ("%d/%m/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%dT%H:%M:%S") + "+05:30"
        except ValueError:
            pass
    return v


def ewb_json(it):
    """All E-way bills IntuTrack holds for the trip (no duplicates): [{n: number, u: valid upto, x: times extended}]."""
    out, seen = [], set()
    for e in (it.get("ewb_list") or []):
        n = str(e.get("ewbNo") or "").strip()
        if n and n not in seen:
            seen.add(n)
            out.append({"n": n, "u": norm_valid(e.get("validUpto")), "x": e.get("extendedTimes") or 0})
    if not out and (it.get("ewb_number") or it.get("ewbNo")):
        out.append({"n": str(it.get("ewb_number") or it.get("ewbNo")), "u": norm_valid(it.get("validUpto")),
                    "x": it.get("extendedTimes") or 0})
    return json.dumps(out)


def intu_record(it):
    ping = it.get("ping") or {}
    last = ping.get("createdAt") or ""
    loc = ping.get("loc") or it.get("location") or ["", ""]
    dist = ping.get("distance_remained", it.get("distance_remained"))
    # reached destination geofence but trip not ended yet
    reached = str(it.get("reached_set_time") or it.get("destination_geofence_time") or "")
    if not reached:
        for ev in it.get("status_events") or []:
            if ev.get("status") == "DEST_IN":
                reached = str(ev.get("time") or "")
    sim = ""
    ist = str(it.get("status") or "").strip().lower()
    if ist:    # IntuTrack's own status: "Offline" = offline; "Online" / "ACT" = online
        sim = "Offline" if ist == "offline" else "Online"
    elif last:
        try:
            age = datetime.now(timezone.utc).replace(tzinfo=None) - datetime.strptime(last[:19], "%Y-%m-%dT%H:%M:%S")
            sim = "Online" if age <= timedelta(hours=2) else "Offline"
        except ValueError:
            sim = ""
    return (last, str(ping.get("address") or it.get("reached_set_address") or ""),
            "" if dist in (None, "") else str(round(float(dist) / 1000, 1)),
            str(ping.get("curr_ETA") or it.get("curr_ETA") or ""), sim, str(it.get("operator") or ""),
            "Reached but Not Ended" if (reached or it.get("reached") in (1, True)) else "In Transit",
            reached, str(loc[0]), str(loc[1]),
            str(it.get("validUpto") or ""), str(it.get("extendedTimes") or ""), ewb_json(it))


def sync_intu_live(con):
    """Match IntuTrack running trips to GCs by tripId (taken from the tracking link). Never stops the GC sync."""
    import re
    try:
        raw = fetch_intu_running()
        trips = {str(it.get("_id")): intu_record(it) for it in raw}
        # latest position of every running vehicle (used to pre-fill e-way bill "Extend Validity")
        con.execute("CREATE TABLE IF NOT EXISTS intu_loc(truck TEXT PRIMARY KEY, city TEXT, state TEXT, pin TEXT, address TEXT, dist_km INTEGER, last_ping TEXT)")
        con.execute("DELETE FROM intu_loc")
        for it in raw:
            pg = it.get("ping") or {}
            tr = re.sub(r"[^A-Z0-9]", "", str(it.get("truck_number") or "").upper())
            if not tr:
                continue
            dr = pg.get("distance_remained") or it.get("distance_remained")
            con.execute("INSERT OR REPLACE INTO intu_loc VALUES(?,?,?,?,?,?,?)",
                        (tr, pg.get("city") or "", pg.get("state") or "", str(pg.get("pincode") or ""), pg.get("address") or "",
                         int(round(float(dr) / 1000)) if dr else None, pg.get("createdAt") or ""))
        rows = con.execute("SELECT gc_no, tracking_link FROM gc_pending WHERE tracking_link != ''").fetchall()
        sets = ", ".join(c + "=?" for c in INTU_COLS)
        con.execute("UPDATE gc_pending SET " + ", ".join(c + "=''" for c in INTU_COLS))
        n, used = 0, set()
        for gc_no, link in rows:
            m = re.search(r"tripId=([0-9a-fA-F]+)", link or "")
            if m and m.group(1) in trips:
                con.execute("UPDATE gc_pending SET " + sets + " WHERE gc_no=?", trips[m.group(1)] + (gc_no,))
                used.add(m.group(1))
                n += 1
        # A running trip carries a GC's E-way bill, but Plum still holds an OLD (ended) trip link for that GC:
        # the running trip is the real one. Use it for this GC (the old ended trip must not mark the GC "Trip Ended").
        fixed = 0
        for it in raw:
            tid = str(it.get("_id"))
            if tid in used:
                continue
            for e_ in json.loads(intu_record(it)[12] or "[]"):
                g_ = con.execute("SELECT gc_no, tracking_link FROM gc_pending WHERE status!='Cleared' AND trip_status NOT IN ('Bill Completed') "
                                 "AND ewb_no LIKE ? ORDER BY gc_no DESC LIMIT 1", ("%" + e_["n"] + "%",)).fetchone()
                if not g_:
                    continue
                m_ = re.search(r"tripId=([0-9a-fA-F]+)", g_[1] or "")
                if m_ and m_.group(1) in trips:       # the GC's own link is a live trip: nothing to correct
                    continue
                link_ = str(it.get("public_link") or it.get("public_map_link") or "")
                con.execute("UPDATE gc_pending SET " + sets + ", tracking_link=CASE WHEN ?!='' THEN ? ELSE tracking_link END WHERE gc_no=?",
                            trips[tid] + (link_, link_, g_[0]))
                used.add(tid)
                fixed += 1
                break
        n += fixed
        # running in IntuTrack but linked to no GC in ERP
        con.execute("""CREATE TABLE IF NOT EXISTS intu_unmatched(trip_id TEXT PRIMARY KEY, truck TEXT, status TEXT, sim TEXT,
                       last_ping TEXT, location TEXT, started TEXT, src TEXT, dest TEXT, operator TEXT, link TEXT, ewb_upto TEXT, ewb_nos TEXT, probable_gc TEXT, match_by TEXT, gc_info TEXT)""")
        con.execute("DROP TABLE IF EXISTS intu_unmatched_old")
        cols = [r[1] for r in con.execute("PRAGMA table_info(intu_unmatched)")]
        for c_ in ("ewb_nos", "probable_gc", "match_by", "gc_info"):
            if c_ not in cols:
                con.execute(f"ALTER TABLE intu_unmatched ADD COLUMN {c_} TEXT")
        con.execute("DELETE FROM intu_unmatched")
        for it in raw:
            tid = str(it.get("_id"))
            if tid in used:
                continue
            rec = intu_record(it)
            truck = str(it.get("truck_number") or "")
            nos = [e["n"] for e in json.loads(rec[12] or "[]")]
            pgc, by, info = "", "", ""
            for n_ in nos:     # same E-way bill number in a GC in Plum
                g_ = con.execute("SELECT gc_no, vehicle_no, trip_status, gc_status, tracking_link FROM gc_pending "
                                 "WHERE status!='Cleared' AND ewb_no LIKE ? ORDER BY gc_no DESC LIMIT 1", ("%" + n_ + "%",)).fetchone()
                if g_:
                    pgc, by = g_[0], "E-way bill " + n_
                    info = f"{g_[1]} | {g_[2]} | {g_[3]} | " + ("GC has a different tracking link" if g_[4] else "GC has no tracking link")
                    break
            if not pgc and truck:   # open GC of the same vehicle
                g_ = con.execute("SELECT gc_no, vehicle_no, trip_status, gc_status, tracking_link FROM gc_pending "
                                 "WHERE status!='Cleared' AND replace(upper(vehicle_no),' ','')=? AND trip_status NOT IN ('Bill Completed','Bill Not Posted','Bill Pending') "
                                 "ORDER BY gc_no DESC LIMIT 1", (truck.replace(" ", "").upper(),)).fetchone()
                if g_:
                    pgc, by = g_[0], "Vehicle number (E-way bill differs)"
                    info = f"{g_[1]} | {g_[2]} | {g_[3]} | " + ("GC has a different tracking link" if g_[4] else "GC has no tracking link")
            con.execute("INSERT OR REPLACE INTO intu_unmatched(trip_id,truck,status,sim,last_ping,location,started,src,dest,operator,link,ewb_upto,ewb_nos,probable_gc,match_by,gc_info) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (tid, str(it.get("truck_number") or ""), rec[6], rec[4], rec[0], rec[1],
                         str(it.get("startTime") or it.get("createdAt") or ""),
                         str(it.get("src_city") or it.get("srcname") or ""), str(it.get("dest_city") or it.get("destname") or ""),
                         str(it.get("operator") or ""), str(it.get("public_link") or it.get("public_map_link") or ""),
                         str(rec[10]), ",".join(nos), pgc, by, info))
        # one vehicle should have one running trip: list vehicles that have two or more in IntuTrack
        con.execute("""CREATE TABLE IF NOT EXISTS intu_dups(trip_id TEXT PRIMARY KEY, truck TEXT, status TEXT, sim TEXT, started TEXT,
                       src TEXT, dest TEXT, ewb_nos TEXT, gc_no TEXT, location TEXT, last_ping TEXT, link TEXT)""")
        con.execute("DELETE FROM intu_dups")
        by_truck = {}
        for it in raw:
            k = re.sub(r"\s+", "", str(it.get("truck_number") or "")).upper()
            if k:
                by_truck.setdefault(k, []).append(it)
        gc_of = {}
        for gc_no, link in rows:
            m = re.search(r"tripId=([0-9a-fA-F]+)", link or "")
            if m:
                gc_of[m.group(1)] = gc_no
        nd = 0
        for k, its in by_truck.items():
            if len(its) < 2:
                continue
            nd += 1
            for it in its:
                rec = intu_record(it)
                tid = str(it.get("_id"))
                con.execute("INSERT OR REPLACE INTO intu_dups VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (tid, str(it.get("truck_number") or ""), rec[6], rec[4],
                             str(it.get("startTime") or it.get("createdAt") or ""),
                             str(it.get("src_city") or it.get("srcname") or ""), str(it.get("dest_city") or it.get("destname") or ""),
                             ",".join(e["n"] for e in json.loads(rec[12] or "[]")), gc_of.get(tid, ""), rec[1], rec[0],
                             str(it.get("public_link") or it.get("public_map_link") or "")))
        return f"intutrack live: {n}/{len(trips)} running trips matched, {nd} vehicle(s) with 2+ running trips"
    except Exception as e:
        return f"intutrack live skip: {e}"


# ---------- IntuTrack ended trips (running=false, paged): end time + who ended it ----------
def sync_intu_ended(con, limit=3000):
    """Trips already ended in IntuTrack carry endTime/endedBy. Match to GCs by tripId. Never stops the GC sync.
    (The API ignores 'page'; one call with a big 'limit' returns the most recent ended trips.)"""
    import re
    try:
        r = intu_get({"running": "false", "limit": str(limit)}, timeout=240)
        data = r.json()
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        ended = {str(it.get("_id")): (str(it.get("endTime")), str(it.get("endedBy") or ""))
                 for it in data if it.get("endTime")}
        con.execute("CREATE TABLE IF NOT EXISTS intu_end_ewb(trip_id TEXT PRIMARY KEY, expiry TEXT, ewb TEXT)")
        con.execute("DELETE FROM intu_end_ewb")
        for it in data:
            if it.get("endTime"):
                con.execute("INSERT OR REPLACE INTO intu_end_ewb VALUES(?,?,?)",
                            (str(it.get("_id")), str(it.get("eway_expiry") or ""), str(it.get("ewb_number") or it.get("ewbno") or "")))
        con.execute("UPDATE gc_pending SET intu_end_time='', intu_ended_by=''")
        rows = con.execute("SELECT gc_no, tracking_link FROM gc_pending WHERE tracking_link != ''").fetchall()
        n = 0
        for gc_no, link in rows:
            m = re.search(r"tripId=([0-9a-fA-F]+)", link or "")
            if m and m.group(1) in ended:
                con.execute("UPDATE gc_pending SET intu_end_time=?, intu_ended_by=?, "
                            "intu_trip_status=CASE WHEN COALESCE(intu_trip_status,'')='' THEN 'Trip Ended' ELSE intu_trip_status END "
                            "WHERE gc_no=?", ended[m.group(1)] + (gc_no,))
                n += 1
        return f"intutrack ended: {n} GCs matched ({len(ended)} ended trips read)"
    except Exception as e:
        return f"intutrack ended skip: {e}"


# ---------- Billing status (GC_PROFITABILITY_REPORT): SJV Number present = Bill Completed ----------
PROFIT_GC_IDX, PROFIT_SJV_IDX, PROFIT_INV_IDX, PROFIT_IDT_IDX = 10, 56, 25, 26
PROFIT_GROSS_IDX = 27   # "Gross Value" (= Qty x Rate); the GC report only has the per-tonne rate
#   # "GC Control No", "SJV Number", "Invoice No", "Invoice Date"   # "GC Control No", "SJV Number", "Invoice No"


def fetch_profit_chunk(d1, d2):
    params = {"ReportName": "GC_PROFITABILITY_REPORT", "d1": d1.strftime("%d-%m-%Y"), "d2": d2.strftime("%d-%m-%Y"),
              "Apikey": config.ERP_API_KEY, "txt_operinchargepick": "All", "txt_origin": "All",
              "txt_destination": "All", "txt_vehiclecategorypick": "All", "PBLAPICall": "Gcprofitability"}
    r = requests.get(config.ERP_API_URL, params=params, timeout=300)
    r.raise_for_status()
    text = r.text.split("</style>", 1)[-1].strip()
    rows = json.loads(text)
    if isinstance(rows, str):
        rows = json.loads(rows)
    if isinstance(rows, dict):
        raise RuntimeError("profitability API: " + str(rows.get("message")))
    return [x for x in rows if isinstance(x, list) and len(x) > PROFIT_SJV_IDX]


INV_DETAIL = {}   # invoice no -> (party, date dd-mm-yyyy, amount, sjv), filled by fetch_invoice_status


def _amt(s):
    try:
        return round(float(s), 2)
    except Exception:
        return None


def find_replacement(cinv, used, inv_status):
    """A cancelled invoice is usually re-raised as another invoice (often a proforma) for the same party and amount.
    The ERP report keeps showing the old link, so look for the replacement: same party, same amount, not cancelled,
    not already linked to another GC, closest date (within 20 days)."""
    d = INV_DETAIL.get(cinv)
    if not d:
        return None
    party, dt, amt, _ = d
    a0 = _amt(amt)
    if not a0:
        return None
    try:
        t0 = datetime.strptime(dt, "%d-%m-%Y")
    except Exception:
        return None
    best = None
    for no, (pt, dd, am, sj) in INV_DETAIL.items():
        if no == cinv or no in used or pt != party or _amt(am) != a0 or inv_status.get(no) == "Cancelled":
            continue
        try:
            gap = abs((datetime.strptime(dd, "%d-%m-%Y") - t0).days)
        except Exception:
            continue
        if gap <= 20 and (best is None or gap < best[0]):
            best = (gap, no)
    return best[1] if best else None


def fetch_invoice_status():
    """POSTED_INVOICE_REPORT (invstatus=All): invoice no -> Posted / Cancelled / Active (created, not posted yet)."""
    out, today = {}, datetime.now()
    INV_DETAIL.clear()
    end, limit = today, today - timedelta(days=TOTAL_DAYS + 40)
    while end > limit:
        start = max(end - timedelta(days=CHUNK_DAYS), limit)
        params = {"ReportName": "POSTED_INVOICE_REPORT", "Apikey": config.ERP_API_KEY, "invstatus": "All",
                  "d1": start.strftime("%d-%m-%Y"), "d2": end.strftime("%d-%m-%Y"), "txt_useridpick": "All"}
        r = requests.get(config.ERP_API_URL, params=params, timeout=300)
        r.raise_for_status()
        rows = json.loads(r.text.split("</style>", 1)[-1].strip())
        if isinstance(rows, str):
            rows = json.loads(rows)
        if isinstance(rows, dict):
            raise RuntimeError("invoice status API: " + str(rows.get("message")))
        for x in rows:
            if isinstance(x, list) and len(x) > 11:
                out[str(x[1]).strip()] = str(x[11]).strip()
                sj = str(x[10]).strip()
                INV_DETAIL[str(x[1]).strip()] = (str(x[4]).strip().upper(), str(x[3]).strip(), str(x[8]).replace(",", "").strip(),
                                                 "" if sj in ("0", "None") else sj)
        end = start - timedelta(days=1)
    return out


def sync_billing(con):
    """Billing state from GC_PROFITABILITY_REPORT: Invoice+SJV = Bill Completed, Invoice only = Bill Not Posted. Never stops the GC sync."""
    try:
        try:
            inv_status = fetch_invoice_status()
            inv_note = ""
        except Exception as e:
            inv_status, inv_note = {}, f" (invoice status skipped: {e})"
        today = datetime.now()
        end, limit, found = today, today - timedelta(days=TOTAL_DAYS + 40), {}
        while end > limit:
            start = max(end - timedelta(days=CHUNK_DAYS), limit)
            for x in fetch_profit_chunk(start, end):
                gc = str(x[PROFIT_GC_IDX]).strip()
                sjv = str(x[PROFIT_SJV_IDX]).strip()
                inv = str(x[PROFIT_INV_IDX]).strip()
                sjv = "" if sjv in ("0", "None") else sjv
                inv = "" if inv in ("0", "None") else inv
                cinv = ""
                if inv and inv_status.get(inv) == "Cancelled":   # a cancelled invoice is no invoice: the GC has to be billed again
                    cinv, inv, sjv = inv, "", ""
                if gc and (gc not in found or (inv and not found[gc][1])):
                    idt = str(x[PROFIT_IDT_IDX]).strip()
                    idt = "" if idt in ("0", "None") else idt[:10]
                    gv = str(x[PROFIT_GROSS_IDX]).replace(",", "").strip()
                    gv = "" if gv in ("0", "0.00", "None") else gv
                    found[gc] = (sjv, inv, idt, gv, cinv)
            end = start - timedelta(days=1)
        # A cancelled invoice that was re-raised as another invoice: link the GC to the replacement
        used = {v[1] for v in found.values() if v[1]}
        for gc, (sjv, inv, idt, gv, cinv) in list(found.items()):
            if cinv and not inv:
                rep_no = find_replacement(cinv, used, inv_status)
                if rep_no:
                    pt, dd, am, sj = INV_DETAIL[rep_no]
                    used.add(rep_no)
                    found[gc] = (sj, rep_no, dd[:10], "", "")
        # The report attaches a stray SJV to GCs that have no invoice (verified in ERP: GC 1941724 has none),
        # so an SJV only counts when the GC itself has an invoice.
        # Invoice + SJV    = posted               -> Bill Completed
        # Invoice, no SJV  = created, not posted  -> Bill Not Posted
        # no Invoice       = not billed           -> Bill Not Completed (any SJV is ignored)
        for gc, (sjv, inv, idt, gv, cinv) in found.items():
            if not inv:
                sjv = ""
            state = "Bill Completed" if (inv and sjv) else "Bill Not Posted" if inv else "Bill Not Completed"
            if cinv:
                gv = ""
            con.execute("UPDATE gc_pending SET sjv_no=?, invoice_no=?, invoice_date=?, bill_state=?, cancelled_inv=?, bill_value=CASE WHEN ?!='' THEN ? ELSE bill_value END WHERE gc_no=?", (sjv, inv, idt if inv else "", state, cinv, gv, gv, gc))
        # PBL Own Loads are billed with an ONV invoice and never get an SJV: invoice = Bill Completed
        con.execute("UPDATE gc_pending SET bill_state='Bill Completed' WHERE bill_state='Bill Not Posted' AND load_status='Own Loads'")
        # at ANY stage: posted = Bill Completed, created-not-posted = Bill Not Posted
        con.execute("UPDATE gc_pending SET trip_status='Bill Completed' WHERE bill_state='Bill Completed'")
        con.execute("UPDATE gc_pending SET trip_status='Bill Not Posted' WHERE bill_state='Bill Not Posted'")
        # cancelled invoice: back to Bill Pending (ack received) instead of staying in the billed stages
        con.execute("UPDATE gc_pending SET trip_status=CASE WHEN COALESCE(ack_received,'') NOT IN ('','0','00-00-0000') THEN 'Bill Pending' ELSE 'Ack Not Received' END "
                    "WHERE COALESCE(cancelled_inv,'')!='' AND bill_state='Bill Not Completed' AND trip_status IN ('Bill Not Posted','Bill Completed')")
        return f"billing: {len(found)} GCs checked, {sum(1 for v in found.values() if v[4])} cancelled invoices{inv_note}"
    except Exception as e:
        return f"billing skip: {e}"


def _pdt(v):
    try:
        return datetime.strptime(v or "", "%d/%m/%Y %I:%M:%S %p").isoformat(timespec="minutes")
    except Exception:
        return ""


def ewb_fetch_one(no):
    """GetEWB for one e-way bill number -> (no, details dict) or None."""
    today = datetime.now().date()
    body = {"GSTIN": config.EWB_GSTIN, "ewbNo": int(no), "EWBUserName": config.EWB_USER, "EWBPassword": config.EWB_PASS,
            "Year": today.year, "Month": today.month, "EFUserName": config.EWB_EF_USER,
            "EFPassword": config.EWB_EF_PASS, "CDKey": config.EWB_CDKEY}
    try:
        r = requests.post(config.EWB_URL + "/GetEWB", json=body, timeout=90,
                          headers={"Authorization": config.EWB_AUTH, "Content-Type": "application/json"})
        d = r.json()
        if isinstance(d, str):
            d = json.loads(d)
        it = d[0]
        if str(it.get("IsSuccess")).lower() != "true" or not it.get("EWBDetails"):
            return None
        return no, json.loads(it["EWBDetails"])
    except Exception:
        return None


def ewb_store(con, no, x):
    con.execute("CREATE TABLE IF NOT EXISTS ewb_extra(ewb_no TEXT PRIMARY KEY, from_name TEXT, to_name TEXT, from_place TEXT, vehicle TEXT)")
    con.execute("INSERT OR REPLACE INTO ewb_portal VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (no, x.get("status") or "", _pdt(x.get("ewayBillDate")), x.get("fromGstin") or "",
                 str(x.get("docNo") or ""), x.get("docDate") or "", x.get("toPlace") or "", _pdt(x.get("validUpto")),
                 int(x.get("extendedTimes") or 0), x.get("rejectStatus") or "", datetime.now().isoformat(timespec="seconds")))
    vl = x.get("VehiclListDetails") or []
    veh = (vl[-1].get("vehicleNo") if vl and isinstance(vl[-1], dict) else "") or ""
    con.execute("INSERT OR REPLACE INTO ewb_extra VALUES(?,?,?,?,?)",
                (no, x.get("fromTrdName") or "", x.get("toTrdName") or "", x.get("fromPlace") or "", veh))


def sync_ewb(con):
    """E-way bills where P.B.L. is the transporter (Webtel GetEWBForTransporter), last EWB_DAYS days."""
    if not (getattr(config, "EWB_CDKEY", "") and getattr(config, "EWB_EF_USER", "") and getattr(config, "EWB_AUTH", "")):
        return "ewb skip: not configured"
    try:
        con.execute("CREATE TABLE IF NOT EXISTS ewb_manual(ewb_no TEXT PRIMARY KEY, added_by TEXT, added_at TEXT)")
        con.execute("""CREATE TABLE IF NOT EXISTS ewb_portal(
            ewb_no TEXT PRIMARY KEY, status TEXT, ewb_date TEXT, gen_gstin TEXT, doc_no TEXT, doc_date TEXT,
            del_place TEXT, valid_upto TEXT, extended INTEGER, reject_status TEXT, fetched_on TEXT)""")
        days = int(getattr(config, "EWB_DAYS", 20))
        today = datetime.now().date()
        n = errs = 0
        for off in range(days):
            d = today - timedelta(days=off)
            body = {"GSTIN": config.EWB_GSTIN, "Date": int(d.strftime("%Y%m%d")), "Year": d.year, "Month": d.month,
                    "EWBUserName": config.EWB_USER, "EWBPassword": config.EWB_PASS,
                    "EFUserName": config.EWB_EF_USER, "EFPassword": config.EWB_EF_PASS, "CDKey": config.EWB_CDKEY}
            try:
                r = requests.post(config.EWB_URL + "/GetEWBForTransporter", json=body, timeout=120,
                                  headers={"Authorization": config.EWB_AUTH, "Content-Type": "application/json"})
                data = r.json()
                if isinstance(data, str):
                    data = json.loads(data)
                item = data[0] if isinstance(data, list) and data else {}
            except Exception:
                errs += 1
                continue
            if str(item.get("IsSuccess")).lower() != "true" or not item.get("EWBDetails"):
                continue          # no bills that day (or an API message such as 336)
            try:
                rows = json.loads(item["EWBDetails"])
            except Exception:
                errs += 1
                continue
            for x in rows:
                try:
                    vu = datetime.strptime(x.get("validUpto") or "", "%d/%m/%Y %I:%M:%S %p").isoformat(timespec="minutes")
                except Exception:
                    vu = ""
                try:
                    ed = datetime.strptime(x.get("ewbDate") or "", "%d/%m/%Y %I:%M:%S %p").isoformat(timespec="minutes")
                except Exception:
                    ed = ""
                con.execute("INSERT OR REPLACE INTO ewb_portal VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (str(int(x.get("ewbNo") or 0)), x.get("status") or "", ed, x.get("genGstin") or "",
                             str(x.get("docNo") or ""), x.get("docDate") or "", x.get("delPlace") or "", vu,
                             int(x.get("extendedTimes") or 0), x.get("rejectStatus") or "",
                             datetime.now().isoformat(timespec="seconds")))
                n += 1
        # 1b) bills generated by P.B.L. itself (GetEWBByDate)
        own = 0
        for off in range(days):
            d = today - timedelta(days=off)
            body = {"GSTIN": config.EWB_GSTIN, "Date": d.strftime("%d/%m/%Y"), "EWBUserName": config.EWB_USER,
                    "EWBUserPassword": config.EWB_PASS, "EWBPassword": config.EWB_PASS, "EFUserName": config.EWB_EF_USER,
                    "EFPassword": config.EWB_EF_PASS, "CDKey": config.EWB_CDKEY}
            try:
                r = requests.post(config.EWB_URL + "/GetEWBByDate", json=body, timeout=120,
                                  headers={"Authorization": config.EWB_AUTH, "Content-Type": "application/json"})
                data = r.json()
                if isinstance(data, str):
                    data = json.loads(data)
                item = data[0] if isinstance(data, list) and data else {}
                rows = item.get("EWBDetails")
                if isinstance(rows, str):
                    rows = json.loads(rows)
                if str(item.get("IsSuccess")).lower() != "true" or not isinstance(rows, list):
                    continue
            except Exception:
                errs += 1
                continue
            for x in rows:
                def pd_(v):
                    try:
                        return datetime.strptime(v or "", "%d/%m/%Y %I:%M:%S %p").isoformat(timespec="minutes")
                    except Exception:
                        return ""
                con.execute("INSERT OR REPLACE INTO ewb_portal VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (str(int(x.get("ewbNo") or 0)), x.get("status") or "", pd_(x.get("ewbDate")), x.get("genGstin") or "",
                             str(x.get("docNo") or ""), x.get("docDate") or "", x.get("delPlace") or "", pd_(x.get("validUpto")),
                             int(x.get("extendedTimes") or 0), x.get("rejectStatus") or "", datetime.now().isoformat(timespec="seconds")))
                own += 1
        con.commit()
        # 2) E-way numbers written in Plum for GCs still on the road / not yet unloaded (GetEWB, one call per number)
        import re
        from concurrent.futures import ThreadPoolExecutor
        nums = set()
        for (e,) in con.execute("SELECT ewb_no FROM gc_pending WHERE ifnull(ewb_no,'')<>'' AND trip_status IN "
                                "('In-Transit','Physical Ack Pending','Waiting for Ack Soft Copy','Waiting for Unloading')"):
            nums.update(re.findall(r"\d{12}", str(e).replace(" ", "")))
        try:
            for (e,) in con.execute("SELECT ewb_no FROM ewb_manual"):
                nums.add(e)
        except Exception:
            pass
        got = 0
        with ThreadPoolExecutor(max_workers=6) as ex:
            for res in ex.map(ewb_fetch_one, sorted(nums)):
                if res:
                    ewb_store(con, res[0], res[1])
                    got += 1
        con.commit()
        return f"ewb: {n} transporter + {own} own bills ({days} days) + {got}/{len(nums)} Plum bills" + (f", {errs} call error(s)" if errs else "")
    except Exception as e:
        return f"ewb skip: {e}"


def apply_oper_mapping(con):
    """Every GC has an Operation Incharge (the main person). The Backend Executive working for him is the one mapped on his
    Plum user ('Backend Executive' field). That executive replaces the GC's own backend_exec when the incharge has one;
    otherwise the GC's own value stays. The original Plum value is kept in backend_exec_gc."""
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(gc_pending)")}
        if "backend_exec_gc" not in cols:
            con.execute("ALTER TABLE gc_pending ADD COLUMN backend_exec_gc TEXT DEFAULT ''")
        if "oper_incharge_gc" not in cols:
            con.execute("ALTER TABLE gc_pending ADD COLUMN oper_incharge_gc TEXT DEFAULT ''")
        con.execute("UPDATE gc_pending SET backend_exec_gc=backend_exec, oper_incharge_gc=oper_incharge")
        # people who left: their GCs go to the user who now holds the same mailbox (set by the admin in table oper_map)
        con.execute("CREATE TABLE IF NOT EXISTS oper_map(old_name TEXT PRIMARY KEY, new_name TEXT, note TEXT, at TEXT)")
        for old_n, new_n in con.execute("SELECT old_name, new_name FROM oper_map").fetchall():
            con.execute("UPDATE gc_pending SET oper_incharge=? WHERE status!='Cleared' AND lower(trim(oper_incharge))=lower(trim(?))", (new_n, old_n))
        try:
            users = con.execute("SELECT user_id, entity, emp_name, backend FROM erp_users").fetchall()
        except Exception:
            return "oper-map skip: no users list"
        mp = {}
        for u in users:
            be = (u[3] or "").strip()
            if be and be.upper() not in ("NONE", "NA", "0000"):
                for k in (u[0], u[1], u[2]):
                    if (k or "").strip():
                        mp.setdefault(k.strip().lower(), be)
        n = 0
        for (op,) in con.execute("SELECT DISTINCT oper_incharge FROM gc_pending WHERE status!='Cleared'").fetchall():
            be = mp.get((op or "").strip().lower())
            if be:
                n += con.execute("UPDATE gc_pending SET backend_exec=? WHERE status!='Cleared' AND oper_incharge=? AND COALESCE(backend_exec,'')!=?",
                                 (be, op, be)).rowcount
        con.commit()
        return "oper-map: %d GCs" % n
    except Exception as e:
        return f"oper-map skip: {e}"


def apply_exec_overrides(con):
    """App-side reassignment of a GC's Backend Executive (e.g. the person resigned in Plum, Plum not yet changed).
    It holds only while Plum still shows the old name; once Plum changes it, the override is dropped."""
    try:
        con.execute("CREATE TABLE IF NOT EXISTS exec_override(gc_no TEXT PRIMARY KEY, from_exec TEXT, to_exec TEXT, by_user TEXT, at TEXT)")
        con.execute("DELETE FROM exec_override WHERE gc_no NOT IN (SELECT gc_no FROM gc_pending WHERE status!='Cleared')")
        con.execute("DELETE FROM exec_override WHERE gc_no IN (SELECT o.gc_no FROM exec_override o JOIN gc_pending g ON g.gc_no=o.gc_no "
                    "WHERE lower(COALESCE(g.backend_exec,''))!=lower(o.from_exec) AND lower(COALESCE(g.backend_exec,''))!=lower(o.to_exec))")
        con.execute("UPDATE gc_pending SET backend_exec=(SELECT to_exec FROM exec_override o WHERE o.gc_no=gc_pending.gc_no) "
                    "WHERE gc_no IN (SELECT gc_no FROM exec_override)")
        con.commit()
        return "reassigned: %d" % con.execute("SELECT COUNT(*) FROM exec_override").fetchone()[0]
    except Exception as e:
        return f"reassign skip: {e}"


def run():
    con = sqlite3.connect(DB_PATH, timeout=120)
    try:
        setup(con)
        try:   # stage-change tracking: the ERP has no date for "Ack Soft Copy received", so note the day a GC leaves that stage
            prev_soft = [r[0] for r in con.execute("SELECT gc_no FROM gc_pending WHERE trip_status='Waiting for Ack Soft Copy'")]
        except Exception:
            prev_soft = []
        count = sync_gc(con)
        apply_oper_mapping(con)
        apply_exec_overrides(con)
        vmsg = sync_erp_users(con) + " | " + sync_tracking(con) + " | " + sync_intu_live(con) + " | " + sync_intu_ended(con) + " | " + sync_billing(con) + " | " + sync_ewb(con)
        try:
            today_s = datetime.now().strftime("%d-%m-%Y")
            for gc in prev_soft:
                r = con.execute("SELECT trip_status FROM gc_pending WHERE gc_no=?", (gc,)).fetchone()
                if r and r[0] != 'Waiting for Ack Soft Copy':
                    con.execute("UPDATE gc_pending SET soft_done=? WHERE gc_no=?", (today_s, gc))
        except Exception as e:
            vmsg += f" | soft-done skip: {e}"
        vmsg = scrub(vmsg)           # error texts may contain the request URL: never keep keys in the log table
        con.execute("INSERT INTO sync_log(run_at, gc_count, message) VALUES(?,?,?)",
                    (datetime.now().isoformat(timespec="seconds"), count, vmsg))
        con.commit()
        print(f"Sync done: {datetime.now():%d-%m-%Y %H:%M}  |  GCs: {count}  |  {vmsg}")
        return count, vmsg
    finally:
        con.close()


if __name__ == "__main__":
    run()
