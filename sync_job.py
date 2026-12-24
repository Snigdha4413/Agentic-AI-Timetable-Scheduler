"""Checks the linked college workbooks once and exits. Run on a timer (see
.github/workflows/sync.yml), so changes arrive even when nobody has the app open.
Needs DATABASE_URL, and the Google settings if the files are not public."""
import os
import sys

import db
import livesheets
import mirror

if not os.environ.get("DATABASE_URL"):
    sys.exit("DATABASE_URL is not set: the job would only see an empty local database.")
engine = db.get_engine()
db.init_db(engine)
results = livesheets.check_all(engine, minutes=4, user="timer")
for r in results:
    print(f"{r['kind']}: {r['status']}. Applied {r['applied']}, rejected {r['rejected']}.")
for line in mirror.refresh(engine):
    print(line)
sys.exit(1 if any(r["status"] == "error" for r in results) else 0)
