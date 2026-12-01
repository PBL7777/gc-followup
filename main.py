# main.py - GC Follow-up app
import os, re, json, sqlite3, secrets, hashlib, threading
import time as _time
from typing import Optional
from datetime import datetime, timedelta
from fastapi import FastAPI, Response, Cookie, HTTPException, Depends, UploadFile, File, Form, Request
from typing import List
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler
import sync, config
from logmask import scrub, install_log_mask
install_log_mask()          # API keys / passwords never reach logs, error messages or the database

BASE = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE)
UPLOADS = os.path.join(BASE, "uploads")
ASSETS = os.path.join(BASE, "assets")
os.makedirs(UPLOADS, exist_ok=True)
os.makedirs(ASSETS, exist_ok=True)

app = FastAPI(title="P.B.L.Transport GC Follow-up")
app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Tell browsers to use HTTPS only for this site (sent only when the request really came over HTTPS)."""
    resp = await call_next(request)
    if request.url.scheme == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp

SQL_GC_DATE = "date(substr(g.gc_date,7,4)||'-'||substr(g.gc_date,4,2)||'-'||substr(g.gc_date,1,2))"
SESSION_DAYS = 30
_sync_lock = threading.Lock()
last_sync = {"at": None, "count": None, "error": None}


def db():
    con = sqlite3.connect(os.path.join(BASE, "gc_app.db"), timeout=60)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    try:                                   # WAL: page loads are never blocked while a sync is writing
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as e:
        print("WAL not enabled:", e)
    sync.setup(con)
    con.execute("""CREATE TABLE IF NOT EXISTS sessions(
        token TEXT PRIMARY KEY, username TEXT, expires_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS upload_links(
        token TEXT PRIMARY KEY, gc_no TEXT, created_by TEXT, created_at TEXT, expires_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS gc_docs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, gc_no TEXT, doc_type TEXT, file TEXT,
        uploaded_by TEXT, link_token TEXT, uploaded_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS contact_log(
        id INTEGER PRIMARY KEY AUTOINCREMENT, gc_no TEXT, channel TEXT, target TEXT, phone TEXT, by_user TEXT, at TEXT)""")
    if "source" not in {r[1] for r in con.execute("PRAGMA table_info(contact_log)")}:
        con.execute("ALTER TABLE contact_log ADD COLUMN source TEXT DEFAULT ''")       # which dashboard card the action was started from
    con.execute("CREATE INDEX IF NOT EXISTS ix_contact_gc ON contact_log(gc_no, id)")
    if "seen" not in {r[1] for r in con.execute("PRAGMA table_info(gc_docs)")}:
        con.execute("ALTER TABLE gc_docs ADD COLUMN seen INTEGER DEFAULT 1")   # old rows count as seen
    if "plum_sent" not in {r[1] for r in con.execute("PRAGMA table_info(gc_docs)")}:
        con.execute("ALTER TABLE gc_docs ADD COLUMN plum_sent TEXT DEFAULT ''")  # time the file was attached to the GC in Plum
    if "first_upload_at" not in {r[1] for r in con.execute("PRAGMA table_info(upload_links)")}:
        con.execute("ALTER TABLE upload_links ADD COLUMN first_upload_at TEXT DEFAULT ''")   # link closes shortly after the driver uploads
        con.execute("UPDATE upload_links SET first_upload_at=(SELECT MIN(uploaded_at) FROM gc_docs d WHERE d.link_token=upload_links.token) "
                    "WHERE EXISTS (SELECT 1 FROM gc_docs d WHERE d.link_token=upload_links.token)")
    con.execute("CREATE TABLE IF NOT EXISTS attach_log(id INTEGER PRIMARY KEY AUTOINCREMENT, gc_no TEXT, file TEXT, userid TEXT, mode TEXT, ok INTEGER, resp TEXT, at TEXT)")
    con.commit()
    con.close()


def run_sync():
    if not _sync_lock.acquire(blocking=False):
        return
    try:
        last_sync.update(running=True)
        count, _ = sync.run()
        last_sync.update(at=datetime.now().isoformat(timespec="seconds"), count=count, error=None)
    except Exception as e:
        last_sync.update(at=datetime.now().isoformat(timespec="seconds"), error=scrub(e))
        print("Sync error:", scrub(e))
    finally:
        last_sync.update(running=False)
        _sync_lock.release()


init_db()
try:   # after a restart, show the time of the last completed sync until the new one finishes
    _c = db()
    _r = _c.execute("SELECT run_at, gc_count FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
    _c.close()
    if _r:
        last_sync.update(at=_r[0], count=_r[1])
except Exception:
    pass
def _teams_post(subject, text, to=""):
    """Post to Teams through the Power Automate URL in config (TEAMS_WEBHOOK_URL)."""
    import json as _j, urllib.request
    url = getattr(config, "TEAMS_WEBHOOK_URL", "")
    if not url:
        raise RuntimeError("TEAMS_WEBHOOK_URL missing in config.py")
    text = (text or "")[:3000].replace("*", "")
    if getattr(config, "TEAMS_PAYLOAD", "simple") == "simple":
        payload = {"to": to or "", "subject": subject, "text": text}
    else:
        payload = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
            "body": [{"type": "TextBlock", "text": subject, "weight": "Bolder", "wrap": True},
                     {"type": "TextBlock", "text": text.replace(chr(10), chr(10) * 2), "wrap": True}]}}]}
    rq = urllib.request.Request(url, data=_j.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    urllib.request.urlopen(rq, timeout=20).read()


def _graph_cert():
    k, c = getattr(config, "GRAPH_CERT_KEY", ""), getattr(config, "GRAPH_CERT_FILE", "")
    return bool(k and c and os.path.exists(k) and os.path.exists(c))


def _graph_configured():
    return bool(getattr(config, "GRAPH_TENANT_ID", "") and getattr(config, "GRAPH_CLIENT_ID", "")
                and (getattr(config, "GRAPH_CLIENT_SECRET", "") or _graph_cert()))


def _graph_token():
    import json as _j, urllib.request, urllib.parse, base64, time, uuid
    url = "https://login.microsoftonline.com/%s/oauth2/v2.0/token" % config.GRAPH_TENANT_ID
    f = {"client_id": config.GRAPH_CLIENT_ID, "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"}
    if getattr(config, "GRAPH_CLIENT_SECRET", ""):
        f["client_secret"] = config.GRAPH_CLIENT_SECRET
    else:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        cert = x509.load_der_x509_certificate(open(config.GRAPH_CERT_FILE, "rb").read())
        key = serialization.load_pem_private_key(open(config.GRAPH_CERT_KEY, "rb").read(), None)
        now = int(time.time())
        h = b64(_j.dumps({"alg": "RS256", "typ": "JWT", "x5t": b64(cert.fingerprint(hashes.SHA1()))}).encode())
        c = b64(_j.dumps({"aud": url, "iss": config.GRAPH_CLIENT_ID, "sub": config.GRAPH_CLIENT_ID, "jti": str(uuid.uuid4()),
                          "nbf": now, "exp": now + 600}).encode())
        sig = key.sign((h + "." + c).encode(), padding.PKCS1v15(), hashes.SHA256())
        f["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        f["client_assertion"] = h + "." + c + "." + b64(sig)
    try:
        return _j.loads(urllib.request.urlopen(urllib.request.Request(url, data=urllib.parse.urlencode(f).encode()), timeout=30).read())["access_token"]
    except urllib.error.HTTPError as e:
        raise RuntimeError("Graph token %s: %s" % (e.code, e.read()[:200].decode("utf-8", "ignore")))


def _mail_ready():
    if _graph_configured():
        return bool(getattr(config, "SMTP_USER", "") or getattr(config, "SMTP_FROM", ""))
    return bool(getattr(config, "SMTP_USER", "") and getattr(config, "SMTP_PASS", ""))


import threading as _thr
_CTX = _thr.local()


def _log_mail(to, subject, ok, err="", body_text=""):
    """Every mail / Teams relay message the app sends is written here (for the Alerts report)."""
    try:
        ch, who, subj = "mail", to, subject or ""
        if subj.startswith("[TEAMS]"):
            ch = "teams"
            rest = subj[7:].strip()
            who, _, subj = rest.partition("|")
            who, subj = who.strip(), subj.strip()
        con = sqlite3.connect(os.path.join(BASE, "gc_app.db"), timeout=30)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS mail_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, source TEXT, channel TEXT, to_addr TEXT, subject TEXT, ok INTEGER, error TEXT)")
            have_c = {r[1] for r in con.execute("PRAGMA table_info(mail_log)")}
            for c_ in ("by_user", "gc_no", "body"):
                if c_ not in have_c:
                    con.execute("ALTER TABLE mail_log ADD COLUMN %s TEXT DEFAULT ''" % c_)
            auto = getattr(_CTX, "auto", False)
            body_ = getattr(_CTX, "body", "") or ("" if str(body_text or "").startswith("CARD<<<") else str(body_text or ""))
            con.execute("INSERT INTO mail_log(at,source,channel,to_addr,subject,ok,error,by_user,gc_no,body) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), "auto" if auto else "manual", ch,
                         (who or "")[:120], subj[:150], 1 if ok else 0, scrub(err or "")[:200],
                         "Auto alert" if auto else (getattr(_CTX, "by", "") or ""), (getattr(_CTX, "gc", "") or "")[:300], body_[:700]))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def _send_mail(to, subject, text, html=None):
    try:
        _send_mail_raw(to, subject, text, html)
    except Exception as e:
        _log_mail(to, subject, False, str(e), text)
        raise
    _log_mail(to, subject, True, "", text)


def _send_mail_raw(to, subject, text, html=None):
    """Send through Microsoft Graph if configured, otherwise plain SMTP."""
    import smtplib, ssl, json as _j, urllib.request, urllib.parse
    sender = getattr(config, "SMTP_FROM", "") or getattr(config, "SMTP_USER", "")
    if _graph_configured():
        tok = _graph_token()
        body = {"message": {"subject": subject[:200], "body": {"contentType": "HTML" if html else "Text", "content": html or text},
                            "toRecipients": [{"emailAddress": {"address": to}}]}, "saveToSentItems": False}
        rq = urllib.request.Request("https://graph.microsoft.com/v1.0/users/%s/sendMail" % urllib.parse.quote(sender),
                                    data=_j.dumps(body).encode(), headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        try:
            urllib.request.urlopen(rq, timeout=30).read()
        except urllib.error.HTTPError as e:
            raise RuntimeError("Graph %s: %s" % (e.code, e.read()[:150].decode("utf-8", "ignore")))
        return
    from email.message import EmailMessage
    m = EmailMessage()
    m["Subject"] = subject[:200]
    m["From"] = sender
    m["To"] = to
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    with smtplib.SMTP(getattr(config, "SMTP_HOST", ""), int(getattr(config, "SMTP_PORT", 587)), timeout=30) as sm:
        sm.starttls(context=ssl.create_default_context())
        sm.login(config.SMTP_USER, config.SMTP_PASS)
        sm.send_message(m)


def _parse_msg(title, text, link=""):
    """Split a follow-up message (built by the app, possibly edited by the user) into facts / what-to-do / notes / link."""
    import re as _re
    facts, todo, notes, url = [], "", [], link or ""
    first = True
    for raw in (text or "").splitlines():
        ln = raw.strip()
        if not ln:
            continue
        m_url = _re.search(r"https?://\S+", ln)
        if m_url:
            url = url or m_url.group(0)
            rest = ln.replace(m_url.group(0), "").strip(" :-")
            if rest and rest.lower() not in ("intutrack link", "link", "tracking link"):
                notes.append(rest)
            continue
        low = ln.lower()
        if low.endswith("link:") or low in ("thank you.", "thank you", "thanks"):
            continue
        if first and (low.startswith("action needed") or low.startswith("follow-up") or low.startswith("follow up")):
            first = False
            if (title or "").lower().find(ln.split(":", 1)[-1].strip().lower()[:25]) < 0:
                notes.append(ln)           # headline differs from the title: keep it
            continue
        first = False
        m = _re.match(r"^([A-Za-z][A-Za-z /()._-]{0,24}):\s*(.+)$", ln)
        if m and m.group(1).strip().lower() in ("what to do", "action", "request"):
            todo = m.group(2).strip()
        elif m:
            facts.append((m.group(1).strip(), m.group(2).strip()))
        elif todo:
            todo += " " + ln
        else:
            notes.append(ln)
    return {"facts": facts, "todo": todo, "notes": notes, "url": url}


def _gc_mail_html(title, text, link="", by=""):
    """Branded HTML e-mail (inline CSS only, so Outlook / Gmail / phones show it the same way)."""
    import html as _h
    p = _parse_msg(title, text, link)
    e = lambda v: _h.escape(str(v or ""))
    BR, TINT = "#8B1E2B", "#fbf1f2"
    rows = ""
    for i, (k, v) in enumerate(p["facts"]):
        bg = "#ffffff" if i % 2 == 0 else "#faf7f7"
        val = "<b>%s</b>" % e(v) if k.lower() in ("gc no", "gc", "vehicle") else e(v)
        rows += ('<tr><td style="padding:9px 14px;background:%s;color:#6b6b6b;font-size:13px;width:34%%;border-bottom:1px solid #eee4e4">%s</td>'
                 '<td style="padding:9px 14px;background:%s;color:#222;font-size:14px;border-bottom:1px solid #eee4e4">%s</td></tr>') % (bg, e(k), bg, val)
    facts_tbl = '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin-top:14px;border:1px solid #eee4e4;border-radius:10px">%s</table>' % rows if rows else ""
    todo = ('<div style="margin-top:16px;padding:13px 15px;background:%s;border-left:4px solid %s;border-radius:6px;color:#222;font-size:14px;line-height:1.5">'
            '<div style="font-size:11px;letter-spacing:1px;font-weight:700;color:%s;margin-bottom:4px">WHAT TO DO</div>%s</div>') % (TINT, BR, BR, e(p["todo"])) if p["todo"] else ""
    notes = "".join('<p style="margin:12px 0 0;color:#333;font-size:14px;line-height:1.5">%s</p>' % e(n) for n in p["notes"])
    btn = ('<div style="margin-top:20px"><a href="%s" style="display:inline-block;background:%s;color:#ffffff;text-decoration:none;font-weight:600;'
           'font-size:14px;padding:12px 22px;border-radius:999px">Open live tracking in IntuTrack</a></div>') % (e(p["url"]), BR) if p["url"] else ""
    foot = ('<div style="margin-top:22px;padding-top:12px;border-top:1px solid #eee4e4;color:#8a8a8a;font-size:12px">%sP.B.L. Transport Corporation Pvt Ltd &middot; GC Follow-up</div>'
            % (("Sent by <b>%s</b> &middot; " % e(by)) if by else ""))
    return ('<!doctype html><html><body style="margin:0;padding:18px 10px;background:#f4f1f1;font-family:Segoe UI,Poppins,Arial,sans-serif">'
            '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr><td align="center">'
            '<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%%;background:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px rgba(60,20,26,.12)">'
            '<tr><td style="background:%s;padding:16px 22px;color:#ffffff"><div style="font-size:12px;letter-spacing:1.5px;font-weight:600;opacity:.85">P.B.L TRANSPORT &nbsp;|&nbsp; GC FOLLOW-UP</div>'
            '<div style="font-size:19px;font-weight:700;margin-top:6px;line-height:1.3">%s</div></td></tr>'
            '<tr><td style="padding:6px 22px 22px">%s%s%s%s%s</td></tr></table></td></tr></table></body></html>'
            ) % (BR, e(title), facts_tbl, todo, notes, btn, foot)


def _teams_text_card(title, text, link="", by=""):
    """Adaptive Card for a follow-up message: header, facts, what-to-do box and a button instead of a long link."""
    import json as _j, base64
    p = _parse_msg(title, text, link)
    body = [{"type": "Container", "style": "attention", "bleed": True, "items": [
        {"type": "TextBlock", "text": "P.B.L TRANSPORT  |  GC FOLLOW-UP", "size": "Small", "weight": "Bolder", "isSubtle": True},
        {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "wrap": True}]}]
    if p["facts"]:
        gcv = next((v for k, v in p["facts"] if k.lower() in ("gc no", "gc")), "")
        veh = next((v for k, v in p["facts"] if k.lower() == "vehicle"), "")
        items = []
        if gcv or veh:
            items.append({"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "stretch", "items": [{"type": "TextBlock", "text": ("GC " + gcv) if gcv else "-", "weight": "Bolder", "size": "Large", "color": "Accent"}]},
                {"type": "Column", "width": "auto", "items": [{"type": "TextBlock", "text": veh or "-", "weight": "Bolder", "size": "Medium"}]}]})
        rest = [{"title": k, "value": v} for k, v in p["facts"] if k.lower() not in ("gc no", "gc", "vehicle")]
        if rest:
            items.append({"type": "FactSet", "facts": rest, "spacing": "Small"})
        body.append({"type": "Container", "style": "emphasis", "spacing": "Medium", "items": items})
    if p["todo"]:
        body.append({"type": "Container", "style": "warning", "spacing": "Medium", "items": [
            {"type": "TextBlock", "text": "WHAT TO DO", "size": "Small", "weight": "Bolder"},
            {"type": "TextBlock", "text": p["todo"], "wrap": True, "spacing": "Small"}]})
    for n in p["notes"]:
        body.append({"type": "TextBlock", "text": n, "wrap": True, "spacing": "Small"})
    if not p["facts"] and not p["todo"] and not p["notes"]:
        body.append({"type": "TextBlock", "text": text, "wrap": True})
    if by:
        body.append({"type": "TextBlock", "text": "Sent by " + by, "isSubtle": True, "size": "Small", "spacing": "Medium"})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4", "body": body}
    if p["url"]:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open live tracking in IntuTrack", "url": p["url"], "style": "positive"}]
    return "CARD<<<" + base64.b64encode(_j.dumps(card).encode("utf-8")).decode() + ">>>"


def _teams_card(rows, title, todo=""):
    """Adaptive Card JSON (as base64 text) listing GCs; the Power Automate flow decodes it and posts it in Teams."""
    import json as _j, base64
    items = [{"type": "Container", "style": "attention", "bleed": True, "items": [
        {"type": "TextBlock", "text": "P.B.L TRANSPORT  |  GC FOLLOW-UP", "size": "Small", "weight": "Bolder", "isSubtle": True},
        {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": "%d GC(s) need action" % len(rows), "spacing": "None", "isSubtle": True}]}]
    if todo:
        items.append({"type": "Container", "style": "warning", "spacing": "Medium", "items": [
            {"type": "TextBlock", "text": "WHAT TO DO", "size": "Small", "weight": "Bolder"},
            {"type": "TextBlock", "text": todo, "wrap": True, "spacing": "Small"}]})
    for r in rows[:12]:
        c = {"type": "Container", "style": "emphasis", "spacing": "Medium", "items": [
            {"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "stretch", "items": [{"type": "TextBlock", "text": "GC " + str(r["gc_no"]), "weight": "Bolder", "size": "Medium", "color": "Accent"}]},
                {"type": "Column", "width": "auto", "items": [{"type": "TextBlock", "text": str(r["vehicle_no"] or "-"), "weight": "Bolder"}]}]},
            {"type": "FactSet", "facts": [
                {"title": "Customer", "value": str(r["party"] or "-")},
                {"title": "Route", "value": "%s to %s" % (r["from_city"] or "-", r["to_city"] or "-")},
                {"title": "Driver", "value": ("%s  %s" % (r["driver_name"] or "-", r["driver_phone"] or "")).strip()},
                {"title": "Unloaded", "value": str(r["unloaded_on"] or "-")}]}]}
        acts = []
        if r["tracking_link"]:
            acts.append({"type": "Action.OpenUrl", "title": "Open live tracking in IntuTrack", "url": r["tracking_link"], "style": "positive"})
        if acts:
            c["items"].append({"type": "ActionSet", "actions": acts})
        items.append(c)
    if len(rows) > 12:
        items.append({"type": "TextBlock", "text": "+ %d more GC(s). Open the GC Follow-up app for the full list." % (len(rows) - 12), "isSubtle": True, "wrap": True})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4", "body": items}
    return "CARD<<<" + base64.b64encode(_j.dumps(card).encode("utf-8")).decode() + ">>>"


def _gc_list_mail_html(rows, title, todo=""):
    """Branded HTML e-mail listing several GCs (same look as the single follow-up mail)."""
    import html as _h
    e = lambda v: _h.escape(str(v if v not in (None, "") else "-"))
    BR, TINT = "#8B1E2B", "#fbf1f2"
    cards = ""
    for r in rows[:30]:
        facts = [("Customer", r.get("party")), ("Route", "%s to %s" % (r.get("from_city") or "-", r.get("to_city") or "-")),
                 ("Driver", ("%s %s" % (r.get("driver_name") or "-", r.get("driver_phone") or "")).strip()),
                 ("Unloaded On (Plum)", r.get("unloaded_on"))]
        trs = "".join(('<tr><td style="padding:7px 12px;background:%s;color:#6b6b6b;font-size:13px;width:34%%;border-bottom:1px solid #eee4e4">%s</td>'
                       '<td style="padding:7px 12px;background:%s;color:#222;font-size:14px;border-bottom:1px solid #eee4e4">%s</td></tr>')
                      % ("#ffffff" if i % 2 == 0 else "#faf7f7", e(k), "#ffffff" if i % 2 == 0 else "#faf7f7", e(v)) for i, (k, v) in enumerate(facts))
        btn = ('<div style="margin-top:12px"><a href="%s" style="display:inline-block;background:%s;color:#ffffff;text-decoration:none;font-weight:600;'
               'font-size:13px;padding:9px 18px;border-radius:999px">Open live tracking in IntuTrack</a></div>') % (_h.escape(r["tracking_link"], quote=True), BR) if r.get("tracking_link") else ""
        cards += ('<div style="margin-top:16px;border:1px solid #eee4e4;border-radius:12px;padding:12px 14px">'
                  '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>'
                  '<td style="font-size:17px;font-weight:700;color:%s">GC %s</td><td align="right" style="font-size:14px;font-weight:700;color:#222">%s</td></tr></table>'
                  '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin-top:8px;border:1px solid #eee4e4">%s</table>%s</div>'
                  ) % (BR, e(r.get("gc_no")), e(r.get("vehicle_no")), trs, btn)
    more = ('<p style="margin:14px 0 0;color:#6b6b6b;font-size:13px">+ %d more GC(s). Open the GC Follow-up app for the full list.</p>' % (len(rows) - 30)) if len(rows) > 30 else ""
    todo_box = ('<div style="margin-top:16px;padding:13px 15px;background:%s;border-left:4px solid %s;border-radius:6px;color:#222;font-size:14px;line-height:1.5">'
                '<div style="font-size:11px;letter-spacing:1px;font-weight:700;color:%s;margin-bottom:4px">WHAT TO DO</div>%s</div>') % (TINT, BR, BR, e(todo)) if todo else ""
    return ('<!doctype html><html><body style="margin:0;padding:18px 10px;background:#f4f1f1;font-family:Segoe UI,Poppins,Arial,sans-serif">'
            '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr><td align="center">'
            '<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%%;background:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 2px 10px rgba(60,20,26,.12)">'
            '<tr><td style="background:%s;padding:16px 22px;color:#ffffff"><div style="font-size:12px;letter-spacing:1.5px;font-weight:600;opacity:.85">P.B.L TRANSPORT &nbsp;|&nbsp; GC FOLLOW-UP</div>'
            '<div style="font-size:19px;font-weight:700;margin-top:6px;line-height:1.3">%s</div>'
            '<div style="font-size:13px;margin-top:3px;opacity:.9">%d GC(s) need action</div></td></tr>'
            '<tr><td style="padding:2px 22px 22px">%s%s%s'
            '<div style="margin-top:22px;padding-top:12px;border-top:1px solid #eee4e4;color:#8a8a8a;font-size:12px">P.B.L. Transport Corporation Pvt Ltd &middot; GC Follow-up (automatic alert)</div>'
            '</td></tr></table></td></tr></table></body></html>') % (BR, e(title), len(rows), todo_box, cards, more)


def auto_alert():
    """Every few hours: mail each Backend Executive the GCs that are unloaded in Plum but whose IntuTrack trip is still running."""
    if not getattr(config, "ALERT_ON", False) or not (_mail_ready() or getattr(config, "TEAMS_WEBHOOK_URL", "")):
        return
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS alert_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, n INTEGER, sent TEXT)")
        last = con.execute("SELECT at FROM alert_log WHERE kind='unl_not_ended' ORDER BY id DESC LIMIT 1").fetchone()
        gap = float(getattr(config, "ALERT_EVERY_HOURS", 3)) * 3600 - 600
        if last and (datetime.now() - datetime.fromisoformat(last["at"])).total_seconds() < gap:
            return
        bad = ("", "0", "00-00-0000", "0000-00-00")
        rows = [dict(r) for r in con.execute(
            "SELECT gc_no, vehicle_no, party, from_city, to_city, driver_name, driver_phone, unloaded_on, tracking_link, backend_exec, gc_status, oper_incharge "
            "FROM gc_pending WHERE status!='Cleared' AND intu_trip_status='Reached but Not Ended'")]
        rows = [r for r in rows if (r["unloaded_on"] or "") not in bad or (r["gc_status"] or "") in ("UnLoaded", "Acknowledged", "Bal Payment")]
        if not rows:
            return
        mails = {}      # Backend Executive name -> e-mails of every active user mapped to it (the executive and the people under him)
        for u in con.execute("SELECT username, full_name, exec_names, email FROM users WHERE active!=0"):
            em = (u["email"] or "").strip()
            if em:
                for n in (u["exec_names"] or "").split("|"):
                    if n.strip():
                        mails.setdefault(n.strip().lower(), set()).add(em)
        try:       # ERP Users list fills the gaps (Team page entries win)
            for e in con.execute("SELECT user_id, entity, emp_name, email, backend FROM erp_users WHERE status='Active' AND email LIKE '%@%'"):
                for n in (e["user_id"], e["emp_name"], e["entity"]):
                    if (n or "").strip() and (n or "").strip().lower() not in mails:
                        mails[n.strip().lower()] = {e["email"].strip()}
        except Exception:
            pass

        def block(r):
            t = "GC %s | %s | %s\n%s to %s\nDriver: %s %s\nUnloaded On (Plum): %s\n" % (
                r["gc_no"], r["vehicle_no"] or "-", r["party"] or "-", r["from_city"] or "-", r["to_city"] or "-",
                r["driver_name"] or "-", r["driver_phone"] or "", r["unloaded_on"] or "-")
            return t + ("IntuTrack link: %s\n" % r["tracking_link"] if r["tracking_link"] else "")
        def hblock(r):
            import html as _h
            e = lambda v: _h.escape(str(v or "-"))
            L = ('<td width="32%%" bgcolor="#f4f1f1" style="background:#f4f1f1;border:1px solid #cfc6c6;padding:6px"><b>%s</b></td>'
                 '<td style="border:1px solid #cfc6c6;padding:6px">%s</td>')
            rows = [("GC No", '<font color="#8B1E2B"><b>%s</b></font>' % e(r["gc_no"])), ("Vehicle", "<b>%s</b>" % e(r["vehicle_no"])),
                    ("Customer", e(r["party"])), ("Route", "%s &rarr; %s" % (e(r["from_city"]), e(r["to_city"]))),
                    ("Driver", "%s &nbsp; %s" % (e(r["driver_name"]), e(r["driver_phone"]))), ("Unloaded On (Plum)", "<b>%s</b>" % e(r["unloaded_on"]))]
            if r["tracking_link"]:
                rows.append(("IntuTrack", '<a href="%s"><b>Open IntuTrack</b></a>' % _h.escape(r["tracking_link"], quote=True)))
            return ('<table width="100%%" border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;border:2px solid #8B1E2B">'
                    + "".join("<tr>" + L % (a, b) + "</tr>" for a, b in rows) + '</table><br>')
        hhead = ('<table width="100%%" cellpadding="8" cellspacing="0"><tr><td bgcolor="#8B1E2B" style="background:#8B1E2B"><font color="#ffffff"><b>P.B.L Transport &nbsp;|&nbsp; GC Follow-up</b></font></td></tr></table>'
                 '<p><b>Unloaded in Plum, but the IntuTrack trip is still running. Please end the trip in IntuTrack.</b></p>')
        TODO_TXT = "Unloaded in Plum, but the IntuTrack trip is still running. Please end the trip in IntuTrack."
        head = TODO_TXT + "\n\n"
        ident_mail = {}     # a person's name / user id -> e-mail (to reach the Operation Incharge of each GC)
        for u in con.execute("SELECT username, full_name, erp_userid, email FROM users WHERE active!=0 AND email LIKE '%@%'"):
            for k in (u["username"], u["full_name"], u["erp_userid"]):
                if (k or "").strip():
                    ident_mail.setdefault(k.strip().lower(), set()).add(u["email"].strip())
        try:
            for e in con.execute("SELECT user_id, entity, emp_name, email FROM erp_users WHERE status='Active' AND email LIKE '%@%'"):
                for k in (e["user_id"], e["entity"], e["emp_name"]):
                    if (k or "").strip() and k.strip().lower() not in ident_mail:
                        ident_mail[k.strip().lower()] = {e["email"].strip()}
        except Exception:
            pass
        by_to = {}          # recipient -> his GCs: the Operation Incharge (main person) and the Backend Executive working for him
        for r in rows:
            tos = set(mails.get((r["backend_exec"] or "").strip().lower(), ())) | ident_mail.get((r["oper_incharge"] or "").strip().lower(), set())
            for to in tos:
                by_to.setdefault(to, []).append(r)
        sent = []
        use_mail = _mail_ready()
        use_teams = bool(getattr(config, "TEAMS_WEBHOOK_URL", ""))
        for to, lst in by_to.items():
            _CTX.gc = ", ".join(str(r["gc_no"]) for r in lst)
            if True:
                relay = getattr(config, "TEAMS_RELAY_MAIL", "")
                if relay and _mail_ready():
                    try:
                        if getattr(config, "TEAMS_CARD", False):
                            _send_mail(relay, "[TEAMS] %s | %d GC(s): end the trip in IntuTrack" % (to, len(lst)),
                                       _teams_card(lst, "End the trip in IntuTrack", TODO_TXT))
                        else:
                            _send_mail(relay, "[TEAMS] %s | %d GC(s): end the trip in IntuTrack" % (to, len(lst)),
                                       head + "\n".join(block(r) for r in lst),
                                       html=hhead + "".join(hblock(r) for r in lst))
                        sent.append("relay:" + to)
                    except Exception as e:
                        print("auto_alert relay failed:", to, str(e)[:100])
                if use_teams:
                    try:
                        _teams_post("%d GC(s): end the trip in IntuTrack" % len(lst), head + "\n".join(block(r) for r in lst), to)
                        sent.append("teams:" + to)
                    except Exception as e:
                        print("auto_alert teams failed:", to, str(e)[:100])
                if not use_mail:
                    continue
                try:
                    _send_mail(to, "%d GC(s): end the trip in IntuTrack" % len(lst), head + "\n".join(block(r) for r in lst),
                               _gc_list_mail_html(lst, "End the trip in IntuTrack", TODO_TXT))
                    sent.append(to)
                except Exception as e:
                    print("auto_alert mail failed:", to, str(e)[:100])
        full = head + "\n".join(block(r) for r in rows)
        if use_teams:
            try:
                _teams_post("%d GC(s) unloaded in Plum, IntuTrack trip not ended" % len(rows), full, "")
                sent.append("teams:channel")
            except Exception as e:
                print("auto_alert teams summary failed:", str(e)[:100])
        for to in [getattr(config, "TEAMS_CHANNEL_EMAIL", ""), getattr(config, "ALERT_CC", "")]:
            if to:
                try:
                    _send_mail(to, "%d GC(s) unloaded in Plum, IntuTrack trip not ended" % len(rows), full,
                               _gc_list_mail_html(rows, "Unloaded in Plum, IntuTrack trip not ended", TODO_TXT))
                    sent.append(to)
                except Exception as e:
                    print("auto_alert summary failed:", to, str(e)[:100])
        if not sent:
            return
        con.execute("INSERT INTO alert_log(at, kind, n, sent) VALUES(?,?,?,?)",
                    (datetime.now().isoformat(timespec="seconds"), "unl_not_ended", len(rows), ",".join(sent)))
        con.commit()
    finally:
        con.close()


scheduler = BackgroundScheduler()
scheduler.add_job(run_sync, "interval", minutes=30, next_run_time=datetime.now(), id="gc_sync")
def _auto_alert_job():
    _CTX.auto = True
    try:
        auto_alert()
    finally:
        _CTX.auto = False
        _CTX.gc = ""


scheduler.add_job(_auto_alert_job, "interval", minutes=20, id="auto_alert")
scheduler.start()


def hash_pw(pw: str, salt: str = None) -> str:
    salt = salt or secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${h}"


def check_pw(pw: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    salt = stored.split("$", 1)[0]
    return secrets.compare_digest(hash_pw(pw, salt), stored)


def user_from_token(token):
    if not token:
        return None
    con = db()
    row = con.execute("SELECT username, expires_at FROM sessions WHERE token=?", (token,)).fetchone()
    con.close()
    if not row or row["expires_at"] < datetime.now().isoformat():
        return None
    return row["username"]


# The pages are small and change with every update: make browsers re-check them on every visit
# (a cheap "not modified" answer when nothing changed), so staff always get the newest version without Ctrl+F5.
_NOCACHE = {"Cache-Control": "no-cache"}


def _must_change(username):
    """True when the person still has to choose their own password (temporary password set by the admin)."""
    try:
        con = db()
        r = con.execute("SELECT must_change FROM users WHERE username=?", (username,)).fetchone()
        con.close()
        return bool(r and r["must_change"])
    except Exception:
        return False


_PW_FREE_PATHS = ("/api/me", "/api/logout")      # the only calls allowed while a password change is pending


def current_user(request: Request, session: str = Cookie(default=None)):
    user = user_from_token(session)
    if not user:
        raise HTTPException(status_code=401, detail="Login required")
    if request.url.path not in _PW_FREE_PATHS and _must_change(user):
        raise HTTPException(status_code=403, detail="PASSWORD_CHANGE_REQUIRED")
    return user


@app.get("/")
def home(session: str = Cookie(default=None)):
    u = user_from_token(session)
    if not u:
        return RedirectResponse("/login")
    if _must_change(u):
        return RedirectResponse("/login?change=1")
    return FileResponse(os.path.join(BASE, "index.html"), headers=_NOCACHE)


@app.get("/login")
def login_page():
    return FileResponse(os.path.join(BASE, "login.html"), headers=_NOCACHE)


HEALTH_MAX_AGE_MIN = 90     # the data refreshes every 30 minutes; older than this means the refresh is stuck


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    """For an external uptime monitor: answers 200 when the app, its database and the data refresh are all healthy.
    Opens without a login and reveals nothing but ok / not ok."""
    try:
        con = db()
        con.execute("SELECT 1").fetchone()
        con.close()
    except Exception:
        raise HTTPException(status_code=503, detail="database not reachable")
    if last_sync.get("error"):          # the last refresh failed (ERP down, or the ERP changed its report layout)
        raise HTTPException(status_code=503, detail="the last data refresh failed")
    at = last_sync.get("at")
    if at:
        try:
            age = (datetime.now() - datetime.fromisoformat(at)).total_seconds() / 60
            if age > HEALTH_MAX_AGE_MIN:
                raise HTTPException(status_code=503, detail="data refresh is older than %d minutes" % HEALTH_MAX_AGE_MIN)
        except ValueError:
            pass
    return {"ok": True}


class Login(BaseModel):
    username: str
    password: str


# ---- login brute-force protection (in memory; a restart clears it) ----
LOGIN_WINDOW = 15 * 60       # seconds a wrong attempt is remembered
LOGIN_MAX_USER_IP = 5        # wrong attempts for one username from one address, then locked until the window passes
LOGIN_MAX_IP = 40            # wrong attempts from one address for any usernames (the whole office shares one address)
_login_fails = {}
_login_lock = threading.Lock()


def _login_wait(ukey, ip):
    """Seconds the caller must wait before trying again (0 = allowed to try)."""
    now = _time.time()
    wait = 0
    with _login_lock:
        if len(_login_fails) > 5000:
            for k in [k for k, v in _login_fails.items() if not v or now - v[-1] > LOGIN_WINDOW]:
                del _login_fails[k]
        for k, limit in ((("u", ukey, ip), LOGIN_MAX_USER_IP), (("i", ip), LOGIN_MAX_IP)):
            ts = [t for t in _login_fails.get(k, []) if now - t < LOGIN_WINDOW]
            _login_fails[k] = ts
            if len(ts) >= limit:
                wait = max(wait, int(LOGIN_WINDOW - (now - ts[0])) + 1)
    return wait


def _login_failed(ukey, ip):
    now = _time.time()
    with _login_lock:
        for k in (("u", ukey, ip), ("i", ip)):
            _login_fails.setdefault(k, []).append(now)


def _login_ok(ukey, ip):
    with _login_lock:
        _login_fails.pop(("u", ukey, ip), None)


def _login_unlock(ukey=None):
    """Admin unlock: clear the wrong-attempt memory of one username (from every address), or of everyone when ukey is None."""
    with _login_lock:
        if ukey is None:
            n = len(_login_fails)
            _login_fails.clear()
            return n
        keys = [k for k in _login_fails if k[0] == "u" and k[1] == ukey]
        for k in keys:
            del _login_fails[k]
        return len(keys)


def _login_locked():
    """(set of lower-case usernames locked right now, True if a whole office address is locked)."""
    now = _time.time()
    users, ip_locked = set(), False
    with _login_lock:
        for k, v in _login_fails.items():
            n = sum(1 for t in v if now - t < LOGIN_WINDOW)
            if k[0] == "u" and n >= LOGIN_MAX_USER_IP:
                users.add(k[1])
            elif k[0] == "i" and n >= LOGIN_MAX_IP:
                ip_locked = True
    return users, ip_locked


@app.post("/api/login")
def login(data: Login, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    ukey = data.username.strip().lower()[:64]
    wait = _login_wait(ukey, ip)
    if wait:
        print("login blocked (too many wrong attempts): ip=%s for %ds" % (ip, wait))
        raise HTTPException(status_code=429, headers={"Retry-After": str(wait)},
                            detail="Too many wrong attempts. Please try again in %d minute(s)." % max(1, (wait + 59) // 60))
    con = db()
    row = con.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (data.username.strip(),)).fetchone()
    if not row or not check_pw(data.password, row["password_hash"]):
        con.close()
        _login_failed(ukey, ip)
        raise HTTPException(status_code=401, detail="Wrong username or password")
    if row["active"] == 0:
        con.close()
        raise HTTPException(status_code=403, detail="This login is inactive. Please contact the admin.")
    token = secrets.token_urlsafe(32)
    exp = (datetime.now() + timedelta(days=SESSION_DAYS)).isoformat()
    con.execute("INSERT INTO sessions VALUES(?,?,?)", (token, row["username"], exp))
    con.execute("DELETE FROM sessions WHERE expires_at < ?", (datetime.now().isoformat(),))
    con.commit()
    con.close()
    _login_ok(ukey, ip)
    response.set_cookie("session", token, httponly=True, samesite="lax",
                        secure=(request.url.scheme == "https"),     # https on the live site; plain http still works on localhost for testing
                        max_age=SESSION_DAYS * 24 * 3600)
    return {"ok": True, "name": row["full_name"] or row["username"], "must_change": bool(row["must_change"])}


class ChangePw(BaseModel):
    current: str
    new: str


_WEAK_PW = {"password", "password1", "password123", "12345678", "123456789", "1234567890", "qwerty123", "qwertyui",
            "admin123", "welcome1", "welcome123", "india123", "pbl12345", "pbltransport", "abcd1234", "11111111"}


def _pw_problem(pw, username):
    """Return a message when the new password is not acceptable, else an empty string."""
    if len(pw) < 8:
        return "New password must be at least 8 characters"
    if len(pw) > 128:
        return "New password is too long"
    if pw.lower() == (username or "").lower():
        return "New password cannot be the same as your username"
    if len(set(pw)) < 4 or pw.lower() in _WEAK_PW:
        return "That password is too easy to guess. Please choose a different one"
    return ""


@app.post("/api/me/password")
def change_password(d: ChangePw, request: Request, session: str = Cookie(default=None)):
    """A person changes their own password (also the forced change after an admin-set temporary password)."""
    user = user_from_token(session)
    if not user:
        raise HTTPException(status_code=401, detail="Login required")
    ip = request.client.host if request.client else "?"
    ukey = "pw:" + user.lower()
    wait = _login_wait(ukey, ip)            # same brute-force limit as the login page
    if wait:
        raise HTTPException(status_code=429, headers={"Retry-After": str(wait)},
                            detail="Too many wrong attempts. Please try again in %d minute(s)." % max(1, (wait + 59) // 60))
    con = db()
    row = con.execute("SELECT password_hash, active FROM users WHERE username=?", (user,)).fetchone()
    if not row or row["active"] == 0:
        con.close()
        raise HTTPException(status_code=401, detail="Login required")
    if not check_pw(d.current, row["password_hash"]):
        con.close()
        _login_failed(ukey, ip)
        raise HTTPException(status_code=401, detail="Your current password is wrong")
    problem = _pw_problem(d.new, user)
    if not problem and d.new == d.current:
        problem = "New password must be different from the current one"
    if problem:
        con.close()
        raise HTTPException(status_code=400, detail=problem)
    con.execute("UPDATE users SET password_hash=?, must_change=0 WHERE username=?", (hash_pw(d.new), user))
    con.execute("DELETE FROM sessions WHERE username=? AND token!=?", (user, session))     # other devices must log in again
    con.commit()
    con.close()
    _login_ok(ukey, ip)
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response, session: str = Cookie(default=None)):
    con = db()
    con.execute("DELETE FROM sessions WHERE token=?", (session,))
    con.commit()
    con.close()
    response.delete_cookie("session")
    return {"ok": True}


UNASSIGNED = "(Unassigned)"
BILL_PENDING = ("Bill Pending", "Bill Not Posted")
BILL_ALL = BILL_PENDING + ("Bill Completed",)
# field groups hidden from people who do not have the matching access
F_BILL = ["bill_value", "freight_amt", "sjv_no", "invoice_no", "invoice_date", "bill_state", "ack_received"]
F_TRACK = ["tracking_link", "intu_last_ping", "intu_location", "intu_dist_km", "intu_eta", "intu_sim",
           "intu_operator", "intu_reached_at", "intu_lat", "intu_lon"]
F_TRACK_OR_EWAY = ["intu_end_time", "intu_ended_by", "intu_trip_status"]
F_EWAY = ["ewb_no", "ewb_date", "ewb_upto", "intu_ewb_upto", "intu_ewb_ext", "intu_ewb_list", "ewb_nonic"]


# Menu sections on the left of the main page (key, label). "inactive" (Inactive Employees) is admin-only and not listed here.
SECTIONS = [("plum", "Status as per Plumbee"), ("ownload", "Bill Pending: PBL own loads vs other customers"),
            ("docs", "Documents from Drivers"), ("billing", "Billing Status"), ("lr", "LR Follow Up Status"),
            ("nextfu", "Next Follow-up Date"), ("created", "GCs Created: Incharge Wise"),
            ("ewbexp", "E-way Bill Expiry (in-transit trips)"), ("ewbrev", "E-way Bill Review (ERP vs IntuTrack)"),
            ("ewbna", "E-way Bills not assigned to PBL"), ("ewbportal", "E-way Bill Portal (Webtel / NIC)"),
            ("intu", "Status as per IntuTrack (SIM online / offline)"), ("reached", "Reached in IntuTrack, trip not ended")]
SEC_KEYS = [k for k, _ in SECTIONS]
SEC_GROUP = {"ownload": "bill", "billing": "bill", "ewbexp": "ewb", "ewbrev": "ewb", "ewbna": "ewb", "ewbportal": "ewb",
             "intu": "trk", "reached": "trk"}


def effective_sections(stored, admin, pb, pt, pe):
    """Sections this person sees: the ticked ones (NULL = all), and never a group whose data right is off."""
    if admin:
        return list(SEC_KEYS)
    keys = SEC_KEYS if stored is None else [k for k in stored.split("|") if k in SEC_KEYS]
    ok = {"bill": pb != "none", "ewb": bool(pe), "trk": bool(pt)}
    return [k for k in SEC_KEYS if k in keys and ok.get(SEC_GROUP.get(k), True)]


def user_info(username):
    con = db()
    row = con.execute("SELECT username, full_name, role, exec_names, view_all, perm_billing, perm_tracking, perm_eway, perm_ewb_extend, active, erp_userid, sections "
                      "FROM users WHERE username=?", (username,)).fetchone()
    con.close()
    if not row or row["active"] == 0:
        raise HTTPException(401, "Login required")
    names = [x.strip() for x in (row["exec_names"] or "").split("|") if x.strip()]
    admin = (row["role"] or "exec") == "admin"
    pb = row["perm_billing"] if row["perm_billing"] in ("none", "pending", "all") else "all"
    pt = bool(row["perm_tracking"] if row["perm_tracking"] is not None else 1)
    pe = bool(row["perm_eway"] if row["perm_eway"] is not None else 1)
    return {"username": row["username"], "name": row["full_name"] or row["username"],
            "role": "admin" if admin else "exec", "exec_names": names, "view_all": bool(row["view_all"]),
            "perm_billing": "all" if admin else pb,
            "perm_tracking": True if admin else pt,
            "perm_eway": True if admin else pe,
            "perm_ewb_extend": True if admin else bool(row["perm_ewb_extend"]),
            "sections": effective_sections(row["sections"], admin, pb, pt, pe),
            "idents": sorted({x.strip().lower() for x in (row["username"], row["full_name"], row["erp_userid"]) if (x or "").strip()})}


def admin_user(user: str = Depends(current_user)):
    info = user_info(user)
    if info["role"] != "admin":
        raise HTTPException(403, "Admin only")
    return info


def exec_filter(info, scope=""):
    """SQL fragment + params limiting GCs to what this user may follow:
    (a) the mapped Backend Executives, and (b) the stages their access profile covers
    (billing pending / all billing / tracking + e-way stages). Admins see everything."""
    if info["role"] == "admin":
        return "", []
    frag, params = "", []
    if not (scope == "all" and info["view_all"]):
        names = [n.lower() for n in info["exec_names"] if n != UNASSIGNED]
        parts = []
        idents = info.get("idents") or []
        if idents:        # the Operation Incharge is the main person of a GC: he always sees his own GCs
            parts.append("lower(trim(g.oper_incharge)) IN (%s)" % ",".join("?" * len(idents)))
            params += idents
        if names:
            parts.append("lower(g.backend_exec) IN (%s)" % ",".join("?" * len(names)))
            params += names
        if UNASSIGNED in info["exec_names"]:
            parts.append("COALESCE(g.backend_exec,'')=''")
        frag = " AND (" + " OR ".join(parts) + ")" if parts else " AND 0"
        if not parts:
            return frag, []
    stage, sp = [], []
    if info["perm_billing"] == "pending":
        stage.append("g.trip_status IN (%s)" % ",".join("?" * len(BILL_PENDING)))
        sp += list(BILL_PENDING)
    elif info["perm_billing"] == "all":
        stage.append("g.trip_status IN (%s)" % ",".join("?" * len(BILL_ALL)))
        sp += list(BILL_ALL)
    if info["perm_tracking"] or info["perm_eway"]:
        stage.append("COALESCE(g.trip_status,'') NOT IN (%s)" % ",".join("?" * len(BILL_ALL)))
        sp += list(BILL_ALL)
    if not stage:
        return " AND 0", []
    return frag + " AND (" + " OR ".join(stage) + ")", params + sp


def strip_fields(row, info):
    """Remove what the user's access profile does not cover (enforced on the server, not just hidden)."""
    if info["role"] == "admin":
        return row
    drop = []
    if info["perm_billing"] == "none":
        drop += F_BILL
    if not info["perm_tracking"]:
        drop += F_TRACK
    if not (info["perm_tracking"] or info["perm_eway"]):
        drop += F_TRACK_OR_EWAY
    if not info["perm_eway"]:
        drop += F_EWAY
    for k in drop:
        if k in row:
            row[k] = ""
    return row


def check_gc_access(info, gc_no):
    frag, params = exec_filter(info, "all")      # view-all users may follow up any GC
    if not frag:
        return
    con = db()
    ok = con.execute("SELECT 1 FROM gc_pending g WHERE g.gc_no=?" + frag, [gc_no] + params).fetchone()
    con.close()
    if not ok:
        raise HTTPException(403, "This GC is not assigned to you")


@app.get("/api/me")
def me(user: str = Depends(current_user)):
    return user_info(user)


@app.get("/team")
def team_page(session: str = Cookie(default=None)):
    u = user_from_token(session)
    if not u:
        return RedirectResponse("/login")
    if _must_change(u):
        return RedirectResponse("/login?change=1")
    if user_info(u)["role"] != "admin":
        return RedirectResponse("/")
    return FileResponse(os.path.join(BASE, "team.html"), headers=_NOCACHE)


@app.get("/api/team")
def team_list(admin: dict = Depends(admin_user)):
    con = db()
    users = []
    locked_users, ip_locked = _login_locked()
    for r in con.execute("SELECT username, full_name, role, exec_names, view_all, perm_billing, perm_tracking, perm_eway, perm_ewb_extend, active, erp_userid, email, intu_login, mobile, sales_names, must_change, sections FROM users ORDER BY username"):
        _pb = r["perm_billing"] if r["perm_billing"] in ("none", "pending", "all") else "all"
        _pt = bool(r["perm_tracking"] if r["perm_tracking"] is not None else 1)
        _pe = bool(r["perm_eway"] if r["perm_eway"] is not None else 1)
        users.append({"username": r["username"], "locked": r["username"].strip().lower()[:64] in locked_users, "sections": effective_sections(r["sections"], (r["role"] or "exec") == "admin", _pb, _pt, _pe),
                      "full_name": r["full_name"] or "", "erp_userid": r["erp_userid"] or "", "email": r["email"] or "", "intu_login": r["intu_login"] or "", "mobile": r["mobile"] or "", "role": r["role"] or "exec",
                      "exec_names": [x for x in (r["exec_names"] or "").split("|") if x],
                      "sales_names": [x for x in (r["sales_names"] or "").split("|") if x],
                      "view_all": bool(r["view_all"]),
                      "perm_billing": r["perm_billing"] if r["perm_billing"] in ("none", "pending", "all") else "all",
                      "perm_tracking": bool(r["perm_tracking"] if r["perm_tracking"] is not None else 1),
                      "perm_eway": bool(r["perm_eway"] if r["perm_eway"] is not None else 1), "perm_ewb_extend": bool(r["perm_ewb_extend"]), "active": r["active"] != 0,
                      "must_change": bool(r["must_change"])})
    cnt = {}
    for r in con.execute("SELECT backend_exec AS n, SUM(trip_status!='Bill Completed') AS o, COUNT(*) AS c FROM gc_pending "
                         "WHERE status!='Cleared' GROUP BY backend_exec"):
        k = (r["n"] or "").strip()
        name, o, c = cnt.get(k.lower(), (k or UNASSIGNED, 0, 0))
        cnt[k.lower()] = (name, o + (r["o"] or 0), c + r["c"])
    sales = [{"name": r["n"], "gcs": r["c"]} for r in con.execute(
        "SELECT TRIM(sales_person) AS n, COUNT(*) AS c FROM gc_pending WHERE TRIM(COALESCE(sales_person,'')) NOT IN ('','NONE') "
        "GROUP BY TRIM(sales_person) ORDER BY c DESC")]
    con.close()
    execs = sorted(({"name": v[0], "open_gcs": v[1], "all_gcs": v[2]} for v in cnt.values()), key=lambda x: -x["open_gcs"])
    return {"users": users, "execs": execs, "sales": sales, "ip_locked": ip_locked}


class Unlock(BaseModel):
    username: Optional[str] = None      # empty = unlock everyone


@app.post("/api/team/unlock")
def team_unlock(d: Unlock, admin: dict = Depends(admin_user)):
    """Admin: let a person who was locked out by wrong passwords try again right now."""
    who = (d.username or "").strip().lower()[:64]
    n = _login_unlock(who or None)
    print("login unlock by %s for %s" % (admin["username"], who or "everyone"))
    return {"ok": True, "cleared": n}


@app.get("/api/gc/{gc_no}/wa")
def gc_wa_contact(gc_no: str, user: str = Depends(current_user)):
    """Mobile number of the team member who follows this GC (matched by Backend Executive name)."""
    info = user_info(user)
    check_gc_access(info, gc_no)
    con = db()
    g = con.execute("SELECT backend_exec FROM gc_pending WHERE gc_no=?", (gc_no,)).fetchone()
    name = ((g["backend_exec"] if g else "") or "").strip().lower()
    out = {"name": "", "mobile": "", "email": ""}
    if name:
        for r in con.execute("SELECT username, full_name, exec_names, mobile, email FROM users"):
            if name in [x.strip().lower() for x in (r["exec_names"] or "").split("|") if x] and ((r["mobile"] or "").strip() or (r["email"] or "").strip()):
                out = {"name": r["full_name"] or r["username"], "mobile": (r["mobile"] or "").strip(), "email": (r["email"] or "").strip()}
                break
    con.close()
    return out


def _gc_contacts(con, gc_no, with_missing=False):
    """People/companies connected with this GC who can be messaged: team members (matched by Plum name) and external parties."""
    g = con.execute("SELECT backend_exec, oper_incharge, unload_incharge, sales_person, owner_name, owner_phone, broker_email, "
                    "cus_load_name, cus_load_mobile, cus_load_email, cus_unl_name, cus_unl_mobile, cus_unl_email FROM gc_pending WHERE gc_no=?", (gc_no,)).fetchone()
    if not g:
        return []
    dom = (getattr(config, "SMTP_USER", "") or getattr(config, "SMTP_FROM", "")).split("@")[-1].lower()
    users = [dict(u) for u in con.execute("SELECT username, full_name, exec_names, sales_names, mobile, email FROM users WHERE active!=0")]
    try:
        erp_users = [{k: (v or "").strip() for k, v in dict(r).items()} for r in con.execute(
            "SELECT user_id, entity, emp_name, mobile, email, backend FROM erp_users WHERE status='Active'")]
    except Exception:
        erp_users = []
    out, seen, seen_ent, have = [], set(), {}, set()

    def add(role, label, name, email, mobile, internal=None):
        email, mobile = (email or "").strip(), "".join(ch for ch in (mobile or "") if ch.isdigit())[-10:]
        if not (email or mobile):
            return
        key = (email.lower(), mobile)
        if key in seen:
            ent = seen_ent.get(key)
            if ent is not None and label not in ent["also"] and label != ent["label"]:
                ent["also"].append(label)
            have.add(role)
            return
        have.add(role)
        if internal is None:
            internal = bool(dom and email.lower().endswith("@" + dom))
        ent = {"role": role, "label": label, "name": name or "", "email": email, "mobile": mobile, "internal": internal, "also": []}
        out.append(ent)
        seen.add(key)
        seen_ent[key] = ent

    def toks(s):        # "D.RAJESH" / "RAJESH.D" -> ('D', 'RAJESH'); a "(DIRECTOR)" style suffix is ignored
        return tuple(sorted(t for t in re.split(r"[^a-z0-9]+", re.sub(r"\(.*?\)", "", (s or "").lower())) if t))

    def team(role, label, nm):
        n = (nm or "").strip().lower()
        if not n:
            return
        found = False
        mapped = "sales_names" if role == "sales_person" else "exec_names"
        hits = [u for u in users if n in [x.strip().lower() for x in (u[mapped] or "").split("|") if x.strip()]]
        if not hits:
            hits = [u for u in users if n == (u["full_name"] or "").strip().lower() or n == (u["username"] or "").strip().lower()]
        if not hits and toks(n):      # same name parts in another order, e.g. Plum "D.RAJESH" = login "RAJESH.D"
            hits = [u for u in users if toks(n) in (toks(u["full_name"]), toks(u["username"]))]
        for u in hits:                     # the executive himself and every user mapped under him
            if (u["email"] or "").strip() or (u["mobile"] or "").strip():
                found = True
            add(role, label, u["full_name"] or u["username"], u["email"], u["mobile"], True)
        if not found:       # Team page has nothing: use the ERP Users list (Active only)
            for e in erp_users:
                if n in (e["backend"].lower(), e["user_id"].lower(), e["emp_name"].lower(), e["entity"].lower()) or (
                        toks(n) and toks(n) in (toks(e["user_id"]), toks(e["entity"]), toks(e["emp_name"]))):
                    add(role, label, e["entity"] or e["user_id"], e["email"], e["mobile"], True)
                    found = True
            if not found:   # "P.RAJESH" = ERP user "RAJESH": ignore one-letter initials, only when the ERP name has none
                nt = tuple(t for t in toks(n) if len(t) > 1)
                if nt:
                    for e in erp_users:
                        for k in (e["user_id"], e["entity"], e["emp_name"]):
                            if toks(k) and toks(k) == nt:
                                add(role, label, e["entity"] or e["user_id"], e["email"], e["mobile"], True)
                                break

    team("backend_exec", "Backend Executive", g["backend_exec"])
    team("oper_incharge", "Operation Incharge", g["oper_incharge"])
    team("sales_person", "Sales Person", g["sales_person"])
    team("unload_incharge", "Unloading Incharge", g["unload_incharge"])
    add("broker", "Broker", g["owner_name"], g["broker_email"], g["owner_phone"])
    add("cus_load", "Customer (Loading)", g["cus_load_name"], g["cus_load_email"], g["cus_load_mobile"])
    add("cus_unl", "Customer (Unloading)", g["cus_unl_name"], g["cus_unl_email"], g["cus_unl_mobile"])
    if with_missing:      # every role is shown; the ones without e-mail / mobile are greyed out in the screen
        order = [("sales_person", "Sales Person", "sales_person"), ("backend_exec", "Backend Executive", "backend_exec"),
                 ("oper_incharge", "Operation Incharge", "oper_incharge"), ("unload_incharge", "Unloading Incharge", "unload_incharge"),
                 ("broker", "Broker", "owner_name"), ("cus_load", "Customer (Loading)", "cus_load_name"), ("cus_unl", "Customer (Unloading)", "cus_unl_name")]
        for role, label, col in order:
            if role not in have:
                out.append({"role": role, "label": label, "name": (g[col] or "").strip(), "email": "", "mobile": "", "internal": False, "also": [], "missing": True})
        rank = {r: i for i, (r, _, _) in enumerate(order)}
        out.sort(key=lambda c: rank.get(c["role"], 99))
    return out


@app.get("/api/gc/{gc_no}/contacts")
def gc_contacts(gc_no: str, user: str = Depends(current_user)):
    info = user_info(user)
    check_gc_access(info, gc_no)
    con = db()
    try:
        return _gc_contacts(con, gc_no, True)
    finally:
        con.close()


def _notify_target(gc_no, role):
    con = db()
    try:
        for c in _gc_contacts(con, gc_no):
            if c["role"] == (role or "backend_exec"):
                return c
    finally:
        con.close()
    return {}


class NotifyBody(BaseModel):
    channel: str
    subject: str = ""
    text: str = ""
    link: str = ""
    by: str = ""
    role: str = "backend_exec"
    extra: list = []
    skip_primary: bool = False


INACT_STAGES = [("phy", "Physical Ack Pending", ("Physical Ack Pending",)),
                ("trn", "In-Transit", ("In-Transit",)),
                ("lr", "LR Not Booked", ("LR yet to be Booked",)),
                ("soft", "Waiting for Ack Soft Copy", ("Waiting for Ack Soft Copy",)),
                ("unl", "Waiting for Unloading", ("Waiting for Unloading",)),
                ("bill", "Billing stage (Bill Pending / Not Posted)", ("Bill Pending", "Bill Not Posted"))]


def _inactive_gcs(con):
    """Open GCs (bill not completed) whose ORIGINAL Operation Incharge is no longer Active in Plum, grouped by that person."""
    import re as _re
    st = {}
    for e in con.execute("SELECT user_id, entity, emp_name, status FROM erp_users"):
        for k in (e["user_id"], e["entity"], e["emp_name"]):
            if (k or "").strip():
                st.setdefault(k.strip().lower(), set()).add(e["status"])
    mapped = {r["old_name"].strip().lower(): r["new_name"] for r in con.execute(
        "SELECT old_name, new_name FROM oper_map")} if con.execute("SELECT 1 FROM sqlite_master WHERE name='oper_map'").fetchone() else {}
    bad = ("", "0", "00-00-0000", "0000-00-00")
    out = {}
    cols = {r[1] for r in con.execute("PRAGMA table_info(gc_pending)")}
    opcol = "COALESCE(NULLIF(oper_incharge_gc,''), oper_incharge)" if "oper_incharge_gc" in cols else "oper_incharge"
    for g in con.execute("SELECT gc_no, vehicle_no, party, from_city, to_city, gc_date, trip_status, gc_status, unloaded_on, intu_trip_status, "
                         "driver_name, driver_phone, " + opcol + " AS op, oper_incharge AS cur FROM gc_pending "
                         "WHERE status!='Cleared' AND COALESCE(trip_status,'')!='Bill Completed'"):
        op = (g["op"] or "").strip()
        s = st.get(op.lower())
        if not op or not s or "Active" in s:
            continue
        d = dict(g)
        un = (g["unloaded_on"] or "") not in bad or (g["gc_status"] or "") in ("UnLoaded", "Acknowledged", "Bal Payment")
        d["stage"] = next((k for k, _, vals in INACT_STAGES if (g["trip_status"] or "") in vals), "other")
        d["unl_not_ended"] = (g["intu_trip_status"] == "Reached but Not Ended") and un
        out.setdefault(op, []).append(d)
    return out, mapped


@app.get("/api/inactive-owners")
def inactive_owners(admin: dict = Depends(admin_user)):
    """GCs (bill not completed) of employees who are Inactive in Plum, by stage, with who follows them now."""
    con = db()
    try:
        groups, mapped = _inactive_gcs(con)
    finally:
        con.close()
    rows = []
    for name, lst in groups.items():
        cnt = {k: 0 for k, _, _ in INACT_STAGES}
        cnt["other"] = 0
        for g in lst:
            cnt[g["stage"]] += 1
        rows.append({"name": name, "total": len(lst), "unl_not_ended": sum(1 for g in lst if g["unl_not_ended"]),
                     "now_with": mapped.get(name.lower(), ""), **cnt})
    rows.sort(key=lambda r: -r["total"])
    return {"stages": [[k, lbl] for k, lbl, _ in INACT_STAGES] + [["other", "Other"]], "rows": rows}


@app.get("/api/inactive-owners/gcs")
def inactive_owner_gcs(name: str, stage: str = "", admin: dict = Depends(admin_user)):
    con = db()
    try:
        groups, _ = _inactive_gcs(con)
    finally:
        con.close()
    lst = groups.get(name, [])
    if stage == "unl_not_ended":
        lst = [g for g in lst if g["unl_not_ended"]]
    elif stage:
        lst = [g for g in lst if g["stage"] == stage]
    return [{k: g[k] for k in ("gc_no", "vehicle_no", "party", "from_city", "to_city", "gc_date", "trip_status", "gc_status", "driver_name", "driver_phone")} for g in lst]


class InactiveAssign(BaseModel):
    old_name: str
    new_name: str = ""


@app.post("/api/inactive-owners/assign")
def inactive_assign(b: InactiveAssign, admin: dict = Depends(admin_user)):
    """Give the GCs of a person who left to another Operation Incharge (kept in the app; Plum stays as it is). Empty new_name = undo."""
    import sync as _sync
    old = b.old_name.strip()
    if not old:
        raise HTTPException(400, "Name required")
    con = sqlite3.connect(os.path.join(BASE, "gc_app.db"), timeout=120)
    con.row_factory = sqlite3.Row
    try:
        con.execute("CREATE TABLE IF NOT EXISTS oper_map(old_name TEXT PRIMARY KEY, new_name TEXT, note TEXT, at TEXT)")
        if b.new_name.strip():
            con.execute("INSERT OR REPLACE INTO oper_map(old_name,new_name,note,at) VALUES(?,?,?,?)",
                        (old, b.new_name.strip(), "set by " + admin["username"], datetime.now().isoformat(timespec="seconds")))
        else:
            con.execute("DELETE FROM oper_map WHERE lower(old_name)=lower(?)", (old,))
        con.execute("UPDATE gc_pending SET oper_incharge=oper_incharge_gc, backend_exec=backend_exec_gc "
                    "WHERE oper_incharge_gc IS NOT NULL AND backend_exec_gc IS NOT NULL")      # back to the Plum values, then re-apply all rules
        con.commit()
        _sync.apply_oper_mapping(con)
        _sync.apply_exec_overrides(con)
    finally:
        con.close()
    return {"ok": True}


@app.get("/api/people")
def people(user: str = Depends(current_user)):
    """Staff with an e-mail address (Team page + ERP Users, Active only): to forward a follow-up message to another person."""
    user_info(user)
    dom = (getattr(config, "SMTP_USER", "") or getattr(config, "SMTP_FROM", "")).split("@")[-1].lower()
    con = db()
    out, seen = [], set()

    def add(name, email, mobile):
        e = (email or "").strip()
        if "@" not in e or e.lower() in seen:
            return
        seen.add(e.lower())
        out.append({"name": (name or e).strip(), "email": e, "mobile": (mobile or "").strip(),
                    "internal": bool(dom and e.lower().endswith("@" + dom))})
    for r in con.execute("SELECT full_name, username, email, mobile FROM users WHERE active!=0"):
        add(r["full_name"] or r["username"], r["email"], r["mobile"])
    try:
        for r in con.execute("SELECT entity, user_id, email, mobile FROM erp_users WHERE status='Active'"):
            add(r["entity"] or r["user_id"], r["email"], r["mobile"])
    except Exception:
        pass
    con.close()
    return sorted(out, key=lambda x: x["name"].lower())


def _clean_extra(extra):
    import re as _re
    out = []
    for e in (extra or [])[:10]:
        e = str(e).strip()
        if _re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", e) and e.lower() not in [x.lower() for x in out]:
            out.append(e)
    return out


@app.post("/api/gc/{gc_no}/notify")
def gc_notify(gc_no: str, body: NotifyBody, request: Request, user: str = Depends(current_user)):
    _CTX.by, _CTX.gc, _CTX.body = user, gc_no, (body.text or "")[:700].replace("*", "")
    try:
        return _gc_notify_impl(gc_no, body, request, user)
    finally:
        _CTX.by = _CTX.gc = _CTX.body = ""


def _gc_notify_impl(gc_no: str, body: NotifyBody, request: Request, user: str):
    """Send the follow-up message by e-mail (to the GC's Backend Executive) or to the Teams channel."""
    import smtplib, ssl, json as _j, urllib.request
    from email.message import EmailMessage
    info = user_info(user)
    check_gc_access(info, gc_no)
    text = (body.text or "")[:3000].replace("*", "")
    if body.channel == "mail":
        if not _mail_ready():
            raise HTTPException(400, "E-mail is not set up yet (see config.py)")
        extra = _clean_extra(body.extra)
        to = _notify_target(gc_no, body.role).get("email", "")
        targets = ([] if (body.skip_primary and extra) else ([to] if to else [])) + [e for e in extra if e.lower() != (to or "").lower()]
        if not targets:
            raise HTTPException(400, "No e-mail found for the selected person")
        try:
            html_ = _gc_mail_html(body.subject or "GC follow-up", text, body.link, body.by)
            for t_ in targets:
                _send_mail(t_, body.subject or "GC follow-up", text, html_)
        except Exception as e:
            raise HTTPException(502, "Mail failed: %s" % scrub(e)[:200])
        log_contact(gc_no, "mail", (body.role or "")[:20] if not (body.skip_primary and extra) else "forwarded", "", user, _card_of(request))
        return {"ok": True, "to": ", ".join(targets), "count": len(targets)}
    if body.channel == "teams":
        c = _notify_target(gc_no, body.role)
        if c and not c.get("internal"):
            raise HTTPException(400, "Teams works only for people inside the company. Use Mail or WhatsApp for external parties.")
        dom_ = (getattr(config, "SMTP_USER", "") or getattr(config, "SMTP_FROM", "")).split("@")[-1].lower()
        extra = [e for e in _clean_extra(body.extra) if dom_ and e.lower().endswith("@" + dom_)]
        pe = (c or {}).get("email", "")
        targets = ([] if (body.skip_primary and extra) else ([pe] if pe else [])) + [e for e in extra if e.lower() != pe.lower()]
        relay = getattr(config, "TEAMS_RELAY_MAIL", "")
        if relay and _mail_ready() and getattr(config, "TEAMS_CARD", False):
            if not targets:
                raise HTTPException(400, "No e-mail found for the selected person")
            try:
                card = _teams_text_card(body.subject or "GC follow-up", text, body.link, body.by)
                for t_ in targets:
                    _send_mail(relay, "[TEAMS] %s | %s" % (t_, (body.subject or "GC follow-up")[:80]), card)
            except Exception as e:
                raise HTTPException(502, "Teams relay failed: %s" % scrub(e)[:150])
            log_contact(gc_no, "teams", (body.role or "")[:20] if not (body.skip_primary and extra) else "forwarded", "", user, _card_of(request))
            return {"ok": True, "count": len(targets), "to": ", ".join(targets)}
        try:
            _teams_post(body.subject or "GC follow-up", text, c.get("email", ""))
        except RuntimeError as e:
            raise HTTPException(400, "Teams is not set up (TEAMS_RELAY_MAIL / TEAMS_WEBHOOK_URL)")
        except Exception as e:
            raise HTTPException(502, "Teams failed: %s" % scrub(e)[:150])
        return {"ok": True}
    raise HTTPException(400, "Unknown channel")


class TeamSave(BaseModel):
    username: str
    role: str = "exec"
    exec_names: list = []
    sales_names: Optional[list] = None
    view_all: bool = False
    perm_billing: str = "all"
    perm_tracking: bool = True
    perm_eway: bool = True
    perm_ewb_extend: bool = False
    active: bool = True
    full_name: Optional[str] = None
    password: Optional[str] = None
    erp_userid: Optional[str] = None
    email: Optional[str] = None
    intu_login: Optional[str] = None
    mobile: Optional[str] = None
    must_change: Optional[bool] = None      # True = ask the person to choose a new password at next login
    sections: Optional[list] = None         # menu sections to show (keys from SECTIONS); None = leave as it is


@app.post("/api/team/save")
def team_save(d: TeamSave, admin: dict = Depends(admin_user)):
    role = "admin" if d.role == "admin" else "exec"
    con = db()
    if not con.execute("SELECT 1 FROM users WHERE username=?", (d.username,)).fetchone():
        con.close()
        raise HTTPException(404, "User not found")
    left = con.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND username!=?", (d.username,)).fetchone()[0]
    if role != "admin" and left == 0:
        con.close()
        raise HTTPException(400, "At least one admin is required")
    if not d.active and (d.username == admin["username"] or role == "admin" and left == 0):
        con.close()
        raise HTTPException(400, "You cannot deactivate yourself or the last admin")
    con.execute("UPDATE users SET active=? WHERE username=?", (1 if d.active else 0, d.username))
    if not d.active:
        con.execute("DELETE FROM sessions WHERE username=?", (d.username,))
    names = "|".join(sorted({str(n).strip() for n in d.exec_names if str(n).strip()}))
    pb = d.perm_billing if d.perm_billing in ("none", "pending", "all") else "all"
    pt, pe = bool(d.perm_tracking), bool(d.perm_eway)
    if d.sections is not None and role != "admin":
        secs =[k for k in SEC_KEYS if k in {str(x) for x in d.sections}]
        con.execute("UPDATE users SET sections=? WHERE username=?", ("|".join(secs), d.username))
        # a group with no ticked section needs no data right either: switch the right off so the server stops sending that data
        have = {SEC_GROUP[k] for k in secs if k in SEC_GROUP}
        if "bill" not in have: pb = "none"
        if "ewb" not in have: pe = False
        if "trk" not in have: pt = False
    con.execute("UPDATE users SET role=?, exec_names=?, view_all=?, perm_billing=?, perm_tracking=?, perm_eway=?, perm_ewb_extend=? WHERE username=?",
                (role, names, 1 if d.view_all else 0, pb, 1 if pt else 0, 1 if pe else 0, 1 if (pe and d.perm_ewb_extend) else 0, d.username))
    if d.full_name is not None and d.full_name.strip():
        con.execute("UPDATE users SET full_name=? WHERE username=?", (d.full_name.strip(), d.username))
    if d.sales_names is not None:
        con.execute("UPDATE users SET sales_names=? WHERE username=?",
                    ("|".join(sorted({str(n).strip() for n in d.sales_names if str(n).strip()})), d.username))
    if d.erp_userid is not None:
        con.execute("UPDATE users SET erp_userid=? WHERE username=?", (d.erp_userid.strip(), d.username))
    if d.intu_login is not None:
        con.execute("UPDATE users SET intu_login=? WHERE username=?", (d.intu_login.strip().lower(), d.username))
    if d.mobile is not None:
        import re as _re
        con.execute("UPDATE users SET mobile=? WHERE username=?", (_re.sub(r"\D", "", d.mobile)[-10:], d.username))
    if d.email is not None:
        con.execute("UPDATE users SET email=? WHERE username=?", (d.email.strip(), d.username))
    if d.password:
        if len(d.password) < 6:
            con.close()
            raise HTTPException(400, "Password must be at least 6 characters")
        # a password typed by the admin is temporary: the person chooses their own at next login (unless the admin unticks it)
        con.execute("UPDATE users SET password_hash=?, must_change=? WHERE username=?",
                    (hash_pw(d.password), 0 if d.must_change is False else 1, d.username))
        con.execute("DELETE FROM sessions WHERE username=?", (d.username,))
    elif d.must_change is not None:
        con.execute("UPDATE users SET must_change=? WHERE username=?", (1 if d.must_change else 0, d.username))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/team/require-change")
def team_require_change(admin: dict = Depends(admin_user)):
    """Ask every active non-admin person to choose a new password at their next login."""
    con = db()
    n = con.execute("UPDATE users SET must_change=1 WHERE active!=0 AND role!='admin'").rowcount
    con.commit()
    con.close()
    return {"ok": True, "count": n}


class NewUser(BaseModel):
    username: str
    full_name: str = ""
    password: str
    role: str = "exec"
    must_change: bool = True


@app.post("/api/team/user")
def team_add(d: NewUser, admin: dict = Depends(admin_user)):
    u = d.username.strip()
    if not u or len(d.password) < 6:
        raise HTTPException(400, "Username required and password at least 6 characters")
    con = db()
    if con.execute("SELECT 1 FROM users WHERE username=?", (u,)).fetchone():
        con.close()
        raise HTTPException(400, "Username already exists")
    con.execute("INSERT INTO users(username, password_hash, full_name, role, exec_names, view_all, must_change) VALUES(?,?,?,?,?,0,?)",
                (u, hash_pw(d.password), d.full_name.strip(), "admin" if d.role == "admin" else "exec", "", 1 if d.must_change else 0))
    con.commit()
    con.close()
    return {"ok": True}


@app.delete("/api/team/user/{username}")
def team_delete(username: str, admin: dict = Depends(admin_user)):
    if username == admin["username"]:
        raise HTTPException(400, "You cannot delete yourself")
    con = db()
    con.execute("DELETE FROM users WHERE username=?", (username,))
    con.execute("DELETE FROM sessions WHERE username=?", (username,))
    con.commit()
    con.close()
    return {"ok": True}


def _ewb_not_in_portal(g, have):
    """E-way numbers (Plum / IntuTrack) of a not-yet-unloaded GC that the Webtel/NIC portal data does not hold. JSON: [{n, src}]"""
    import re as _re
    done = ("UnLoaded", "Acknowledged", "Bal Payment")
    if (g.get("gc_status") or "") in done or (g.get("unloaded_on") or "").strip() not in ("", "0", "00-00-0000", "0000-00-00"):
        return ""
    nums = {}
    for x in str(g.get("ewb_no") or "").split("/"):
        n = _re.sub(r"\D", "", x)
        if len(n) >= 10 and n.strip("0"):
            nums.setdefault(n, set()).add("Plum")
    try:
        for x in json.loads(g.get("intu_ewb_list") or "[]"):
            n = _re.sub(r"\D", "", str(x.get("n") or ""))
            if len(n) >= 10:
                nums.setdefault(n, set()).add("IntuTrack")
    except Exception:
        pass
    miss = [{"n": n, "src": " + ".join(sorted(s))} for n, s in nums.items() if n not in have]
    return json.dumps(miss) if miss else ""


@app.get("/api/gc")
def list_gc(scope: str = "", user: str = Depends(current_user)):
    frag, params = exec_filter(user_info(user), scope)
    con = db()
    rows = con.execute(f"""
        SELECT g.gc_no, g.gc_date, g.from_city, g.to_city, g.party, g.vehicle_no,
            g.owner_name, g.owner_phone, g.wo_no, g.gc_status, g.freight_amt, g.material,
            g.hold_remarks, g.thread_remarks, g.pending_status, g.oper_incharge,
            g.unloading_date, g.pod_file, g.unload_incharge, g.vehicle_owner, g.backend_exec, g.posted_by, g.transit_days, g.vehicle_reached,
            g.vehicle_reached_time, g.unl_plcmnt, g.unl_plcmnt_time, g.unloaded_on, g.ack_received,
            g.bill_value, g.sales_person, g.load_status, g.start_date, g.trip_status,
            g.tracking_link, g.intu_end_time, g.intu_ended_by, g.sjv_no, g.invoice_no, g.cancelled_inv, g.invoice_date, g.lr_date, g.soft_done, g.bill_state, g.ewb_no, g.ewb_date, g.ewb_upto, g.intu_ewb_upto, g.intu_ewb_ext, g.intu_ewb_list, g.intu_last_ping, g.intu_location, g.intu_dist_km, g.intu_eta, g.intu_sim,
            g.intu_operator, g.intu_trip_status, g.intu_reached_at, g.intu_lat, g.intu_lon, g.owner_mobile, g.cus_load_name, g.cus_load_mobile, g.cus_unl_name, g.cus_unl_mobile,
            COALESCE(NULLIF(v.driver_name,''), g.driver_name) AS driver_name,
            COALESCE(NULLIF(v.driver_phone,''), g.driver_phone) AS driver_phone,
            CAST(julianday('now','localtime') - julianday({SQL_GC_DATE}) AS INTEGER) AS days,
            n.note AS last_note, n.by_user AS last_note_by, n.created_at AS last_note_at,
            (SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no = g.gc_no) AS docs_n,
            (SELECT group_concat(substr(d.uploaded_at,1,10)) FROM gc_docs d WHERE d.gc_no = g.gc_no) AS docs_dates,
            (SELECT group_concat(substr(u.created_at,1,10)) FROM upload_links u WHERE u.gc_no = g.gc_no) AS req_dates,
            (SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no = g.gc_no AND d.link_token != '') AS docs_driver_n,
            (SELECT f.next_date FROM gc_followup f WHERE f.gc_no = g.gc_no) AS next_fu,
            (SELECT MAX(created_at) FROM upload_links u WHERE u.gc_no = g.gc_no) AS docs_req_at,
            (SELECT c.at||'|'||c.by_user||'|'||c.channel FROM contact_log c WHERE c.gc_no = g.gc_no AND c.target='driver' ORDER BY c.id DESC LIMIT 1) AS last_dc,
            (SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no = g.gc_no AND d.uploaded_at >= COALESCE(
                (SELECT MAX(created_at) FROM upload_links u WHERE u.gc_no = g.gc_no), '9999')) AS docs_after_req,
            (SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no = g.gc_no AND d.seen = 0) AS docs_new_n
        FROM gc_pending g
        LEFT JOIN vehicles v ON v.vehicle_no = g.vehicle_no
        LEFT JOIN followup_notes n ON n.id = (
            SELECT MAX(id) FROM followup_notes WHERE gc_no = g.gc_no)
        WHERE g.status != 'Cleared'{frag}
        ORDER BY days DESC""", params).fetchall()
    try:
        have = {r[0] for r in con.execute("SELECT ewb_no FROM ewb_portal")}
    except Exception:
        have = set()
    con.close()
    info = user_info(user)
    out = []
    for r in rows:
        d = dict(r)
        d["ewb_nonic"] = _ewb_not_in_portal(d, have)
        out.append(strip_fields(d, info))
    return out


def _card_of(request):
    from urllib.parse import unquote
    try:
        return unquote(request.headers.get("x-card", ""))[:160]
    except Exception:
        return ""


def log_contact(gc_no, channel, target, phone, user, source=""):
    """Record who tried to reach whom (call button, WhatsApp, docs link, mail, Teams). Never breaks the real action."""
    try:
        con = sqlite3.connect(os.path.join(BASE, "gc_app.db"), timeout=20)
        con.execute("INSERT INTO contact_log(gc_no, channel, target, phone, by_user, at, source) VALUES(?,?,?,?,?,?,?)",
                    (gc_no, channel, target, (phone or "")[-10:], user, datetime.now().isoformat(timespec="seconds"), (source or "")[:160]))
        con.commit()
        con.close()
    except Exception:
        pass


class ContactBody(BaseModel):
    channel: str
    target: str = "driver"
    phone: str = ""


@app.post("/api/gc/{gc_no}/contact")
def add_contact(gc_no: str, b: ContactBody, request: Request, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    if b.channel not in ("call", "whatsapp", "docs", "mail", "teams"):
        raise HTTPException(400, "Unknown channel")
    log_contact(gc_no, b.channel, (b.target or "driver")[:20], b.phone, user, _card_of(request))
    return {"ok": True}


@app.get("/api/gc/{gc_no}/contact-log")
def contact_log_gc(gc_no: str, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    con = db()
    rows = con.execute("SELECT channel, target, phone, by_user, at, source FROM contact_log WHERE gc_no=? ORDER BY id DESC LIMIT 50", (gc_no,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


@app.get("/api/activity")
def activity(days: int = 1, date: str = "", date_to: str = "", admin: dict = Depends(admin_user)):
    """Admin: who followed up what in the last N days (button clicks recorded by the app)."""
    import re as _re
    days = max(1, min(int(days), 31))
    since = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    until = "9999-12-31"
    if date and _re.match(r"^\d{4}-\d{2}-\d{2}$", date):      # one single day (e.g. yesterday)
        since = until = date
        if date_to and _re.match(r"^\d{4}-\d{2}-\d{2}$", date_to):     # from - to range
            since, until = min(date, date_to), max(date, date_to)
    con = db()
    per = [dict(r) for r in con.execute(
        "SELECT by_user, SUM(channel='call') AS calls, SUM(channel='whatsapp') AS wa, SUM(channel='docs') AS docs, "
        "SUM(channel='mail') AS mails, SUM(channel='teams') AS teams, COUNT(DISTINCT gc_no) AS gcs, COUNT(*) AS total, MAX(at) AS last_at "
        "FROM contact_log WHERE substr(at,1,10)>=? AND substr(at,1,10)<=? GROUP BY by_user ORDER BY total DESC", (since, until))]
    recent = [dict(r) for r in con.execute(
        "SELECT c.at, c.by_user, c.channel, c.target, c.gc_no, c.source, g.vehicle_no, g.party FROM contact_log c LEFT JOIN gc_pending g ON g.gc_no=c.gc_no "
        "WHERE substr(c.at,1,10)>=? AND substr(c.at,1,10)<=? ORDER BY c.id DESC LIMIT 400", (since, until))]
    docs_req = [dict(r) for r in con.execute(
        "SELECT c.at, c.by_user, c.gc_no, g.vehicle_no, g.party, g.driver_name, g.driver_phone, g.gc_status, "
        "(SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no=c.gc_no AND d.link_token!='' AND d.uploaded_at>=c.at) AS received, "
        "(SELECT COUNT(*) FROM gc_docs d WHERE d.gc_no=c.gc_no AND d.link_token!='' AND d.uploaded_at>=c.at AND d.plum_sent!='') AS in_plum "
        "FROM contact_log c LEFT JOIN gc_pending g ON g.gc_no=c.gc_no "
        "WHERE c.channel='docs' AND substr(c.at,1,10)>=? AND substr(c.at,1,10)<=? ORDER BY c.id DESC LIMIT 500", (since, until))]
    con.close()
    return {"days": days, "date": date, "per_user": per, "recent": recent, "docs_req": docs_req}


@app.get("/api/gc/{gc_no}/notes")
def get_notes(gc_no: str, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    con = db()
    rows = con.execute("SELECT note, by_user, created_at FROM followup_notes "
                       "WHERE gc_no=? ORDER BY id DESC", (gc_no,)).fetchall()
    con.close()
    return [dict(r) for r in rows]


class Note(BaseModel):
    note: str = ""
    next_date: Optional[str] = None     # YYYY-MM-DD; "" clears the next follow-up date


@app.post("/api/gc/{gc_no}/note")
def add_note(gc_no: str, n: Note, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    text = n.note.strip()
    nd = n.next_date
    if nd is not None and nd != "" and not re.match(r"^\d{4}-\d{2}-\d{2}$", nd):
        raise HTTPException(400, "Next follow-up date is not valid")
    if not text and nd is None:
        raise HTTPException(400, "Note is empty")
    now = datetime.now().isoformat(timespec="seconds")
    con = db()
    if nd is not None:
        if nd:
            con.execute("INSERT INTO gc_followup(gc_no, next_date, set_by, set_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(gc_no) DO UPDATE SET next_date=excluded.next_date, set_by=excluded.set_by, set_at=excluded.set_at",
                        (gc_no, nd, user, now))
        else:
            con.execute("DELETE FROM gc_followup WHERE gc_no=?", (gc_no,))
    hist = text
    if nd:
        hist = (text + "  " if text else "") + "[Next follow-up: " + nd[8:10] + "-" + nd[5:7] + "-" + nd[:4] + "]"
    elif nd == "" and text:
        hist = text
    if hist:
        con.execute("INSERT INTO followup_notes(gc_no, note, by_user, created_at) VALUES(?,?,?,?)",
                    (gc_no, hist[:1000], user, now))
    con.commit()
    con.close()
    if text:
        push_erp_remark(gc_no, text, user)
    return {"ok": True}


def _plum_userid(app_user=None, token=""):
    """Plum user id used for an attachment: the person who made the upload link (driver uploads) or the logged-in user."""
    con = db()
    try:
        who = app_user
        if token:
            r = con.execute("SELECT created_by FROM upload_links WHERE token=?", (token,)).fetchone()
            who = r["created_by"] if r else app_user
        r = con.execute("SELECT erp_userid FROM users WHERE username=?", (who,)).fetchone() if who else None
        return ((r["erp_userid"] if r and r["erp_userid"] else "") or getattr(config, "ERP_REMARKS_USERID", "")), (who or "")
    finally:
        con.close()


def attach_to_plum(doc_id, userid, mode):
    """Attach one stored document to its GC in Plum (ERP attachment API). Returns (ok, message)."""
    import requests
    key = getattr(config, "ERP_ATTACH_KEY", "")
    if not getattr(config, "ERP_ATTACH_ON", False) or not key:
        return False, "Not switched on (ERP_ATTACH_ON / ERP_ATTACH_KEY in config.py)"
    con = db()
    d = con.execute("SELECT id, gc_no, file, plum_sent FROM gc_docs WHERE id=?", (doc_id,)).fetchone()
    con.close()
    if not d:
        return False, "Document not found"
    if d["plum_sent"]:
        return True, "Already attached in Plum"
    if not userid:
        return False, "No Plum user id: set it for this person on the Team page"
    ok, resp = 0, ""
    try:
        path = os.path.join(UPLOADS, os.path.basename(d["file"]))
        with open(path, "rb") as fh:
            r = requests.post(getattr(config, "ERP_ATTACH_URL", "https://pbltransport.net/prod/pblbee/do_api_share_attachment.php"),
                              headers={"X-API-Key": key}, timeout=90,
                              data={"GCControlno": str(d["gc_no"]), "subject": getattr(config, "ERP_ATTACH_SUBJECT", "Unloading"), "userid": userid},
                              files={"attachment": (os.path.basename(d["file"]), fh)})
        resp = (r.text or "")[:300]
        ok = 1 if r.status_code in (200, 201) and re.search(r'"status"\s*:\s*"success"', resp) else 0
    except Exception as e:
        resp = "error: " + scrub(e)[:250]
    c = db()
    try:
        c.execute("INSERT INTO attach_log(gc_no,file,userid,mode,ok,resp,at) VALUES(?,?,?,?,?,?,?)",
                  (d["gc_no"], d["file"], userid, mode, ok, resp, datetime.now().isoformat(timespec="seconds")))
        if ok:
            c.execute("UPDATE gc_docs SET plum_sent=? WHERE id=?", (datetime.now().isoformat(timespec="seconds"), doc_id))
        c.commit()
    finally:
        c.close()
    return bool(ok), ("Attached in Plum" if ok else (resp or "Plum did not accept the file"))


def auto_attach(gc_no, file_names, token):
    """Driver uploaded through a link: attach the files in Plum in the background, in the name of the person who sent the link."""
    if not (getattr(config, "ERP_ATTACH_ON", False) and getattr(config, "ERP_ATTACH_AUTO", True)):
        return
    def work():
        uid, _ = _plum_userid(None, token)
        c = db()
        ids = [r["id"] for r in c.execute("SELECT id FROM gc_docs WHERE gc_no=? AND file IN (%s)" % ",".join("?" * len(file_names)), (gc_no, *file_names))]
        c.close()
        for i in ids:
            try:
                attach_to_plum(i, uid, "auto")
            except Exception:
                pass
    if file_names:
        threading.Thread(target=work, daemon=True).start()


def push_erp_remark(gc_no, text, user):
    """Send a follow-up note to the ERP 'GC pending remarks' API (background, never blocks or fails the note).
    Off unless ERP_REMARKS_ON = True in config.py."""
    if not getattr(config, "ERP_REMARKS_ON", False):
        return
    def work():
        ok, resp = 0, ""
        try:
            import requests
            c0 = db()
            row = c0.execute("SELECT erp_userid FROM users WHERE username=?", (user,)).fetchone()
            c0.close()
            uid = (row["erp_userid"] if row and row["erp_userid"] else "") or getattr(config, "ERP_REMARKS_USERID", "")
            if not uid:
                raise RuntimeError("No Plum user id set for " + str(user))
            url = getattr(config, "ERP_REMARKS_URL", "https://pbltransport.net/prod/pblbee/do_api_gc_remarks.php")
            r = requests.post(url, params={"Apikey": config.ERP_API_KEY}, timeout=60,
                              json={"GCControlNo": str(gc_no), "remarks": text[:1000], "userid": uid})
            resp = (r.text or "")[:300]
            ok = 1 if r.status_code == 200 else 0
        except Exception as e:
            resp = "error: " + scrub(e)[:250]
        try:
            c = db()
            c.execute("CREATE TABLE IF NOT EXISTS erp_remark_log(id INTEGER PRIMARY KEY AUTOINCREMENT, gc_no TEXT, note TEXT, ok INTEGER, resp TEXT, at TEXT)")
            c.execute("INSERT INTO erp_remark_log(gc_no,note,ok,resp,at) VALUES(?,?,?,?,?)",
                      (str(gc_no), text[:1000], ok, resp, datetime.now().isoformat(timespec="seconds")))
            c.commit(); c.close()
        except Exception:
            pass
    threading.Thread(target=work, daemon=True).start()


@app.post("/api/gc/{gc_no}/pod")
async def upload_pod(gc_no: str, file: UploadFile = File(...), doc_type: str = Form("POD"),
                     user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    if doc_type not in DOC_TYPES:
        doc_type = "Other"
    name = store_doc(gc_no, await file.read(), file.filename or "", doc_type, user)
    con = db()
    con.execute("INSERT INTO followup_notes(gc_no, note, by_user, created_at) VALUES(?,?,?,?)",
                (gc_no, f"📎 {doc_type} uploaded", user, datetime.now().isoformat(timespec="seconds")))
    con.commit()
    con.close()
    return {"ok": True, "file": name}


@app.get("/api/pod/{name}")
def get_pod(name: str, user: str = Depends(current_user)):
    path = os.path.join(UPLOADS, os.path.basename(name))
    if not os.path.isfile(path):
        raise HTTPException(404, "File not found")
    return FileResponse(path)


@app.get("/api/stats")
def stats(user: str = Depends(current_user)):
    con = db()
    q = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    days = f"CAST(julianday('now','localtime') - julianday({SQL_GC_DATE}) AS INTEGER)"
    out = {
        "pending": q("SELECT COUNT(*) FROM gc_pending g WHERE status!='Cleared'"),
        "late": q(f"SELECT COUNT(*) FROM gc_pending g WHERE status!='Cleared' AND {days} > 3"),
        "hold": q("SELECT COUNT(*) FROM gc_pending g WHERE status!='Cleared' AND hold_remarks!=''"),
        "no_note": q("SELECT COUNT(*) FROM gc_pending g WHERE status!='Cleared' AND NOT EXISTS "
                     "(SELECT 1 FROM followup_notes n WHERE n.gc_no=g.gc_no)"),
        "notes_today": q("SELECT COUNT(*) FROM followup_notes WHERE substr(created_at,1,10)=?",
                         datetime.now().strftime("%Y-%m-%d")),
        "cleared_7d": q("SELECT COUNT(*) FROM gc_pending WHERE status='Cleared' AND updated_at>=?",
                        (datetime.now() - timedelta(days=7)).isoformat()),
        "by_status": [dict(r) for r in con.execute(
            "SELECT gc_status AS name, COUNT(*) AS n FROM gc_pending WHERE status!='Cleared' "
            "GROUP BY gc_status ORDER BY n DESC")],
        "last_sync": dict(last_sync, next=(lambda j: j.next_run_time.replace(tzinfo=None).isoformat(timespec="seconds")
                                          if j and j.next_run_time else None)(scheduler.get_job("gc_sync"))),
    }
    con.close()
    return out


@app.post("/api/sync")
def sync_now(user: str = Depends(current_user)):
    already = bool(last_sync.get("running"))
    if not already:
        last_sync.update(running=True)
        threading.Thread(target=run_sync, daemon=True).start()
    return {"ok": True, "already_running": already}


# ---------------------------------------------------------------------------
# Driver document upload links (no login for the driver; one private link per GC)
# ---------------------------------------------------------------------------
DOC_TYPES = ["Unloading Copy", "POD", "LR Copy", "E-way Bill", "Unloading Photo", "Other"]
LINK_DAYS = 3
LINK_GRACE_MIN = 30      # after the first upload the link stays open this long (driver can add a forgotten page), then it closes
MAX_FILE = 15 * 1024 * 1024
MAX_FILES_PER_LINK = 40


def sniff_ext(data: bytes, filename: str):
    """Real file type from the first bytes (not just the name). Returns extension or None."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"%PDF":
        return ".pdf"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def store_doc(gc_no, data, filename, doc_type, by, token=""):
    ext = sniff_ext(data, filename)
    if not ext:
        raise HTTPException(400, "Only JPG / PNG / PDF files are allowed")
    if len(data) > MAX_FILE:
        raise HTTPException(400, "File larger than 15MB")
    safe = "".join(c for c in gc_no if c.isalnum() or c in "-_")
    name = f"{safe}_{datetime.now():%Y%m%d%H%M%S}_{secrets.token_hex(3)}{ext}"
    with open(os.path.join(UPLOADS, name), "wb") as f:
        f.write(data)
    con = db()
    con.execute("INSERT INTO gc_docs(gc_no, doc_type, file, uploaded_by, link_token, uploaded_at, seen) VALUES(?,?,?,?,?,?,?)",
                (gc_no, doc_type, name, by, token, datetime.now().isoformat(timespec="seconds"), 0 if token else 1))
    if doc_type == "POD":
        con.execute("UPDATE gc_pending SET pod_file=? WHERE gc_no=?", (name, gc_no))
    con.commit()
    con.close()
    return name


_pub_cache = {"t": 0, "v": ""}


def public_base():
    """Address drivers can open from anywhere: config.PUBLIC_BASE_URL, else the live Cloudflare tunnel address."""
    import re, time, codecs, requests
    v = (getattr(config, "PUBLIC_BASE_URL", "") or "").strip()
    if v:
        return v
    if time.time() - _pub_cache["t"] < 60:
        return _pub_cache["v"]
    found = ""
    for port in range(20241, 20250):          # a running cloudflared tells its own address on its local metrics port
        try:
            h = requests.get("http://127.0.0.1:%d/quicktunnel" % port, timeout=1).json().get("hostname", "")
            if h.endswith(".trycloudflare.com"):
                found = "https://" + h
                break
        except Exception:
            continue
    if found:
        _pub_cache.update(t=time.time(), v=found)
        return found
    try:
        raw = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tunnel.log"), "rb").read()
        txt = raw.decode("utf-16" if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE) else "utf-8", errors="ignore")
        urls = re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", txt)
        if urls:
            cand = urls[-1]
            if requests.get(cand + "/login", timeout=4).status_code == 200:
                found = cand
    except Exception:
        found = ""
    _pub_cache.update(t=time.time(), v=found)
    return found


@app.post("/api/gc/{gc_no}/uplink")
def make_uplink(gc_no: str, request: Request, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    con = db()
    if not con.execute("SELECT 1 FROM gc_pending WHERE gc_no=?", (gc_no,)).fetchone():
        con.close()
        raise HTTPException(404, "GC not found")
    log_contact(gc_no, "docs", "driver", "", user, _card_of(request))
    now = datetime.now().isoformat(timespec="seconds")
    cut = (datetime.now() - timedelta(minutes=LINK_GRACE_MIN)).isoformat(timespec="seconds")
    row = con.execute("SELECT token FROM upload_links WHERE gc_no=? AND expires_at>? AND (COALESCE(first_upload_at,'')='' OR first_upload_at>?) "
                      "ORDER BY created_at DESC LIMIT 1", (gc_no, now, cut)).fetchone()
    if row:
        token = row["token"]
    else:
        token = secrets.token_urlsafe(18)
        exp = (datetime.now() + timedelta(days=LINK_DAYS)).isoformat(timespec="seconds")
        con.execute("INSERT INTO upload_links(token,gc_no,created_by,created_at,expires_at) VALUES(?,?,?,?,?)", (token, gc_no, user, now, exp))
        con.commit()
    con.close()
    pub = public_base()
    base = (pub or str(request.base_url)).rstrip("/")
    host = request.url.hostname or ""
    return {"url": f"{base}/u/{token}", "days": LINK_DAYS, "public": bool(pub),
            "is_local": (not pub) and host in ("localhost", "127.0.0.1", "::1")}


def link_info(token):
    con = db()
    row = con.execute("""SELECT l.gc_no, l.expires_at, l.first_upload_at, g.vehicle_no, g.from_city, g.to_city, g.party
                         FROM upload_links l LEFT JOIN gc_pending g ON g.gc_no = l.gc_no WHERE l.token=?""",
                      (token,)).fetchone()
    con.close()
    if not row:
        raise HTTPException(404, "This link is not valid")
    if row["expires_at"] < datetime.now().isoformat(timespec="seconds"):
        raise HTTPException(410, "This link has expired. Please ask the office for a new link.")
    fu = row["first_upload_at"] or ""
    if fu and fu < (datetime.now() - timedelta(minutes=LINK_GRACE_MIN)).isoformat(timespec="seconds"):
        raise HTTPException(410, "Thank you! Your documents were received. This link is now closed. If the office needs more, they will send a new link.")
    return row


@app.get("/u/{token}")
def upload_page(token: str):
    return FileResponse(os.path.join(BASE, "upload.html"))


@app.get("/api/u/{token}")
def upload_info(token: str):
    r = link_info(token)
    return {"gc_no": r["gc_no"], "vehicle_no": r["vehicle_no"] or "",
            "route": f'{r["from_city"] or ""} → {r["to_city"] or ""}', "types": DOC_TYPES}


@app.post("/api/u/{token}")
async def upload_by_driver(token: str, doc_type: str = Form("POD"), files: List[UploadFile] = File(...)):
    r = link_info(token)
    gc_no = r["gc_no"]
    if doc_type not in DOC_TYPES:
        doc_type = "Other"
    if not files or len(files) > 10:
        raise HTTPException(400, "Send 1 to 10 files at a time")
    con = db()
    used = con.execute("SELECT COUNT(*) FROM gc_docs WHERE link_token=?", (token,)).fetchone()[0]
    con.close()
    if used + len(files) > MAX_FILES_PER_LINK:
        raise HTTPException(429, "Upload limit reached for this link")
    saved = 0
    names = []
    for f in files:
        names.append(store_doc(gc_no, await f.read(), f.filename or "", doc_type, "driver", token))
        saved += 1
    con = db()
    con.execute("INSERT INTO followup_notes(gc_no, note, by_user, created_at) VALUES(?,?,?,?)",
                (gc_no, f"📎 Driver uploaded {saved} file(s): {doc_type}", "Driver (link)",
                 datetime.now().isoformat(timespec="seconds")))
    con.commit()
    con.close()
    c2 = db()
    c2.execute("UPDATE upload_links SET first_upload_at=? WHERE token=? AND COALESCE(first_upload_at,'')=''",
               (datetime.now().isoformat(timespec="seconds"), token))
    c2.commit()
    c2.close()
    auto_attach(gc_no, names, token)
    return {"ok": True, "saved": saved}


@app.get("/api/gc/{gc_no}/docs")
def list_docs(gc_no: str, user: str = Depends(current_user)):
    check_gc_access(user_info(user), gc_no)
    con = db()
    rows = con.execute("SELECT id, doc_type, file, uploaded_by, uploaded_at, plum_sent FROM gc_docs WHERE gc_no=? ORDER BY id DESC",
                       (gc_no,)).fetchall()
    con.execute("UPDATE gc_docs SET seen=1 WHERE gc_no=? AND seen=0", (gc_no,))
    con.commit()
    con.close()
    return [dict(r) for r in rows]


@app.post("/api/gc/{gc_no}/docs/{doc_id}/plum")
def send_doc_to_plum(gc_no: str, doc_id: int, user: str = Depends(current_user)):
    """'Send to Plum' button: attach this document to the GC in Plum in the name of the logged-in person."""
    check_gc_access(user_info(user), gc_no)
    con = db()
    ok_ = con.execute("SELECT 1 FROM gc_docs WHERE id=? AND gc_no=?", (doc_id, gc_no)).fetchone()
    con.close()
    if not ok_:
        raise HTTPException(404, "Document not found")
    uid, _ = _plum_userid(user)
    ok, msg = attach_to_plum(doc_id, uid, "manual:" + user)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.get("/api/intu/unmatched")
def intu_unmatched(user: str = Depends(current_user)):
    info = user_info(user)
    if not info["perm_tracking"]:
        raise HTTPException(403, "No tracking access")
    con = db()
    try:
        rows = con.execute("SELECT * FROM intu_unmatched ORDER BY started DESC").fetchall()
    except Exception:
        rows = []
    con.close()
    return [dict(r) for r in rows]


def _ewb_rows(con):
    try:
        rows = [dict(r) for r in con.execute("SELECT * FROM ewb_portal ORDER BY valid_upto")]
    except Exception:
        return []
    import re as _re
    plum, gcmap = set(), {}
    try:
        for g in con.execute("SELECT gc_no, ewb_no, trip_status, gc_status, tracking_link, intu_trip_status, intu_sim, intu_location "
                             "FROM gc_pending WHERE ifnull(ewb_no,'')<>'' ORDER BY gc_no DESC"):
            for n_ in _re.findall(r"\d{12}", str(g["ewb_no"]).replace(" ", "")):
                plum.add(n_)
                gcmap.setdefault(n_, g)
    except Exception:
        pass
    unm, running = {}, {}
    try:
        for u in con.execute("SELECT truck, status, sim, ewb_nos, link FROM intu_unmatched"):
            for n_ in _re.findall(r"\d{12}", str(u["ewb_nos"])):
                unm[n_] = u
        for l in con.execute("SELECT truck FROM intu_loc"):
            running[l["truck"]] = True
    except Exception:
        pass
    ign = {}
    try:
        for x in con.execute("SELECT ewb_no, by_user, at, reason FROM ewb_ignore"):
            ign[x["ewb_no"]] = dict(x)
    except Exception:
        pass
    extra = {}
    try:
        for x in con.execute("SELECT * FROM ewb_extra"):
            extra[x["ewb_no"]] = dict(x)
    except Exception:
        pass
    now = datetime.now()
    t0 = now.strftime("%Y-%m-%d"); t1 = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    for r in rows:
        v = r["valid_upto"] or ""
        if r["status"] != "ACT":
            b = "Cancelled / Other"
        elif not v:
            b = "Active"
        elif v < now.isoformat(timespec="minutes"):
            b = "Expired"
        elif v[:10] == t0:
            b = "Expiring Today"
        elif v[:10] == t1:
            b = "Expiring Tomorrow"
        else:
            b = "Active"
        r["bucket"] = b
        # extension is allowed only from 8 hours before to 8 hours after expiry (NIC rule), and only for live bills
        ex = extra.get(r["ewb_no"], {})
        r["in_plum"] = r["ewb_no"] in plum
        r["from_name"] = ex.get("from_name", ""); r["to_name"] = ex.get("to_name", ""); r["ewb_vehicle"] = ex.get("vehicle", "")
        g = gcmap.get(r["ewb_no"])
        r["gc_no"] = g["gc_no"] if g else ""
        r["plum_status"] = (g["trip_status"] or "") if g else ""
        r["plum_gc_status"] = (g["gc_status"] or "") if g else ""
        if g:
            r["intu_status"] = g["intu_trip_status"] or ("Trip Ended" if g["tracking_link"] else "GC Created, IntuTrack Link Not Attached")
            r["intu_sim"] = g["intu_sim"] or ""
        elif r["ewb_no"] in unm:
            r["intu_status"] = "Running in IntuTrack, not linked to any GC (%s)" % (unm[r["ewb_no"]]["status"] or "")
            r["intu_sim"] = unm[r["ewb_no"]]["sim"] or ""
        else:
            r["intu_status"] = ""
            r["intu_sim"] = ""
        # still relevant = vehicle not yet unloaded (or no GC found in Plum, so unknown)
        r["intu_link"] = (g["tracking_link"] if g else "") or (unm[r["ewb_no"]]["link"] if r["ewb_no"] in unm else "") or ""
        r["on_road"] = ((not g) or (g["trip_status"] in ("In-Transit", "Waiting for Unloading"))) and r["intu_status"] != "Trip Ended"
        r["ignored"] = r["ewb_no"] in ign
        r["ignored_by"] = ign[r["ewb_no"]]["by_user"] if r["ignored"] else ""
        r["ignored_reason"] = ign[r["ewb_no"]]["reason"] if r["ignored"] else ""
        if r["ignored"]:
            r["on_road"] = False
        r["can_extend"] = False
        if r["status"] == "ACT" and v and r["on_road"]:
            try:
                dv = datetime.fromisoformat(v)
                r["can_extend"] = (dv - timedelta(hours=8)) <= now <= (dv + timedelta(hours=8))
            except Exception:
                pass
        try:
            g = con.execute("SELECT vehicle_no FROM gc_pending WHERE gc_no=?", (r["doc_no"],)).fetchone()
            r["vehicle"] = (g["vehicle_no"] if g else "") or r.get("ewb_vehicle") or ""
        except Exception:
            r["vehicle"] = ""
    return rows


@app.get("/api/ewb/portal")
def ewb_portal(bucket: str = "", user: str = Depends(current_user)):
    """E-way bill portal (Webtel/NIC) cards and list."""
    info = user_info(user)
    if not info["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    configured = bool(getattr(config, "EWB_CDKEY", "") and getattr(config, "EWB_EF_USER", ""))
    con = db()
    rows = _ewb_rows(con)
    con.close()
    if not info["perm_tracking"]:
        for r_ in rows:
            r_["intu_link"] = ""
    if not rows:
        return {"configured": configured, "total": None, "active": None, "today": None, "tomorrow": None, "expired": None, "rows": []}
    road = [r for r in rows if r["on_road"]]
    c = lambda k: sum(1 for r in road if r["bucket"] == k)
    live = sum(1 for r in road if r["bucket"] in ("Active", "Expiring Today", "Expiring Tomorrow"))
    out = {"configured": configured, "total": len(rows), "active": live, "today": c("Expiring Today"),
           "tomorrow": c("Expiring Tomorrow"), "expired": c("Expired"), "cancelled": sum(1 for r in rows if r["bucket"] == "Cancelled / Other"),
           "closed": len(rows) - len(road),
           "notplum": sum(1 for r in rows if not r["in_plum"] and not r["ignored"] and r["bucket"] in ("Active", "Expiring Today", "Expiring Tomorrow"))}
    sel = {"total": None, "active": ("Active", "Expiring Today", "Expiring Tomorrow"), "today": ("Expiring Today",),
           "tomorrow": ("Expiring Tomorrow",), "expired": ("Expired",), "notplum": ("Active", "Expiring Today", "Expiring Tomorrow")}
    if bucket in sel:
        out["rows"] = [r for r in rows if (sel[bucket] is None or (r["bucket"] in sel[bucket] and r["on_road"]))
                       and (bucket != "notplum" or (not r["in_plum"] and not r["ignored"]))]
    return out


class EwbManual(BaseModel):
    ewb_no: str


class EwbIgnore(BaseModel):
    ewb_no: str
    ignore: bool = True
    reason: str = ""


@app.post("/api/ewb/ignore")
def ewb_ignore(body: EwbIgnore, user: str = Depends(current_user)):
    """Mark an e-way bill as 'extension not required' (trip finished) so it leaves the expiry cards; reversible."""
    info = user_info(user)
    if not info["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    import re
    no = re.sub(r"\D", "", body.ewb_no)
    if len(no) != 12:
        raise HTTPException(400, "E-way bill number must be 12 digits")
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS ewb_ignore(ewb_no TEXT PRIMARY KEY, by_user TEXT, at TEXT, reason TEXT)")
        if body.ignore:
            con.execute("INSERT OR REPLACE INTO ewb_ignore VALUES(?,?,?,?)",
                        (no, info["username"], datetime.now().isoformat(timespec="seconds"), (body.reason or "")[:200]))
        else:
            con.execute("DELETE FROM ewb_ignore WHERE ewb_no=?", (no,))
        con.commit()
    finally:
        con.close()
    return {"ok": True}


@app.post("/api/ewb/manual")
def ewb_manual(body: EwbManual, user: str = Depends(current_user)):
    """Add an e-way bill number by hand (bills the Webtel lists do not return); it is then fetched and tracked."""
    import re, sync as _sync
    info = user_info(user)
    if not info["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    no = re.sub(r"\D", "", body.ewb_no)
    if len(no) != 12:
        raise HTTPException(400, "E-way bill number must be 12 digits")
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS ewb_manual(ewb_no TEXT PRIMARY KEY, added_by TEXT, added_at TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS ewb_portal(ewb_no TEXT PRIMARY KEY, status TEXT, ewb_date TEXT, gen_gstin TEXT, doc_no TEXT, doc_date TEXT, del_place TEXT, valid_upto TEXT, extended INTEGER, reject_status TEXT, fetched_on TEXT)")
        res = _sync.ewb_fetch_one(no)
        if not res:
            raise HTTPException(404, "Webtel returned no data for this number (not linked to our GSTIN?)")
        _sync.ewb_store(con, res[0], res[1])
        con.execute("INSERT OR REPLACE INTO ewb_manual VALUES(?,?,?)", (no, info["username"], datetime.now().isoformat(timespec="seconds")))
        con.commit()
    finally:
        con.close()
    return {"ok": True}


class GcCheck(BaseModel):
    gcs: str


def _intu_expiry_text(v):
    """IntuTrack stores the e-way expiry as UTC; show the Indian date (and time when it is not midnight)."""
    if not v:
        return ""
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None) + timedelta(hours=5, minutes=30)
        return d.strftime("%d-%m-%Y") if (d.hour, d.minute) == (0, 0) else d.strftime("%d-%m-%Y %H:%M")
    except Exception:
        return v[:10]


class AskBody(BaseModel):
    q: str


@app.post("/api/ask")
def ask(body: AskBody, user: str = Depends(current_user)):
    """Look up GCs from a typed question: GC numbers, vehicle numbers or e-way bill numbers."""
    import re
    info = user_info(user)
    q = body.q or ""
    qn = re.sub(r"[\s-]", "", q.upper())
    gcs = list(dict.fromkeys(re.findall(r"(?<!\d)\d{7}(?!\d)", q)))
    ewbs = list(dict.fromkeys(re.findall(r"(?<!\d)\d{12}(?!\d)", q)))
    vehs = list(dict.fromkeys(re.findall(r"[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{4}", qn)))
    con = db()
    rows, seen = [], set()
    try:
        def add(r):
            if r["gc_no"] not in seen and len(rows) < 30:
                seen.add(r["gc_no"]); rows.append(r)
        for gc in gcs:
            r = con.execute("SELECT * FROM gc_pending WHERE gc_no=?", (gc,)).fetchone()
            if r: add(dict(r))
            else: rows.append({"gc_no": gc, "_missing": True})
        for n in ewbs:
            for r in con.execute("SELECT * FROM gc_pending WHERE REPLACE(ewb_no,' ','') LIKE ?", ("%" + n + "%",)):
                add(dict(r))
        for v in vehs:
            found = con.execute("SELECT * FROM gc_pending WHERE REPLACE(REPLACE(UPPER(vehicle_no),' ',''),'-','')=? "
                                "ORDER BY gc_no DESC LIMIT 3", (v,)).fetchall()
            for r in found: add(dict(r))
            if not found: rows.append({"gc_no": "", "_missing": True, "vehicle_no": v})
        out = []
        for r in rows:
            if r.get("_missing"):
                out.append({"gc_no": r.get("gc_no", ""), "vehicle_no": r.get("vehicle_no", ""), "found": False}); continue
            d = dict(r)
            try:
                check_gc_access(info, d["gc_no"])
            except HTTPException:
                out.append({"gc_no": d["gc_no"], "found": False, "note": "Not assigned to you"}); continue
            strip_fields(d, info)
            d["found"] = True
            d["docs"] = [x["doc_type"] for x in con.execute("SELECT doc_type FROM gc_docs WHERE gc_no=?", (d["gc_no"],))]
            d["notes"] = [dict(x) for x in con.execute("SELECT note, by_user, created_at FROM followup_notes WHERE gc_no=? ORDER BY id DESC LIMIT 3", (d["gc_no"],))]
            d["intu_status"] = d.get("intu_trip_status") or ("Trip Ended" if d.get("tracking_link") else "No IntuTrack link")
            d.pop("tracking_link", None)
            out.append(d)
    finally:
        con.close()
    return out


@app.post("/api/ewb/check")
def ewb_check(body: GcCheck, user: str = Depends(current_user)):
    """For a list of GC numbers: e-way bill expiry in Plum, IntuTrack and Webtel/NIC side by side."""
    import re, sync as _sync
    info = user_info(user)
    if not (info["perm_eway"] or info["perm_tracking"]):
        raise HTTPException(403, "No access")
    nos = list(dict.fromkeys(re.findall(r"\d{6,8}", body.gcs)))[:40]
    out = []
    con = db()
    try:
        for gc in nos:
            g = con.execute("SELECT * FROM gc_pending WHERE gc_no=?", (gc,)).fetchone()
            if not g:
                out.append({"gc_no": gc, "found": False})
                continue
            try:
                check_gc_access(info, gc)
            except HTTPException:
                out.append({"gc_no": gc, "found": False, "note": "Not assigned to you"})
                continue
            m = re.search(r"tripId=([0-9a-fA-F]+)", g["tracking_link"] or "")
            e = con.execute("SELECT expiry FROM intu_end_ewb WHERE trip_id=?", (m.group(1),)).fetchone() if m else None
            intu_exp = g["intu_ewb_upto"] or (_intu_expiry_text(e["expiry"]) if e else "")
            ewbs = []
            for n in dict.fromkeys(re.findall(r"\d{12}", str(g["ewb_no"]).replace(" ", ""))):
                p = con.execute("SELECT * FROM ewb_portal WHERE ewb_no=?", (n,)).fetchone()
                wt = dict(p) if p else None
                if not wt:      # not stored yet: ask Webtel now
                    res = _sync.ewb_fetch_one(n)
                    if res:
                        x = res[1]
                        wt = {"valid_upto": _sync._pdt(x.get("validUpto")), "extended": int(x.get("extendedTimes") or 0), "status": x.get("status") or ""}
                ewbs.append({"ewb_no": n, "webtel_upto": (wt or {}).get("valid_upto", ""), "extended": (wt or {}).get("extended"),
                             "status": (wt or {}).get("status", "")})
            out.append({"gc_no": gc, "found": True, "vehicle": g["vehicle_no"], "from": g["from_city"], "to": g["to_city"],
                        "party": g["party"], "plum_status": g["trip_status"], "gc_status": g["gc_status"],
                        "intu_status": g["intu_trip_status"] or ("Trip Ended" if g["tracking_link"] else "No IntuTrack link"),
                        "plum_ewb_no": g["ewb_no"], "plum_upto": g["ewb_upto"], "intu_upto": intu_exp, "ewbs": ewbs})
    finally:
        con.close()
    return out


@app.get("/api/ewb/vehicle-location")
def ewb_vehicle_location(vehicle: str, user: str = Depends(current_user)):
    """Latest IntuTrack position of a vehicle, to pre-fill the Extend Validity form."""
    import re
    info = user_info(user)
    if not info["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    con = db()
    try:
        r = con.execute("SELECT * FROM intu_loc WHERE truck=?", (re.sub(r"[^A-Z0-9]", "", vehicle.upper()),)).fetchone()
    except Exception:
        r = None
    con.close()
    return dict(r) if r else {}


class EwbExtend(BaseModel):
    ewb_no: str
    vehicle: str
    place: str
    state_code: str
    pincode: str
    distance: int
    reason_code: str
    remark: str
    confirm: bool = False


@app.post("/api/ewb/extend")
def ewb_extend(body: EwbExtend, user: str = Depends(current_user)):
    """Extend e-way bill validity through Webtel. A real filing with NIC - cannot be undone."""
    import re, requests as _rq
    info = user_info(user)
    if not (info["role"] == "admin" or (info["perm_eway"] and info["perm_ewb_extend"])):
        raise HTTPException(403, "No permission to extend e-way bills")
    if not body.confirm:
        raise HTTPException(400, "Confirmation required")
    con = db()
    try:
        row = next((r for r in _ewb_rows(con) if r["ewb_no"] == body.ewb_no), None)
        if not row:
            raise HTTPException(404, "E-way bill not found")
        if not row["can_extend"]:
            raise HTTPException(400, "Validity can be extended only from 8 hours before to 8 hours after expiry")
        veh = re.sub(r"[^A-Z0-9]", "", body.vehicle.upper())
        if not re.match(r"^[A-Z]{2}[0-9]{1,2}[A-Z]{0,3}[0-9]{4}$", veh):
            raise HTTPException(400, "Invalid vehicle number")
        if not re.match(r"^[0-9]{6}$", body.pincode):
            raise HTTPException(400, "Pincode must be 6 digits")
        if body.distance <= 0 or body.distance > 4000:
            raise HTTPException(400, "Enter remaining distance in km")
        if not body.place.strip() or not body.remark.strip():
            raise HTTPException(400, "Place and remark are required")
        now = datetime.now()
        item = {"GSTIN": config.EWB_GSTIN, "SupPlace": body.place.strip().upper(), "EWBNumber": int(body.ewb_no),
                "SupState": str(body.state_code), "TransMode": "1", "TransDocNo": (row.get("gc_no") or row.get("doc_no") or "")[:15],
                "TransDocDate": (row.get("ewb_date") or "")[:10].replace("-", ""),
                "VehicleNumber": veh, "ExtnReasonCode": str(body.reason_code), "RemainingDistance": body.distance,
                "ExtnRemark": body.remark.strip(), "EWBUSERNAME": config.EWB_USER, "EWBPASSWORD": config.EWB_PASS,
                "fromPincode": body.pincode, "transitType": "", "addressLine1": "", "addressLine2": "", "addressLine3": ""}
        payload = {"Push_Data_List": [item], "Year": now.year, "Month": now.month, "EFUserName": config.EWB_EF_USER,
                   "EFPassword": config.EWB_EF_PASS, "CDKey": config.EWB_CDKEY}
        try:
            r = _rq.post(config.EWB_URL + "/ExtendValidity", json=payload, timeout=120,
                         headers={"Authorization": config.EWB_AUTH, "Content-Type": "application/json"})
            data = r.json()
            if isinstance(data, str):
                data = json.loads(data)
            res = data[0] if isinstance(data, list) and data else {}
        except Exception as e:
            raise HTTPException(502, "Webtel not reachable: %s" % scrub(e)[:100])
        ok = str(res.get("IsSuccess")).lower() == "true"
        # bookkeeping must never hide the NIC answer (the database may be busy during a sync)
        try:
            con.close()
            con = sqlite3.connect(os.path.join(BASE, "gc_app.db"), timeout=120)
            con.execute("""CREATE TABLE IF NOT EXISTS ewb_extend_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, user TEXT,
                           ewb_no TEXT, vehicle TEXT, place TEXT, distance INTEGER, reason TEXT, remark TEXT, ok INTEGER, response TEXT)""")
            con.execute("INSERT INTO ewb_extend_log(at,user,ewb_no,vehicle,place,distance,reason,remark,ok,response) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (now.isoformat(timespec="seconds"), info["username"], body.ewb_no, veh, body.place, body.distance,
                         body.reason_code, body.remark, 1 if ok else 0, json.dumps({k: res.get(k) for k in ("ErrorMessage", "ErrorCode", "ValidUpTo", "IsSuccess")})))
            if ok and res.get("ValidUpTo"):
                vu = datetime.strptime(res["ValidUpTo"], "%d/%m/%Y %I:%M:%S %p").isoformat(timespec="minutes")
                con.execute("UPDATE ewb_portal SET valid_upto=?, extended=extended+1 WHERE ewb_no=?", (vu, body.ewb_no))
            con.commit()
        except Exception:
            pass
        if not ok:
            hint = ""
            if str(res.get("ErrorCode")) == "702":
                hint = (" NIC compares your remaining distance with the distance between the vehicle's pincode and the destination pincode. "
                        "Reduce the remaining distance (for example to 5 to 10 km), or check the pincode, and try again.")
            raise HTTPException(400, "NIC/Webtel: %s (code %s).%s" % (res.get("ErrorMessage") or "failed", res.get("ErrorCode"), hint))
        return {"ok": True, "valid_upto": res.get("ValidUpTo")}
    finally:
        con.close()


def _ewb_pdf_bytes(no, detail=0):
    """Fetch the printed e-way bill (PDF bytes) from Webtel."""
    import requests as _rq
    when = datetime.now()
    try:
        con = db()
        r0 = con.execute("SELECT ewb_date FROM ewb_portal WHERE ewb_no=?", (no,)).fetchone()
        con.close()
        if r0 and r0["ewb_date"]:
            when = datetime.fromisoformat(r0["ewb_date"][:19])
    except Exception:
        pass
    url = config.EWB_PRINT_URL.replace("PrintEWB2", "PrintEWBDetail2" if detail else "PrintEWB2")
    body = {"GSTIN": config.EWB_GSTIN, "ewbNo": no, "Year": str(when.year), "Month": str(when.month),
            "EFUserName": config.EWB_EF_USER, "EFPassword": config.EWB_EF_PASS, "CDKey": config.EWB_CDKEY,
            "EWbUserName": config.EWB_USER, "EWbPassword": config.EWB_PASS}
    try:
        last = None
        for _ in range(2):          # Webtel print is sometimes slow: one retry
            try:
                r = _rq.post(url, json=body, timeout=100, headers={"Authorization": config.EWB_AUTH, "Content-Type": "application/json"})
                link = r.json()
                if not isinstance(link, str) or not link.lower().startswith("http") or ".webtel.in/" not in link.lower().split("?")[0]:
                    raise ValueError(str(link)[:120])
                pdf = _rq.get(link, timeout=100)
                pdf.raise_for_status()
                return pdf.content
            except Exception as e:
                last = e
        raise last
    except Exception as e:
        raise HTTPException(502, "E-way bill print not available: %s" % scrub(e)[:120])


def _ewb_clean(ewb_no):
    import re as _re
    no = _re.sub(r"\D", "", ewb_no)
    if len(no) < 10:
        raise HTTPException(400, "Invalid e-way bill number")
    return no


@app.get("/api/ewb/print/{ewb_no}")
def ewb_print(ewb_no: str, detail: int = 0, user: str = Depends(current_user)):
    """E-way bill print (PDF) from Webtel: summary, or detailed with item list. Shows the validity after an extension."""
    from fastapi.responses import Response as _Resp
    if not user_info(user)["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    no = _ewb_clean(ewb_no)
    return _Resp(content=_ewb_pdf_bytes(no, detail), media_type="application/pdf",
                 headers={"Content-Disposition": 'inline; filename="EWB_%s.pdf"' % no})


_ewb_busy = set()
_ewb_fail = {}
EWB_CACHE = os.path.join(BASE, "ewb_cache")


def _ewb_prepare(token, no, detail):
    """Build the PDF in the background and keep it on disk, so the driver's link opens at once."""
    if token in _ewb_busy:
        return
    _ewb_busy.add(token)

    def work():
        try:
            os.makedirs(EWB_CACHE, exist_ok=True)
            import time as _t
            for fn in os.listdir(EWB_CACHE):          # tidy: files older than 7 days
                fp = os.path.join(EWB_CACHE, fn)
                if _t.time() - os.path.getmtime(fp) > 7 * 86400:
                    os.remove(fp)
            data = _ewb_pdf_bytes(no, detail)
            with open(os.path.join(EWB_CACHE, token + ".pdf"), "wb") as f:
                f.write(data)
            _ewb_fail.pop(token, None)
        except Exception:
            import time as _t2
            _ewb_fail[token] = _t2.time()
        finally:
            _ewb_busy.discard(token)
    threading.Thread(target=work, daemon=True).start()


@app.post("/api/ewb/share/{ewb_no}")
def ewb_share(ewb_no: str, request: Request, detail: int = 0, user: str = Depends(current_user)):
    """Public link (valid a few days) to the printed e-way bill, to send to the driver on WhatsApp."""
    if not user_info(user)["perm_eway"]:
        raise HTTPException(403, "No e-way bill access")
    no = _ewb_clean(ewb_no)
    con = db()
    con.execute("CREATE TABLE IF NOT EXISTS ewb_share(token TEXT PRIMARY KEY, ewb_no TEXT, detail INTEGER, by_user TEXT, created_at TEXT, expires_at TEXT)")
    token = secrets.token_urlsafe(18)
    now = datetime.now()
    con.execute("INSERT INTO ewb_share VALUES(?,?,?,?,?,?)", (token, no, 1 if detail else 0, user, now.isoformat(timespec="seconds"),
                                                              (now + timedelta(days=LINK_DAYS)).isoformat(timespec="seconds")))
    con.commit()
    con.close()
    _ewb_prepare(token, no, 1 if detail else 0)
    pub = public_base()
    base = (pub or str(request.base_url)).rstrip("/")
    host = request.url.hostname or ""
    return {"url": f"{base}/e/{token}", "days": LINK_DAYS, "is_local": (not pub) and host in ("localhost", "127.0.0.1", "::1")}


@app.get("/e/{token}")
def ewb_shared_pdf(token: str):
    from fastapi.responses import Response as _Resp
    con = db()
    try:
        row = con.execute("SELECT ewb_no, detail, expires_at FROM ewb_share WHERE token=?", (token,)).fetchone()
    except Exception:
        row = None
    con.close()
    if not row or row["expires_at"] < datetime.now().isoformat(timespec="seconds"):
        raise HTTPException(404, "This link has expired. Please ask the office for a new one.")
    hdr = {"Content-Disposition": 'inline; filename="EWB_%s.pdf"' % row["ewb_no"]}
    f = os.path.join(EWB_CACHE, os.path.basename(token) + ".pdf")
    if os.path.exists(f):
        with open(f, "rb") as fh:
            return _Resp(content=fh.read(), media_type="application/pdf", headers=hdr)
    if token in _ewb_fail and token not in _ewb_busy:      # last attempt failed (Webtel not answering): say so, retry on demand
        _ewb_fail.pop(token, None)
        _ewb_prepare(token, row["ewb_no"], row["detail"])
        return _Resp(content=('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                              '<meta http-equiv="refresh" content="8"><body style="font-family:sans-serif;text-align:center;padding:40px">'
                              '<h3>P.B.L. TRANSPORT</h3><p>The e-way bill service is slow right now. Trying again, please wait...</p></body>'),
                     media_type="text/html")
    _ewb_prepare(token, row["ewb_no"], row["detail"])      # not ready yet (or lost): build it and show a waiting page
    return _Resp(content=('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                          '<meta http-equiv="refresh" content="4"><body style="font-family:sans-serif;text-align:center;padding:40px">'
                          '<h3>P.B.L. TRANSPORT</h3><p>Preparing your e-way bill, please wait...</p></body>'),
                 media_type="text/html")


@app.get("/api/intu/dups")
def intu_dups(user: str = Depends(current_user)):
    info = user_info(user)
    if not info["perm_tracking"]:
        raise HTTPException(403, "No tracking access")
    con = db()
    try:
        rows = con.execute("SELECT * FROM intu_dups ORDER BY truck, started").fetchall()
    except Exception:
        rows = []
    con.close()
    return [dict(r) for r in rows]


@app.get("/api/docs/new")
def new_docs(scope: str = "", user: str = Depends(current_user)):
    """Unseen driver documents on the GCs this user may see (polled by the page every minute)."""
    frag, params = exec_filter(user_info(user), scope)
    con = db()
    rows = con.execute("SELECT d.gc_no, d.doc_type, d.uploaded_at FROM gc_docs d JOIN gc_pending g ON g.gc_no=d.gc_no "
                       "WHERE d.seen=0" + frag + " ORDER BY d.id DESC LIMIT 50", params).fetchall()
    con.close()
    return {"count": len(rows), "items": [dict(r) for r in rows[:10]]}


@app.get("/api/mail-report")
def mail_report(days: int = 1, date: str = "", date_to: str = "", admin: dict = Depends(admin_user)):
    """Auto / manual e-mails and Teams messages sent by the app: per person and the failures."""
    con = db()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS mail_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, source TEXT, channel TEXT, to_addr TEXT, subject TEXT, ok INTEGER, error TEXT)")
        if date:
            a_, b_ = (min(date, date_to), max(date, date_to)) if date_to else (date, date)
            lo, hi = a_ + "T00:00:00", b_ + "T23:59:59"
        else:
            lo, hi = (datetime.now() - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d") + "T00:00:00", "9999"
        have_c = {r[1] for r in con.execute("PRAGMA table_info(mail_log)")}
        for c_ in ("by_user", "gc_no", "body"):
            if c_ not in have_c:
                con.execute("ALTER TABLE mail_log ADD COLUMN %s TEXT DEFAULT ''" % c_)
        rows = [dict(r) for r in con.execute("SELECT at,source,channel,to_addr,subject,ok,error,by_user,gc_no,body FROM mail_log WHERE at>=? AND at<=? ORDER BY id DESC LIMIT 3000", (lo, hi))]
        names = {}
        for u in con.execute("SELECT full_name, email FROM users WHERE email LIKE '%@%'"):
            names[u["email"].strip().lower()] = u["full_name"]
        try:
            for e in con.execute("SELECT entity, email FROM erp_users WHERE email LIKE '%@%'"):
                names.setdefault(e["email"].strip().lower(), e["entity"])
        except Exception:
            pass
    finally:
        con.close()
    snd = {}
    for r in rows:
        r["to_name"] = names.get(r["to_addr"].lower(), "")
        k = r.get("by_user") or "-"
        x = snd.setdefault(k, {"by_user": k, "sent": 0, "failed": 0, "last": r["at"]})
        x["failed" if not r["ok"] else "sent"] += 1
    per = {}
    for r in rows:
        p = per.setdefault(r["to_addr"].lower(), {"email": r["to_addr"], "name": names.get(r["to_addr"].lower(), ""),
                           "mail_ok": 0, "mail_fail": 0, "teams_ok": 0, "teams_fail": 0, "auto": 0, "manual": 0, "last": r["at"]})
        p[r["channel"] + ("_ok" if r["ok"] else "_fail")] += 1
        p[r["source"]] += 1
    tot = {"sent": sum(1 for r in rows if r["ok"]), "failed": sum(1 for r in rows if not r["ok"]),
           "auto": sum(1 for r in rows if r["source"] == "auto"), "people": len(per)}
    return {"total": tot, "per_user": sorted(per.values(), key=lambda x: -(x["mail_ok"] + x["teams_ok"] + x["mail_fail"] + x["teams_fail"])),
            "failed": [r for r in rows if not r["ok"]][:50], "recent": rows[:300],
            "per_sender": sorted(snd.values(), key=lambda x: -(x["sent"] + x["failed"]))}
