"""The new full-load engine on the committee's four workbooks, from the command line.

  python run_full_load.py LOAD.xlsx FACULTY.xlsx CR.xlsx LAB.xlsx [out.db] [seconds] [seed]

Imports, builds, checks with two separate checkers, saves to out.db (default full_load.db).
`run_max_load.py` is the older chain, kept for comparison.
"""
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore")
import db
import fullload
import loans
import real_import
import solver
import validate
import versions

files = [a for a in sys.argv[1:] if a.lower().endswith(".xlsx")]
rest = [a for a in sys.argv[1:] if a not in files]
out = next((a for a in rest if a.endswith(".db")), "full_load.db")
nums = [int(a) for a in rest if a.isdigit()] + [None, None]
found, problems = real_import.sort_uploads(files)
if problems:
    sys.exit("\n".join(problems))
if os.path.exists(out):
    os.remove(out)
engine = db.get_engine(f"sqlite:///{out}")
db.init_db(engine)
print(real_import.save(engine, real_import.read_all(found["load"], found["faculty"], found["cr"], found["lab"])))
p = solver.load_problem(engine)
c = fullload.own_room_ceiling(p)
if c:
    print(f"Own rooms can hold at most {c['ceiling']} of {c['total']} hours. Short:",
          ", ".join(f"{d} {k} {h} h" for d, k, h in c["short"]))
t0 = time.time()
r = fullload.place(p, nums[0] or 90, seed=nums[1] or 0, owners=loans._owners(engine))
q = fullload.with_loans(p, r.loans)
sc = validate.score(q, r.rows)
print(f"Built in {time.time() - t0:.0f} s: {r.stats}")
print({k: sc[k] for k in ("preference", "home_room_share", "gaps", "penalty")})
print("Rule violations:", len(validate.audit(q, r.rows)))
loans.approve(engine, [(x["dept_id"], x["room_id"]) for x in r.loans], "command line")
print("Published:", versions.publish(engine, r.rows, "command line"))
for s in r.waiting:
    print("  no place:", p.groups[s["group"]]["code"], s["subject"])
