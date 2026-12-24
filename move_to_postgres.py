"""Copies everything in a local college.db into the hosted Postgres database, once.

  set DATABASE_URL=postgresql://...        (PowerShell: $env:DATABASE_URL="postgresql://...")
  python move_to_postgres.py college.db

Stops if the hosted database already holds a timetable, unless you add --replace.
"""
import os
import sys

import db
import versions

args = [a for a in sys.argv[1:] if not a.startswith("--")]
if not args or not os.path.exists(args[0]):
    sys.exit("Say which file to copy: python move_to_postgres.py college.db")
url = os.environ.get("DATABASE_URL", "")
if not url.startswith("postgres"):
    sys.exit("Set DATABASE_URL to the hosted Postgres address first.")
src, dst = db.get_engine("sqlite:///" + args[0]), db.get_engine(url)
db.init_db(src)
db.init_db(dst)
have = db.q(dst, "select (select count(*) from rooms) + (select count(*) from teaching_load) as n")[0]["n"]
if have and "--replace" not in sys.argv:
    sys.exit("The hosted database already has data. Add --replace to overwrite ALL of it.")
order = [t for t in db.md.sorted_tables]
with dst.begin() as c:
    counts = versions.copy_tables(src, c, order)
for t, n in counts.items():
    now = db.q(dst, f"select count(*) as n from {t}")[0]["n"]
    print(f"{t:18s} {n:6d} copied" + ("" if n == now else f"  BUT {now} arrived!"))
print("Done. The app will use this database as soon as DATABASE_URL is in its secrets.")
