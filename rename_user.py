# rename_user.py - change an app login id (e.g. to match the Plum/ERP user id).
# Usage: python rename_user.py OLD_ID NEW_ID
# Keeps the password, role, team mapping, notes history and uploaded-doc history.
# Active login sessions of that user are removed (they must log in again with the new id).
import sqlite3, sys, os

if len(sys.argv) != 3:
    raise SystemExit("Usage: python rename_user.py OLD_ID NEW_ID")
old, new = sys.argv[1].strip(), sys.argv[2].strip()
if not old or not new or old == new:
    raise SystemExit("Give two different ids")

con = sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "gc_app.db"))
if not con.execute("SELECT 1 FROM users WHERE username=?", (old,)).fetchone():
    raise SystemExit("No such user: " + old)
if con.execute("SELECT 1 FROM users WHERE username=?", (new,)).fetchone():
    raise SystemExit("New id already exists: " + new)

for table, col in [("users", "username"), ("followup_notes", "by_user"), ("upload_links", "created_by"),
                   ("gc_docs", "uploaded_by"), ("ewb_extend_log", "user")]:
    try:
        n = con.execute(f'UPDATE {table} SET "{col}"=? WHERE "{col}"=?', (new, old)).rowcount
        print(f"{table}: {n} row(s)")
    except sqlite3.OperationalError as e:
        print(f"{table}: skipped ({e})")
con.execute("DELETE FROM sessions WHERE username IN (?,?)", (old, new))
con.commit()
print(f"Renamed {old} -> {new}. Ask that user to log in again with the new id.")
