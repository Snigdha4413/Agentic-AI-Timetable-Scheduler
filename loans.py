"""Borrowing another department's room, with an admin's approval.

With the real sheets each class may use only its own rooms. When a class
still cannot be placed, `suggest` looks for rooms of OTHER departments
that are free at a time the class could otherwise take, and says whose
room it is. Nothing is borrowed until an admin approves: `approve`
records (department, room); from then on that department's classes may
use the room, but only after their own rooms are full. `place_leftovers`
then fits the waiting classes into the timetable without moving anyone.
"""
from collections import defaultdict
from datetime import datetime

from sqlalchemy import delete, insert

import db
import solver
from board import Board
from constants import DAYS, TT_HOURS


def _owners(engine):
    """room id -> 'Data Science, AI' (departments the room is allocated to)."""
    out = defaultdict(list)
    for r in db.q(engine, """select dr.room_id, d.name from department_rooms dr
                             join departments d on d.id = dr.department_id order by d.name"""):
        out[r["room_id"]].append(r["name"])
    labels = {r["id"]: (r["owner_label"] or "").strip() for r in db.q(engine, "select id, owner_label from rooms")}
    res = {}
    for rid, label in labels.items():
        depts = ", ".join(out.get(rid, [])) or "no department"
        res[rid] = f"{depts} ({label})" if label and label.lower() not in depts.lower() else depts
    return res


def suggest(engine, p, rows):
    """Rooms worth borrowing for the classes that are still unplaced.
    -> (suggestions, stuck). Each suggestion: department, room, whose room it
    is, the classes it would let in and when it is free for them. `stuck`
    lists classes that no borrowed room would help (the students or the
    teacher have no free time left), with the reason."""
    b = Board(p).load_rows(rows)
    solver.reserve_lunch(p, b)
    owners = _owners(engine)
    rooms = {r["id"]: r for r in p.rooms}
    by_pair = {}
    stuck, reasons = [], None
    for s in p.sessions:
        if s["id"] in b.time:
            continue
        times = [(d, h) for d in DAYS for h in TT_HOURS
                 if h + s["dur"] <= TT_HOURS[-1] + 1 and b.why_not(s, d, h, check_room=False) is None]
        g = p.groups[s["group"]]
        what = f"{g['code']} · {s['subject']}"
        if not times:
            if reasons is None:
                reasons = {u["session"]["id"]: u["reason"] for u in solver.unplaced_reasons(p, b)}
            why = reasons.get(s["id"], "")
            stuck.append(dict(session=what, teacher=p.teachers[s["teacher"]]["name"], why=why))
            continue
        mine = p.own_room_ids(s) | p.loan_ids(s) if p.room_rule == "own" else set()
        kind = "lab" if s["kind"] == "lab" else "classroom"
        dept = p.groups[p.root(s["group"])]["dept"]
        for r in p.rooms:
            if r["kind"] != kind or r["id"] in mine or solver.seats(r, p.seat_slack) < s["size"]:
                continue
            free = [(d, h) for d, h in times
                    if all((r["id"], d, h + k) not in b.r_busy and (r["id"], d, h + k) not in p.blocked
                           for k in range(s["dur"]))]
            if not free:
                continue
            key = (dept, r["id"])
            e = by_pair.setdefault(key, dict(dept_id=dept, department=p.depts.get(dept, "?"),
                                             room_id=r["id"], room=r["name"], capacity=r["capacity"],
                                             owner=owners.get(r["id"], "no department"),
                                             label=r.get("owner_label") or "", sessions=[], when=set()))
            e["sessions"].append(what)
            e["when"].update(free[:3])
    out = []
    for e in by_pair.values():
        e["count"] = len(e["sessions"])
        e["when"] = ", ".join(f"{d} {h}:00" for d, h in sorted(e["when"], key=lambda x: (DAYS.index(x[0]), x[1]))[:4])
        out.append(e)
    # most helpful first; between equals, a room nobody owns before someone's
    out.sort(key=lambda e: (-e["count"], not e["owner"].startswith("no department"),
                            rooms[e["room_id"]]["capacity"]))
    # keep the 5 best rooms per department so the list stays readable
    seen, short = defaultdict(int), []
    for e in out:
        if seen[e["dept_id"]] < 5:
            short.append(e)
            seen[e["dept_id"]] += 1
    return short, stuck


def approve(engine, pairs, user):
    """pairs: [(department id, room id)]"""
    with engine.begin() as c:
        have = {(r.department_id, r.room_id) for r in c.execute(
            db.room_loans.select())}
        for dept, room in pairs:
            if (dept, room) not in have:
                c.execute(insert(db.room_loans).values(department_id=dept, room_id=room,
                                                       approved_by=user, at=datetime.now()))
    db.log(engine, user, "approve room loan", pairs)


def revoke(engine, dept, room, user):
    with engine.begin() as c:
        c.execute(delete(db.room_loans).where(db.room_loans.c.department_id == dept,
                                              db.room_loans.c.room_id == room))
    db.log(engine, user, "revoke room loan", (dept, room))


def current(engine):
    return db.q(engine, """select l.department_id, l.room_id, d.name as department, r.name as room,
                                  l.approved_by, l.at
                           from room_loans l join departments d on d.id = l.department_id
                           join rooms r on r.id = l.room_id order by d.name, r.name""")


def place_leftovers(p, rows, seed=0):
    """Fit sessions that are not yet in `rows` without moving anything that
    is placed (rooms just approved are now among their options). -> new rows."""
    b = Board(p).load_rows(rows)
    b.teacher_days = defaultdict(set)
    for sid, (d, _) in b.time.items():
        b.teacher_days[b.sess[sid]["teacher"]].add(d)
    solver.reserve_lunch(p, b)
    waiting = [s for s in p.sessions if s["id"] not in b.time]
    blocks = defaultdict(list)
    for s in waiting:
        if s.get("block"):
            blocks[s["block"], s["meta"]].append(s)
    for (_, _), subs in blocks.items():                   # an elective hour: all options together
        for d in DAYS:
            done = False
            for h in TT_HOURS:
                put = []
                for s in sorted(subs, key=lambda s: -s["size"]):
                    if b.why_not(s, d, h):
                        break
                    b.place(s["id"], d, h, b.best_room(s, d, h))
                    put.append(s["id"])
                if len(put) == len(subs):
                    done = True
                    break
                for x in put:
                    b.remove(x)
            if done:
                break
    for s in sorted((s for s in waiting if not s.get("block")), key=lambda s: (s["kind"] != "lab", -s["size"])):
        best = None
        for d in DAYS:
            for h in TT_HOURS:
                if b.why_not(s, d, h) is None:
                    sc = solver._slot_score(p, b, s, d, h)
                    if best is None or sc < best[0]:
                        best = (sc, d, h)
        if best:
            b.place(s["id"], best[1], best[2], b.best_room(s, best[1], best[2]))
            b.teacher_days[s["teacher"]].add(best[1])
    return solver.board_rows(p, b)
