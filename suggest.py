"""Ways to fit the classes that are still not in the timetable.

Borrowing a room (loans.py) is one way. This module finds the others, and
tests every idea with the Board's own rules before suggesting it, so a
suggestion never breaks a rule:

  move      one or two classes are in the way at a time that would otherwise work;
            they can move to other legal times, and then the waiting class
            fits. A pure timetable change: can be applied with one click.
  teacher   another teacher of the same department is free at a time the
            class and a room are free. A staffing decision for the HoD.
  saturday  a visiting teacher could take it on Saturday at a time the class
            and a room are free (visiting faculty are added on Data > Teachers).
  split     the division is bigger than every room it may use; split it.

`rescue_pass` applies move suggestions one after another; the agents use
the same search for their 'rescue_leftover' action.
"""
from collections import defaultdict

import solver
from board import Board
from constants import DAYS, TT_HOURS

VISITING = -1                       # a stand-in teacher with no other classes


def _slots(p, s):
    return [(d, h) for d in DAYS for h in TT_HOURS if h + s["dur"] <= solver.LAST_END]


def _blockers(b, s, d, h, most=2):
    """The placed classes (at most `most`) stopping s at (d, h), or None if
    there are more, one of them may not move, or the time is not allowed."""
    if not b.p.hard_ok(s, d, h) or not b.days_ok(s, d):
        return None
    who = set(b.conflicts(s, d, h))
    if not who and b.best_room(s, d, h) is None:          # only the rooms are full
        best = None
        for r in b.candidates(s):
            occ = {b.r_busy.get((r["id"], d, h + k)) for k in range(s["dur"])} - {None}
            if occ and (best is None or len(occ) < len(best)):
                best = occ
        who = best or set()
    if not who or len(who) > most:
        return None
    if any(x in b.fixed or b.sess[x].get("block") for x in who):
        return None
    return sorted(who)


def _best_time(b, x, avoid=None):
    """Best legal (day, hour, room) for placed-elsewhere session x, or None."""
    p, s = b.p, b.sess[x]
    best = None
    for d, h in _slots(p, s):
        if (d, h) == avoid or b.why_not(s, d, h) is not None:
            continue
        sc = solver._slot_score(p, b, s, d, h)
        if best is None or sc < best[0]:
            best = (sc, d, h)
    if best is None:
        return None
    _, d, h = best
    return d, h, b.best_room(s, d, h)


def move_plans(b, s, limit=2, most=2):
    """Ways to fit waiting session s by moving at most `most` classes out of
    its way. -> [dict(at=(d, h, room), moves=[(sid, old, new), ...])]"""
    plans = []
    if s["id"] in b.time or s.get("block") or s["id"] in b.fixed:
        return plans
    for d, h in _slots(b.p, s):
        if b.why_not(s, d, h) is None:                    # it simply fits now
            return [dict(at=(d, h, b.best_room(s, d, h)), moves=[])]
    tried = set()
    for n in range(1, most + 1):                          # one class in the way first, then two
        for d, h in _slots(b.p, s):
            xs = _blockers(b, s, d, h, most=n)
            if not xs or len(xs) != n or (tuple(xs), d, h) in tried:
                continue
            tried.add((tuple(xs), d, h))
            old = {x: (b.time[x], b.room[x]) for x in xs}
            for x in xs:
                b.remove(x)
            moved = []
            try:
                if b.why_not(s, d, h) is not None:
                    continue
                room = b.best_room(s, d, h)
                b.place(s["id"], d, h, room)
                ok = True
                for x in xs:
                    new = _best_time(b, x, avoid=old[x][0])
                    if not new or new[2] is None:
                        ok = False
                        break
                    b.place(x, *new)
                    moved.append((x, old[x], new))
                if ok:
                    plans.append(dict(at=(d, h, room), moves=moved))
            finally:
                for x, _, _ in moved:
                    b.remove(x)
                if s["id"] in b.time:
                    b.remove(s["id"])
                for x in xs:
                    b.place(x, *old[x][0], old[x][1])
            if len(plans) >= limit:
                return plans
    return plans


def apply_move(b, s, plan):
    """Apply one plan on the board, re-checking every rule. -> ok."""
    sid = s["id"]
    old = {x: (b.time[x], b.room[x]) for x, _, _ in plan["moves"]}
    for x in old:
        b.remove(x)
    done = []
    ok = b.try_place(sid, *plan["at"][:2], plan["at"][2])
    if ok:
        for x, _, new in plan["moves"]:
            if not b.try_place(x, *new):
                ok = False
                break
            done.append(x)
    if not ok:
        for x in done:
            b.remove(x)
        if sid in b.time:
            b.remove(sid)
        for x, ((d, h), r) in old.items():
            b.place(x, d, h, r)
    return ok


def rescue_pass(p, rows, rounds=2):
    """Apply move suggestions for every class still waiting. -> (rows, moves made)."""
    b = Board(p).load_rows(rows)
    solver.reserve_lunch(p, b)
    made = []
    for _ in range(rounds):
        progress = False
        waiting = sorted((s for s in p.sessions if s["id"] not in b.time and not s.get("block")),
                         key=lambda s: (s["kind"] != "lab", -s["dur"], -s["size"]))
        for s in waiting:
            for plan in move_plans(b, s, limit=1):
                if apply_move(b, s, plan):
                    made.append(_describe(p, b, s, plan))
                    progress = True
                    break
        if not progress:
            break
    return solver.board_rows(p, b), made


def _when(d, h):
    return f"{d} {h}:00"


