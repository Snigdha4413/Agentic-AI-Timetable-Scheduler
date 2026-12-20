"""Independent check of a finished timetable against the college rules.

Reads the published timetable straight from the database and tests every
rule with its own code. It does NOT use solver.py or validate.py, so it is a
second opinion on the app's own audit. Works on SQLite and Postgres.

Usage:  python check_timetable.py college.db        (or from the app: Report > Cross-check)
"""
import re
import sys
from collections import defaultdict

from sqlalchemy import create_engine, text


def run_checks(engine):
    """-> dict(rules=[(rule, checks, [problems])], sheet_clashes, saturday, sunday, info)."""
    def Q(sql):
        with engine.connect() as c:
            return [dict(r._mapping) for r in c.execute(text(sql))]

    setting = {r["key"]: r["value"] for r in Q("select key, value from settings")}
    tol = float(setting.get("seat_tolerance", 0) or 0) / 100
    lunch_years = int(setting.get("lunch_years", 0) or 0)
    max_daily = int(float(setting.get("teacher_max_daily", 0) or 0))
    max_run = int(float(setting.get("teacher_max_run", 0) or 0))
    tba_away = {"weekdays": {"Sat", "Sun"}, "mon_sat": {"Sun"}}.get(setting.get("tba_days", "any"), set())
    rooms = {r["id"]: r for r in Q("select * from rooms")}
    groups = {g["id"]: g for g in Q("select * from class_groups")}
    teachers = {t["id"]: t for t in Q("select * from teachers")}
    load = {l["id"]: l for l in Q("select * from teaching_load")}
    tprefs = {t["teacher_id"]: t for t in Q("select * from teacher_prefs")}
    dept_rooms = defaultdict(set)
    for r in Q("select * from department_rooms"):
        dept_rooms[r["department_id"]].add(r["room_id"])
    grp_rooms = defaultdict(set)
    for r in Q("select * from group_rooms"):
        grp_rooms[r["group_id"]].add(r["room_id"])
    loans = defaultdict(set)
    for r in Q("select * from room_loans"):
        loans[r["department_id"]].add(r["room_id"])
    reserved = {(r["group_id"], r["day"], r["hour"]): r["label"] for r in Q("select * from reserved")}
    P = Q("select * from placements where source in ('generated', 'fixed', 'manual')")
    gen = [x for x in P if x["source"] != "fixed"]
    fixed = [x for x in P if x["source"] == "fixed"]

    root = lambda g: g if not groups[g]["parent_id"] else root(groups[g]["parent_id"])
    kids = defaultdict(list)
    for g in groups.values():
        if g["parent_id"]:
            kids[g["parent_id"]].append(g["id"])
    leaves_of = lambda g: [g] if not kids[g] else [x for k in kids[g] for x in leaves_of(k)]
    name = lambda x: f"{groups[x['group_id']]['code']} {x['subject']} ({x['day']} {x['hour']}:00, {rooms[x['room_id']]['name']})"

    lab_ids = {i for i, r in rooms.items() if r["kind"] == "lab"}
    _served = defaultdict(lambda: defaultdict(int))
    for l in load.values():
        if l["service_dept_id"]:
            _served[groups[root(l["group_id"])]["department_id"]][l["service_dept_id"]] += l["hours"]


    def lab_home_labs(dept):
        for other in sorted(_served[dept], key=_served[dept].get, reverse=True):
            if dept_rooms[other] & lab_ids:
                return dept_rooms[other] & lab_ids
        return set()


    problems = defaultdict(list)
    checked = defaultdict(int)


    def flag(rule, text):
        problems[rule].append(text)


    def load_of(x):
        m = re.match(r"L(\d+)\.", x["session_key"] or "")
        return load.get(int(m.group(1))) if m else None


    # 1. teaching hours 8 AM - 6 PM
    for x in gen:
        checked["1 Within 8 AM - 6 PM"] += 1
        if not 8 <= x["hour"] <= 17:
            flag("1 Within 8 AM - 6 PM", name(x))

    # 2. no room double-booked (fixed open-elective bookings included)
    by_room = defaultdict(set)
    for x in P:
        by_room[x["room_id"], x["day"], x["hour"]].add(x["session_key"] or f"fixed{x['id']}")
    for k, v in by_room.items():
        checked["2 No room double-booked"] += 1
        if len(v) > 1:
            flag("2 No room double-booked", f"{rooms[k[0]]['name']} {k[1]} {k[2]}:00 has {len(v)} classes")

    # 3. no teacher in two places
    by_t = defaultdict(set)
    for x in P:
        if x["teacher_id"]:
            by_t[x["teacher_id"], x["day"], x["hour"]].add(x["session_key"] or f"fixed{x['id']}")
    fixed_only = defaultdict(int)
    for x in fixed:
        if x["teacher_id"]:
            fixed_only[x["teacher_id"], x["day"], x["hour"]] += 1
    sheet_clashes = []
    for k, v in by_t.items():
        checked["3 No teacher in two places"] += 1
        if len(v) > 1:
            what = f"{teachers[k[0]]['name']} {k[1]} {k[2]}:00 has {len(v)} classes"
            if fixed_only[k] == len(v):                 # all of them are bookings copied from the OE tab
                sheet_clashes.append(what)
            else:
                flag("3 No teacher in two places", what)

    # 4. no student group in two places (a division's class and its batch's lab overlap;
    #    options of one elective block run together on purpose)
    occ = defaultdict(set)
    for x in gen:
        slot = ("block", x["block"]) if x["block"] else ("s", x["session_key"])
        for leaf in leaves_of(x["group_id"]):
            occ[leaf, x["day"], x["hour"]].add(slot)
    for k, v in occ.items():
        checked["4 No class in two places"] += 1
        if len(v) > 1:
            flag("4 No class in two places", f"{groups[k[0]]['code']} {k[1]} {k[2]}:00 has {len(v)} classes")

    # 5. room big enough (with the college's seat tolerance)
    for x in gen:
        l = load_of(x)
        size = (l["students"] if l and l["block"] and l["students"] else groups[x["group_id"]]["size"])
        checked["5 Room big enough"] += 1
        if rooms[x["room_id"]]["capacity"] * (1 + tol) + 1e-9 < size:
            flag("5 Room big enough", f"{name(x)}: {size} students, {rooms[x['room_id']]['capacity']} seats")

    # 6. labs in labs, lectures in classrooms; a lab is 2 consecutive hours in one room
    sess = defaultdict(list)
    for x in gen:
        sess[x["session_key"]].append(x)
        checked["6 Right kind of room"] += 1
        want = "lab" if x["kind"] == "lab" else "classroom"
        if rooms[x["room_id"]]["kind"] != want:
            flag("6 Right kind of room", f"{name(x)} is a {x['kind']} in a {rooms[x['room_id']]['kind']}")
    for k, xs in sess.items():
        checked["7 Labs are 2 hours together"] += 1
        if xs[0]["kind"] == "lab":
            hrs = sorted(x["hour"] for x in xs)
            if len(xs) != 2 or len({x['day'] for x in xs}) > 1 or len({x['room_id'] for x in xs}) > 1 \
                    or hrs[1] - hrs[0] != 1:
                flag("7 Labs are 2 hours together", f"{name(xs[0])}: {len(xs)} hour(s) {hrs}")

    # 8. own rooms: a lecture in a classroom allocated to its division, a lab in its own
    #    department's or the teaching department's labs, or a room an admin approved to borrow
    for x in gen:
        g = groups[x["group_id"]]
        r = groups[root(x["group_id"])]
        l = load_of(x)
        ok = grp_rooms[r["id"]] | loans[r["department_id"]]
        if x["kind"] == "lab":
            ok |= dept_rooms[r["department_id"]] & lab_ids
            if not dept_rooms[r["department_id"]] & lab_ids:   # no labs of its own: the labs of the
                ok |= lab_home_labs(r["department_id"])         # department that teaches most of its courses
            if l and l["service_dept_id"]:
                ok |= dept_rooms[l["service_dept_id"]]
        elif x["block"]:                                       # elective options: any classroom of the department
            ok |= {rid for g2 in groups.values() if g2["department_id"] == r["department_id"]
                   and not g2["parent_id"] for rid in grp_rooms[g2["id"]]}
        checked["8 Own rooms or approved loan"] += 1
        if x["room_id"] not in ok:
            flag("8 Own rooms or approved loan", name(x))

    # 9. teacher availability (core faculty Mon-Fri, their hours; visiting faculty weekends)
    for x in P:
        if not x["teacher_id"] or x["source"] == "fixed":
            continue
        tp = tprefs.get(x["teacher_id"]) or {}
        days = set((tp.get("unavailable_days") or "").split(",")) - {""}
        if tp.get("kind") == "tba":
            days |= tba_away
        hours = set((tp.get("unavailable_hours") or "").split(",")) - {""}
        checked["9 Teacher available"] += 1
        if x["day"] in days or f"{x['day']}-{x['hour']}" in hours:
            flag("9 Teacher available", f"{teachers[x['teacher_id']]['name']}: {name(x)} "
                                        f"({tp.get('kind') or ''})")

    # 10. open-elective hours kept free for classes that take an open elective
    for x in gen:
        checked["10 Open-elective hours kept free"] += 1
        for leaf in [root(x["group_id"])]:
            if (leaf, x["day"], x["hour"]) in reserved:
                flag("10 Open-elective hours kept free", f"{name(x)} during {reserved[leaf, x['day'], x['hour']]}")

    # 11. never more hours than the teaching load asks for
    placed = defaultdict(int)
    for x in gen:
        l = load_of(x)
        if l:
            placed[l["id"]] += 1
    for lid, n in placed.items():
        checked["11 Hours match the load"] += 1
        if n > load[lid]["hours"]:
            flag("11 Hours match the load", f"{groups[load[lid]['group_id']]['code']} {load[lid]['subject']}: "
                                            f"{n} h placed, {load[lid]['hours']} h asked")

    # 12. lunch: years 1..lunch_years get a free hour (12, 1 or 2) every day they have class
    days_of = defaultdict(set)
    for (leaf, d, h) in occ:
        days_of[leaf].add(d)
    for leaf, ds in days_of.items():
        g = groups[root(leaf)]
        if not lunch_years or (g["year"] or 9) > lunch_years:
            continue
        for d in ds:
            checked["12 Lunch hour for years 1-2"] += 1
            busy = {h for h in (12, 13, 14) if (leaf, d, h) in occ or (root(leaf), d, h) in reserved}
            if len(busy) == 3:
                flag("12 Lunch hour for years 1-2", f"{groups[leaf]['code']} on {d}")

    # 13. teacher workload: at most max_daily hours a day and max_run back to back
    t_day = defaultdict(set)
    for x in P:
        if x["teacher_id"]:
            t_day[x["teacher_id"], x["day"]].add(x["hour"])
    for (t, d), hrs in t_day.items():
        if not (max_daily or max_run):
            break
        checked["13 Teacher workload per day"] += 1
        hs, run, best, prev = sorted(hrs), 0, 0, None
        for h in hs:
            run = run + 1 if prev is not None and h == prev + 1 else 1
            best, prev = max(best, run), h
        if (max_daily and len(hs) > max_daily) or (max_run and best > max_run):
            flag("13 Teacher workload per day", f"{teachers[t]['name']} {d}: {len(hs)} h, {best} in a row")

    # 14. online courses (Coursera, NPTEL, SWAYAM, MOOC) take no room
    for x in gen:
        checked["14 No room for online courses"] += 1
        if re.search(r"\b(coursera|nptel|swayam|mooc)\b", x["subject"] or "", re.I):
            flag("14 No room for online courses", name(x))

    sun = sum(1 for x in gen if x["day"] == "Sun")
    sat = sum(1 for x in gen if x["day"] == "Sat")
    rules = [(r, checked[r], problems[r]) for r in sorted(checked, key=lambda r: int(r.split()[0]))]
    return dict(rules=rules, sheet_clashes=sheet_clashes, saturday=sat, sunday=sun,
                info=dict(generated=len(gen), fixed=len(fixed), sessions=len(sess),
                          tolerance=round(tol * 100), lunch_years=lunch_years, max_daily=max_daily,
                          max_run=max_run, tba_days=setting.get("tba_days", "any")))


