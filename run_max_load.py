"""Max-load test on the committee's four real workbooks, from the command line.

Same steps as the app (Data > MPSTME sheets, then Generate timetable):
  import the four sheets -> feasibility check -> first pass -> CP-SAT polish
  -> agents negotiate (Expected SARSA and Q-learning, from the same start)
  -> approve every suggested room loan -> place the leftovers -> safe suggested moves
  -> repeat (borrow, moves, CP-SAT fill) until nothing more fits -> audit.

Usage (from the college-timetable folder; the four files in any order):
  python run_max_load.py LOAD.xlsx FACULTY.xlsx CR.xlsx LAB.xlsx [out.db] [polish_seconds] [agent_rounds]

The timetable from the better agent, after borrowing, is saved in out.db
(default max_load.db). To view it: copy it to college.db and run the app.
"""
import json
import os
import sys
import time
import warnings
from collections import Counter

warnings.filterwarnings("ignore")
import agents
import db
import loans
import real_import
import solver
import suggest
import validate
from board import Board

files = [a for a in sys.argv[1:] if a.lower().endswith(".xlsx")]
rest = [a for a in sys.argv[1:] if not a.lower().endswith(".xlsx")]
dbfile = next((a for a in rest if a.endswith(".db")), "max_load.db")
nums = [int(a) for a in rest if a.isdigit()]
polish = nums[0] if len(nums) > 0 else 60
rounds = nums[1] if len(nums) > 1 else 150

found, problems = real_import.sort_uploads(files)
if problems:
    print("Problems with the files:")
    for x in problems:
        print("  -", x)
    sys.exit(1)

KEYS = ("placed_hours", "total_hours", "preference", "fairness_min", "own_room_share",
        "home_room_share", "gaps", "penalty")


def short(sc):
    return {k: sc[k] for k in KEYS if k in sc}


def unplaced_by(p, rows):
    un = solver.unplaced_reasons(p, Board(p).load_rows(rows))
    by = Counter()
    for u in un:
        s = u["session"]
        by[p.groups[p.root(s["group"])]["code"]] += s["dur"]
    return un, by


if os.path.exists(dbfile):
    os.remove(dbfile)
engine = db.get_engine(f"sqlite:///{dbfile}")
db.init_db(engine)

print("1. Importing the four sheets")
data = real_import.read_all(found["load"], found["faculty"], found["cr"], found["lab"])
print("  ", real_import.summary(data))
print("   fixes on:", {k: v for k, v in real_import.FIXES.items()})
for topic in ("Copied semesters", "Class sizes", "Teachers"):
    for line in data.notes.get(topic, [])[:4]:
        print(f"   [{topic}] {line[:150]}")
real_import.save(engine, data)

p = solver.load_problem(engine)
print(f"\n2. Problem: {len(p.groups)} groups, {len(p.teachers)} teachers, "
      f"{sum(s['dur'] for s in p.sessions)} class hours, {len(p.rooms)} rooms, room rule '{p.room_rule}'")
feas = solver.check_feasible(p)
print(f"   feasibility: {len(feas)} issue(s)")
for x in feas[:6]:
    print("    -", x[:150])

stages = []
t0 = time.time()
b = solver.construct(p, seed=0)
base = solver.board_rows(p, b)
stages.append(("first pass", time.time() - t0, validate.score(p, base)))
if polish and not solver.CP_SAT_ERROR:
    t0 = time.time()
    solver.improve(p, b, polish, workers=2)
    base = solver.board_rows(p, b)
    stages.append(("CP-SAT polish", time.time() - t0, validate.score(p, base)))

results = {}
for algo in ("expected_sarsa", "q_learning"):
    t0 = time.time()
    rows, rep = agents.negotiate(p, base, rounds=rounds, algo=algo, seed=0)
    sc = validate.score(p, rows)
    results[algo] = rows
    stages.append((f"agents: {algo}", time.time() - t0, sc))
best = min(results, key=lambda a: (-validate.score(p, results[a])["placed_hours"],
                                   validate.score(p, results[a])["penalty"]))
rows = results[best]

# borrowing: approve every room the app suggests, then fit the leftovers (twice)
t0 = time.time()
approved = 0
for _ in range(2):
    sug, stuck = loans.suggest(engine, p, rows)
    pairs = [(s["dept_id"], s["room_id"]) for s in sug]
    if not pairs:
        break
    loans.approve(engine, pairs, "max-load test")
    approved += len(pairs)
    p = solver.load_problem(engine)
    rows = loans.place_leftovers(p, rows)
stages.append((f"borrowing ({approved} loans)", time.time() - t0, validate.score(p, rows)))

# moves the suggestion engine proves safe: shift one or two classes so a waiting one fits
t0 = time.time()
rows, made = suggest.rescue_pass(p, rows, rounds=3)
stages.append((f"suggested moves ({len(made)})", time.time() - t0, validate.score(p, rows)))

# repeat until nothing more fits: borrow, fit leftovers, safe moves, CP-SAT re-plans the sections
# around what is still waiting (everything placed stays placed, every rule is kept)
t0 = time.time()
p, rows, log = suggest.fill_to_max(engine, p, rows, fill_seconds=max(60, polish * 2), cycles=4)
approved += sum(c["loans"] for c in log)
stages.append((f"fill to max ({len(log)} cycles)", time.time() - t0, validate.score(p, rows)))

print("\n3. Results")
for name, secs, sc in stages:
    pct = 100 * sc["placed_hours"] / max(1, sc["total_hours"])
    print(f"   {name:28s} {secs:6.1f}s  placed {sc['placed_hours']}/{sc['total_hours']} ({pct:.1f}%)  "
          f"pref {sc['preference']}  own rooms {sc['own_room_share']}%  gaps {sc['gaps']}  "
          f"penalty {sc['penalty']}")
print(f"   better agent: {best}")
errors = validate.audit(p, rows)
un, by = unplaced_by(p, rows)
print(f"   audit violations: {len(errors)}")
for e in errors[:10]:
    print("    !", e)
print(f"   still unplaced: {len(un)} sessions, {sum(by.values())} hours")
for code, h in by.most_common(15):
    print(f"     {h:3d} h  {code}")

json.dump(dict(stages=[(n, round(s, 1), short(sc)) for n, s, sc in stages], best=best,
               loans=approved, feasibility=feas, errors=errors,
               unplaced=[dict(cls=p.groups[p.root(u['session']['group'])]['code'],
                              subject=u["session"]["subject"], hours=u["session"]["dur"],
                              why=u["reason"]) for u in un]),
          open(dbfile + ".result.json", "w"), indent=1, default=str)
db.replace_placements(engine, rows, "generated", ["generated", "sheet", "manual"])
print(f"\n   saved the timetable in {dbfile}; details in {dbfile}.result.json")