def _describe(p, b, s, plan):
    room = {r["id"]: r["name"] for r in p.rooms}
    what = f"{p.groups[s['group']]['code']} · {s['subject']}"
    d, h, r = plan["at"]
    if not plan["moves"]:
        return dict(cls=what, kind="move", text=f"Fits now at {_when(d, h)} in {room.get(r, '?')}.")
    steps = []
    for x, ((od, oh), _), (nd, nh, nr) in plan["moves"]:
        xs = b.sess[x]
        steps.append(f"move {p.groups[xs['group']]['code']} · {xs['subject']} from {_when(od, oh)} to "
                     f"{_when(nd, nh)} ({room.get(nr, '?')})")
    text = "; ".join(steps)
    return dict(cls=what, kind="move",
                text=f"{text[0].upper() + text[1:]}; then this class fits at {_when(d, h)} in {room.get(r, '?')}.")


def _teacher_options(b, s, limit=2):
    p = b.p
    depts = {d for d in (s.get("service"), p.groups[p.root(s["group"])]["dept"]) if d}
    out = []
    for t, v in p.teachers.items():
        if t == s["teacher"] or v["dept"] not in depts or p.tkind.get(t) == "visiting":
            continue
        alt = dict(s, teacher=t)
        for d, h in _slots(p, s):
            if b.why_not(alt, d, h) is None:
                out.append((v["name"], d, h))
                break
        if len(out) >= limit:
            break
    return out


def _saturday(b, s):
    p = b.p
    alt = dict(s, teacher=VISITING)
    for h in TT_HOURS:
        if h + s["dur"] <= solver.LAST_END and b.why_not(alt, "Sat", h) is None:
            return h
    return None


def suggest_all(p, rows, per_class=3):
    """Every idea for every waiting class, each already checked against the rules.
    -> list of dict(cls, kind, text, can_apply)."""
    b = Board(p).load_rows(rows)
    solver.reserve_lunch(p, b)
    out, seen = [], set()
    reasons = {u["session"]["id"]: u["reason"] for u in solver.unplaced_reasons(p, b)}
    by_load = defaultdict(list)
    for s in p.sessions:
        if s["id"] not in b.time:
            by_load[s["load"]].append(s)
    for load, waiting in by_load.items():
        s = waiting[0]                                    # one suggestion set per course
        what = f"{p.groups[s['group']]['code']} · {s['subject']}" + \
            (f" ({len(waiting)} sessions waiting)" if len(waiting) > 1 else "")
        ideas = []
        biggest = max((solver.seats(r, p.seat_slack) for r in p.rooms
                       if r["kind"] == ("lab" if s["kind"] == "lab" else "classroom")
                       and r["id"] in ({x["id"] for x in b.candidates(dict(s, size=0))})), default=0)
        if biggest and s["size"] > biggest:
            parts = -(-s["size"] // biggest)
            ideas.append(dict(kind="split", can_apply=False,
                              text=f"{s['size']} students but the biggest room it may use seats {biggest}: "
                                   f"split into {parts} divisions of about {-(-s['size'] // parts)}, or "
                                   "approve a bigger room."))
        if not s.get("block"):
            for plan in move_plans(b, s, limit=1):
                d = _describe(p, b, s, plan)
                ideas.append(dict(kind="move", can_apply=True, text=d["text"]))
            for name, d, h in _teacher_options(b, s):
                ideas.append(dict(kind="teacher", can_apply=False,
                                  text=f"{name} (same department) is free at {_when(d, h)}, when the class "
                                       "and a room are free too. The HoD can assign it to them."))
            h = _saturday(b, s)
            if h is not None and p.tkind.get(s["teacher"]) != "visiting":
                ideas.append(dict(kind="saturday", can_apply=False,
                                  text=f"A visiting teacher could take it on Saturday {h}:00; add them on "
                                       "Data > Teachers."))
        if not ideas:
            ideas.append(dict(kind="none", can_apply=False,
                              text="No single change fits it. " + reasons.get(s["id"], "")))
        for i in ideas[:per_class]:
            key = (what, i["text"])
            if key not in seen:
                seen.add(key)
                out.append(dict(cls=what, **i))
    order = {"move": 0, "teacher": 1, "saturday": 2, "split": 3, "none": 4}
    out.sort(key=lambda x: (order[x["kind"]], x["cls"]))
    return out


def fill_to_max(engine, p, rows, fill_seconds=150, cycles=4, approve_loans=True, user="max-load",
                progress=None):
    """Repeat until nothing more fits: approve the suggested room loans (optional),
    fit leftovers into them, apply the safe moves, then let CP-SAT re-plan the
    sections around what is still waiting. Every step keeps every rule.
    -> (p, rows, log) where log has one line per cycle."""
    import loans
    import validate
    log = []
    for c in range(cycles):
        before = validate.score(p, rows)["placed_hours"]
        approved = 0
        if approve_loans:
            sug, _ = loans.suggest(engine, p, rows)
            if sug:
                loans.approve(engine, [(s["dept_id"], s["room_id"]) for s in sug], user)
                approved = len(sug)
                p = solver.load_problem(engine)
                rows = loans.place_leftovers(p, rows)
        rows, made = rescue_pass(p, rows, rounds=3)
        b = Board(p).load_rows(rows)
        solver.reserve_lunch(p, b)
        solver.fill(p, b, seconds=fill_seconds, workers=2)
        rows = solver.board_rows(p, b)
        after = validate.score(p, rows)["placed_hours"]
        log.append(dict(cycle=c + 1, loans=approved, moves=len(made), placed=after, gained=after - before))
        if progress:
            progress(log[-1])
        if after == before:
            break
    return p, rows, log