def main(path):
    url = path if "://" in path else f"sqlite:///{path}"
    res = run_checks(create_engine(url))
    i = res["info"]
    print(f"Rules: teacher max {i['max_daily'] or '-'} h/day, {i['max_run'] or '-'} in a row; "
          f"TBA days: {i['tba_days']}")
    print(f"Timetable: {i['generated']} class hours generated + {i['fixed']} open-elective bookings, "
          f"{i['sessions']} sessions; seat tolerance {i['tolerance']}%; lunch rule for years 1-{i['lunch_years']}")
    print()
    total = 0
    for rule, n_checks, probs in res["rules"]:
        total += len(probs)
        print(f"  {'OK  ' if not probs else 'FAIL'}  {rule:36s} {n_checks:6d} checks, {len(probs)} problem(s)")
        for t in probs[:5]:
            print("          -", t)
    print(f"\nSaturday class hours: {res['saturday']}   Sunday class hours: {res['sunday']}")
    if res["sheet_clashes"]:
        print(f"\nIn sir's OE tab itself (fixed bookings copied as they are, not made by the app): "
              f"{len(res['sheet_clashes'])} teacher clash(es)")
        for t in res["sheet_clashes"][:6]:
            print("   -", t)
    print("ALL RULES MET" if total == 0 else f"{total} PROBLEM(S) FOUND")
    return total


if __name__ == "__main__":
    sys.exit(1 if main(sys.argv[1] if len(sys.argv) > 1 else "college.db") else 0)
