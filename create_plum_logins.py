# Creates app logins for every Active user of the ERP Users list (run sync once first so erp_users is filled).
# Existing logins are never touched. Temporary passwords go to new_logins.csv only (never printed).
import sqlite3, secrets, csv, re, hashlib

def hash_pw(pw):
    salt = secrets.token_hex(8)
    return f"{salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 200_000).hex()}"

con = sqlite3.connect("gc_app.db", timeout=60)
con.row_factory = sqlite3.Row
have = {r[0].lower() for r in con.execute("SELECT username FROM users")}
seen_be = {(r[0] or "").strip().lower() for r in con.execute("SELECT DISTINCT backend_exec FROM gc_pending")}
alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
out, skipped = [], 0
for e in con.execute("SELECT * FROM erp_users WHERE status='Active' ORDER BY user_id"):
    uid = e["user_id"].strip()
    if not uid or uid.lower() in have:
        skipped += 1
        continue
    cands = {x.strip() for x in (uid, e["entity"], e["emp_name"], e["backend"]) if x and x.strip() and x.strip().upper() not in ("NONE", "NA", "0000")}
    names = sorted(c for c in cands if c.lower() in seen_be) or [uid]
    pw = "".join(secrets.choice(alphabet) for _ in range(8))
    mob = re.sub(r"\D", "", e["mobile"])[-10:]
    con.execute("INSERT INTO users(username, password_hash, full_name, role, exec_names, view_all, perm_billing, perm_tracking, perm_eway, erp_userid, email, mobile, must_change) "
                "VALUES(?,?,?,?,?,0,'none',1,1,?,?,?,1)",       # temporary password: the person must choose their own at first login
                (uid, hash_pw(pw), e["entity"] or uid, "exec", "|".join(names), uid, e["email"], mob))
    out.append((uid, e["entity"], e["email"], mob, pw))
con.commit()
with open("new_logins.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f); w.writerow(["Username", "Name", "Email", "Mobile", "Temporary password"]); w.writerows(out)
print(f"created {len(out)}, skipped (already exist) {skipped}")
