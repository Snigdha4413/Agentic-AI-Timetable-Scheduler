"""Headless run of the whole pipeline on the real MPSTME data, same steps as the
app's Generate page: rooms -> inputs -> check -> construct -> CP-SAT -> agents -> audit.

Usage (from the repo folder):
  python run_max_load.py CR.xlsx LAB.xlsx inputs.xlsx out.db [polish_seconds] [rounds]
"""
import json
import os
import re
import sys
import time
from collections import Counter

import db
import importer
import solver
import templates
import validate
import agents
from board import Board

# ---------------------------------------------------------------- your fixes
ADD_ROOMS_FROM_CR_DETAILS = True       # rooms listed only in the 'CR details' tab get added
# Open electives pinned to the sheet's slots (hour = start hour, 16 = 4 PM).
# OE III: Mon 4-6 + Tue 4-5 (theory); OE IV: Thu 4-6 + Fri 4-5. Set to {} to let the app choose.
FIXED_BLOCK_SLOTS = {
    "OE III": {("Mon", 16), ("Mon", 17), ("Tue", 16)},
    "OE IV": {("Thu", 16), ("Thu", 17), ("Fri", 16)},
}

cr, lab, inputs, dbfile = sys.argv[1:5]
polish = int(sys.argv[5]) if len(sys.argv) > 5 else 60
rounds = int(sys.argv[6]) if len(sys.argv) > 6 else 150
if os.path.exists(dbfile):
    os.remove(dbfile)
engine = db.get_engine(f"sqlite:///{dbfile}")
db.init_db(engine)

print("1. Room workbooks")
for path, fn in ((cr, importer.parse_classrooms), (lab, importer.parse_labs)):
    res = fn(path, 2027)
    if ADD_ROOMS_FROM_CR_DETAILS and fn is importer.parse_classrooms:
        import openpyxl
        have = {r["name"] for r in res.rooms}
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        if "CR details" in wb.sheetnames:
            for row in wb["CR details"].iter_rows(values_only=True):
                cells = [str(v).strip() if v is not None else "" for v in row]
                i = next((k for k, v in enumerate(cells) if re.match(r"E\.(CR|TR)\.\d+", v)), None)
                if i is None or cells[i] in have or i + 1 >= len(cells):
                    continue
                try:
                    cap = int(float(cells[i + 1]))
                except ValueError:
                    continue
                res.rooms.append(dict(name=cells[i], kind="classroom", capacity=cap,
                                      room_type=(cells[i + 2] if i + 2 < len(cells) else "").upper(),
                                      floor=importer._floor(cells[i + 3] if i + 3 < len(cells) else ""),
                                      owner_label="", lab_type=None))
                have.add(cells[i])
                print(f"   + added {cells[i]} ({cap} seats) from CR details")
    print("  ", os.path.basename(path), importer.load_into_db(engine, res))

print("2. Classes and teachers")
problems = templates.load_workbook_into_db(engine, inputs)
if problems:
    print("   input problems:"); [print("    -", x) for x in problems[:40]]
    sys.exit(1)
p = solver.load_problem(engine)
if FIXED_BLOCK_SLOTS:
    _orig_hard_ok = p.hard_ok

    def _hard_ok(s, day, h, _o=_orig_hard_ok):
        allowed = FIXED_BLOCK_SLOTS.get(s.get("block"))
        if allowed is not None and (day, h) not in allowed:
            return False
        return _o(s, day, h)
    p.hard_ok = _hard_ok
    # The faculty sheet already shows OE teachers busy in their OE slot (that cell IS the
    # elective), so free those slots for them instead of treating them as a clash.
    freed = 0
    for s in p.sessions:
        allowed = FIXED_BLOCK_SLOTS.get(s.get("block"))
        tp = p.tpref.get(s["teacher"])
        if allowed and tp and tp.get("off"):
            before = len(tp["off"])
            tp["off"] -= {(d, h + k) for d, h in allowed for k in range(s["dur"])}
            freed += before - len(tp["off"])
    print(f"   freed {freed} faculty-sheet busy hours that were the open electives themselves")
    print("   open electives pinned:", {k: sorted(v) for k, v in FIXED_BLOCK_SLOTS.items()})
hours = sum(s["dur"] for s in p.sessions)
print(f"   {len(p.groups)} groups, {len(p.teachers)} teachers, {len(p.sessions)} sessions, "
      f"{hours} session-hours, {len(p.rooms)} rooms")

print("3. Feasibility check")
feas = solver.check_feasible(p)
for x in feas[:30]:
    print("   -", x)
print(f"   {len(feas)} issue(s)")

t0 = time.time()
b = solver.construct(p, seed=0)
rows = solver.board_rows(p, b)
stages = [("construct", round(time.time() - t0, 1), validate.score(p, rows))]
if polish and not solver.CP_SAT_ERROR:
    t0 = time.time()
    solver.improve(p, b, polish, workers=2)
    rows = solver.board_rows(p, b)
    stages.append(("cp-sat", round(time.time() - t0, 1), validate.score(p, rows)))
if rounds:
    t0 = time.time()
    rows, rep = agents.negotiate(p, rows, rounds=rounds, seed=0)
    stages.append(("agents", round(time.time() - t0, 1), validate.score(p, rows)))

print("4. Results")
for name, secs, sc in stages:
    print(f"   {name:10s} {secs:6}s  " + json.dumps({k: v for k, v in sc.items()
                                                    if not isinstance(v, (list, dict))}))
errors = validate.audit(p, rows)
unplaced = solver.unplaced_reasons(p, Board(p).load_rows(rows))
placed_keys = {r.get("key") for r in rows} if rows and isinstance(rows[0], dict) else set()
print(f"   audit violations: {len(errors)}")
for e in errors[:10]:
    print("    !", e)
print(f"   unplaced sessions: {len(unplaced)}")
for u in unplaced[:3]: print("    sample:", u)
why = Counter()
for u in unplaced:
    why[str(u.get("reason", u) if isinstance(u, dict) else u)[:140]] += 1
for k, v in why.most_common(25):
    print(f"    {v:4d} x {k}")
json.dump(dict(feasibility=feas, unplaced=[str(u) for u in unplaced], errors=errors,
               stages=[(n, s, {k: v for k, v in sc.items() if not isinstance(v, (list, dict))})
                       for n, s, sc in stages]),
          open(dbfile + ".result.json", "w"), indent=1, default=str)
db.replace_placements(engine, rows, "generated", ["generated", "sheet", "manual"])
print("   saved draft timetable into", dbfile)
