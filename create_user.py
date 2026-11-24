# create_user.py - create a login / change password
# Usage: python create_user.py
# (Team mapping can also be managed in the app: open the Team page as an admin.)
import sqlite3, getpass, os
import sync

def hash_pw(pw):
    import secrets, hashlib
    salt = secrets.token_hex(8)
    return f"{salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 200_000).hex()}"

con = sqlite3.connect(os.path.join(os.path.dirname(os.path.abspath(__file__)), "gc_app.db"))
sync.setup(con)
username = input("Username: ").strip()
full_name = input("Full name: ").strip()
role = (input("Role (admin / exec) [exec]: ").strip().lower() or "exec")
role = "admin" if role == "admin" else "exec"
pw = getpass.getpass("Password: ")
if len(pw) < 6:
    raise SystemExit("Password must be at least 6 characters")
con.execute("""INSERT INTO users(username, password_hash, full_name, role) VALUES(?,?,?,?)
               ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash, full_name=excluded.full_name""",
            (username, hash_pw(pw), full_name, role))
con.commit()
print("User saved:", username, "| role:", role)
