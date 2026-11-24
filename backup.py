"""Daily backup of the GC Follow-up app to OneDrive.

- Code, config, certificates and uploaded files are mirrored to  <DEST>\\latest
- The database is saved with SQLite's own backup (safe while the app is running) as  <DEST>\\db\\gc_app_YYYY-MM-DD.db
  and the last KEEP_DAYS copies are kept.
Run by backup.bat (also scheduled daily by Windows Task Scheduler).
"""
import os, sys, shutil, sqlite3, subprocess, datetime

SRC = os.path.dirname(os.path.abspath(__file__))
DEST = r"D:\OneDrive - P.B.L TRANSPORT CORPORATION PRIVATE LIMITED\GC follow up App\Daily Backup"
KEEP_DAYS = 14


def log(msg):
    line = "%s  %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        with open(os.path.join(SRC, "backup.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def main():
    if not os.path.isdir(os.path.dirname(DEST)):
        log("ERROR: OneDrive folder not found: " + os.path.dirname(DEST))
        return 1
    latest, dbdir = os.path.join(DEST, "latest"), os.path.join(DEST, "db")
    os.makedirs(latest, exist_ok=True)
    os.makedirs(dbdir, exist_ok=True)

    # 1) database: consistent copy even while the server is writing
    day = datetime.date.today().isoformat()
    target = os.path.join(dbdir, "gc_app_%s.db" % day)
    tmp = target + ".part"
    try:
        s = sqlite3.connect(os.path.join(SRC, "gc_app.db"), timeout=60)
        d = sqlite3.connect(tmp)
        with d:
            s.backup(d)
        ok = d.execute("PRAGMA integrity_check").fetchone()[0]
        s.close()
        d.close()
        if ok != "ok":
            raise RuntimeError("integrity_check: " + str(ok))
        os.replace(tmp, target)
        log("database saved: %s (%d KB)" % (os.path.basename(target), os.path.getsize(target) // 1024))
    except Exception as e:
        log("ERROR database backup failed: %s" % e)
        try:
            os.remove(tmp)
        except Exception:
            pass
        return 1
    # keep only the last KEEP_DAYS daily copies
    old = sorted(f for f in os.listdir(dbdir) if f.startswith("gc_app_") and f.endswith(".db"))[:-KEEP_DAYS]
    for f in old:
        try:
            os.remove(os.path.join(dbdir, f))
        except Exception:
            pass

    # 2) code, config, certs, uploads: mirror (robocopy ships with Windows)
    cmd = ["robocopy", SRC, latest, "/MIR", "/R:1", "/W:1", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
           "/XD", "__pycache__", "ewb_cache", ".git", "tools",
           "/XF", "gc_app.db", "gc_app.db-wal", "gc_app.db-shm", "server.log", "tunnel.log", "backup.log", "*.pyc"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode >= 8:         # robocopy: 0-7 = success codes, 8+ = failures
        log("ERROR files copy failed (robocopy code %d)" % r.returncode)
        return 1
    log("files mirrored to 'latest' (robocopy code %d)" % r.returncode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
