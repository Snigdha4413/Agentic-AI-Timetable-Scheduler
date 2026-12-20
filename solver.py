"""Builds the weekly timetable.

  load_problem    read everything once into plain Python (no DB after this)
  check_feasible  name anything impossible BEFORE solving
  construct       places every session (time and room), most constrained first
  improve         CP-SAT re-times one department at a time to raise quality
  to_rows         rows ready for db.replace_placements

A "session" is one lecture hour, or one 2-hour lab block.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

try:
    from ortools.sat.python import cp_model
    CP_SAT_ERROR = None
except Exception as e:      # e.g. Windows "DLL load failed" inside Anaconda
    cp_model = None
    CP_SAT_ERROR = f"{type(e).__name__}: {e}"

import db
from constants import DAYS, DEFAULT_DAYS, LUNCH_HOURS, TT_HOURS

LAST_END = TT_HOURS[-1] + 1          # 18: classes end by 6 PM


def seats(room, slack=0.0):
    """Students a room may take: its capacity plus the allowed tolerance."""
    return int(room["capacity"] * (1 + slack) + 1e-9)


@dataclass
class Problem:
    rooms: list = field(default_factory=list)        # dicts: id,name,kind,capacity,lab_type,floor
    groups: dict = field(default_factory=dict)       # id -> code,size,parent,dept,year
    teachers: dict = field(default_factory=dict)     # id -> name,dept
    depts: dict = field(default_factory=dict)        # id -> name
    sessions: list = field(default_factory=list)     # dicts: id,group,teacher,subject,kind,dur,size,lab_type
    gpref: dict = field(default_factory=dict)        # division id -> days,max_days,saturday_ok,earliest,latest,hard
    tpref: dict = field(default_factory=dict)        # teacher id -> off,max_days,preferred,hard
    dept_rooms: dict = field(default_factory=dict)   # dept id -> {room id}
    blocked: set = field(default_factory=set)        # {(room id, day, hour)}
    canteen_limit: int = 0                           # 0 = no limit set
    sunday_cost: int = 0                             # 0: Sunday is a normal day for classes that list it
    by_key: dict = field(default_factory=dict)       # session key -> session id
    lock_notes: list = field(default_factory=list)   # locks that could not be honoured
    # ---- rules for the real MPSTME sheets (all off for older data)
    lunch_years: int = None                          # only years <= this need a lunch hour (None: all)
    room_rule: str = "any"                           # "own": only allocated rooms (+ approved loans)
    allowed: dict = field(default_factory=dict)      # division id -> {classroom ids allocated to it}
    home: dict = field(default_factory=dict)         # division id -> {its own classroom ids}
    loans: dict = field(default_factory=dict)        # dept id -> {room ids an admin approved}
    group_off: dict = field(default_factory=dict)    # division id -> {(day, hour)} kept free (open electives)
    seat_slack: float = 0.0                          # 0.1: a room may take 10% more than its capacity
    dept_classrooms: dict = field(default_factory=dict)  # dept id -> classrooms allocated to its classes
    lab_home: dict = field(default_factory=dict)     # dept with no labs -> dept whose labs it uses
    lab_ids: set = field(default_factory=set)
    # ---- teacher workload and TBA days (settings; 0 / "any" = off)
    teacher_max_daily: int = 0                       # most teaching hours a teacher has in one day
    teacher_max_run: int = 0                         # most back-to-back teaching hours
    t_fixed: set = field(default_factory=set)        # {(teacher id, day, hour)} fixed open-elective hours
    tkind: dict = field(default_factory=dict)        # teacher id -> core | visiting | tba
    tba_days: str = "any"                            # any | mon_sat | weekdays

    # ---- helpers used by solver, validator and agents alike
    def root(self, g):
        p = self.groups[g]["parent"]
        return p if p else g

    def pref_of(self, g):
        return self.gpref.get(self.root(g), {})

    def needs_lunch(self, g):
        """Only junior years must get a lunch hour when lunch_years is set."""
        return self.lunch_years is None or (self.groups[g].get("year") or 0) <= self.lunch_years

    @staticmethod
    def groups_of(s):
        """Every class group whose students are busy during session s
        (several for an elective block, otherwise just its own group)."""
        return s.get("groups") or [s["group"]]

    @staticmethod
    def key_of(s):
        return s.get("key") or f"s{s['id']}"

    @staticmethod
    def is_fixed(s):
        """Locked by the committee, or part of an elective block: never moved
        once placed."""
        return bool(s.get("lock") or s.get("block"))

    def group_days(self, g):
        """Days the class may be on campus: as listed, or Monday to Saturday
        when nothing is listed. Sunday only when listed."""
        days = self.pref_of(g).get("days")
        return list(days) if days else list(DEFAULT_DAYS)

    def children(self):
        ch = defaultdict(list)
        for g, v in self.groups.items():
            if v["parent"]:
                ch[v["parent"]].append(g)
        return ch

    def leaves(self):
        """Groups that stand for actual students: batches, or divisions with no batches."""
        ch = self.children()
        return [g for g in self.groups if g not in ch]

    def teacher_free(self, t, day, hour):
        return (day, hour) not in self.tpref.get(t, {}).get("off", ())

    def hard_ok(self, s, day, h):
        """Every rule about WHEN session s may start that is never broken."""
        if h < TT_HOURS[0] or h + s["dur"] > LAST_END:
            return False
        if not all(self.teacher_free(s["teacher"], day, h + k) for k in range(s["dur"])):
            return False
        for g in self.groups_of(s):
            if day not in self.group_days(g):
                return False
            off = self.group_off.get(self.root(g))
            if off and any((day, h + k) in off for k in range(s["dur"])):
                return False
            gp = self.pref_of(g)
            if gp.get("hard"):
                if day == "Sat" and gp.get("saturday_ok") is False:
                    return False
                if gp.get("earliest") and h < gp["earliest"]:
                    return False
                if gp.get("latest") and h + s["dur"] > gp["latest"]:
                    return False
        tp = self.tpref.get(s["teacher"], {})
        if tp.get("hard") and tp.get("preferred"):
            if tp["preferred"] == "morning" and h + s["dur"] > 13:
                return False
            if tp["preferred"] == "afternoon" and h < 12:
                return False
        return True

    def soft_cost(self, s, day, h):
        """Penalty points for placing s here (0 = everyone is happy)."""
        cost = 0
        gp, tp = self.pref_of(s["group"]), self.tpref.get(s["teacher"], {})
        if day == "Sat" and gp.get("saturday_ok") is False:
            cost += 6 * s["dur"]
        if day == "Sun":                              # setting: Sunday only when needed
            cost += self.sunday_cost * s["dur"]
        if gp.get("earliest") and h < gp["earliest"]:
            cost += 3
        if gp.get("latest") and h + s["dur"] > gp["latest"]:
            cost += 3 * (h + s["dur"] - gp["latest"])
        if tp.get("preferred") == "morning" and h + s["dur"] > 13:
            cost += 2
        if tp.get("preferred") == "afternoon" and h < 12:
            cost += 2
        if h + s["dur"] > 17:                         # the 5-6 PM hour is nobody's favourite
            cost += 1
        return cost

    def own_room_ids(self, s):
        """Rooms s may use without anyone's approval (room_rule 'own')."""
        root = self.root(s["group"])
        dept = self.groups[root]["dept"]
        if s["kind"] == "lab":
            if not self.lab_ids:
                self.lab_ids = {r["id"] for r in self.rooms if r["kind"] == "lab"}
            own = self.dept_rooms.get(dept, set()) & self.lab_ids
            if not own:                                  # e.g. CSDS: its parent department's labs
                own = self.dept_rooms.get(self.lab_home.get(dept), set())
            return own | self.dept_rooms.get(s.get("service"), set())
        if s.get("block"):                               # elective options: any room of the department
            return self.allowed.get(root, set()) | self.dept_classrooms.get(dept, set())
        return self.allowed.get(root, set())

    def loan_ids(self, s):
        """Rooms s may use only because an admin approved lending them."""
        dept = self.groups[self.root(s["group"])]["dept"]
        return self.loans.get(dept, set()) - self.own_room_ids(s)

    def rooms_for(self, s):
        if self.room_rule == "own":
            ok = self.own_room_ids(s) | self.loan_ids(s)
            kind = "lab" if s["kind"] == "lab" else "classroom"
            return [r for r in self.rooms if r["kind"] == kind and r["id"] in ok and seats(r, self.seat_slack) >= s["size"]
                    and (kind != "lab" or not s["lab_type"]
                         or (r["lab_type"] or "").upper() == s["lab_type"].upper())]
        if s["kind"] == "lab":
            return [r for r in self.rooms if r["kind"] == "lab" and seats(r, self.seat_slack) >= s["size"]
                    and (not s["lab_type"] or (r["lab_type"] or "").upper() == s["lab_type"].upper())]
        return [r for r in self.rooms if r["kind"] == "classroom" and seats(r, self.seat_slack) >= s["size"]]


def load_problem(engine, today=None):
    p = Problem()
    p.rooms = db.q(engine, "select id,name,kind,capacity,lab_type,floor from rooms order by id")
    p.depts = {r["id"]: r["name"] for r in db.q(engine, "select id,name from departments")}
    for r in db.q(engine, "select * from class_groups"):
        p.groups[r["id"]] = dict(code=r["code"], size=r["size"], parent=r["parent_id"],
                                 dept=r["department_id"], year=r["year"], programme=r["programme"])
    for r in db.q(engine, "select * from teachers"):
        p.teachers[r["id"]] = dict(name=r["name"], dept=r["department_id"])
    for r in db.q(engine, "select * from group_prefs"):
        days = [d for d in (r["days_on_campus"] or "").split(",") if d in DAYS]
        p.gpref[r["group_id"]] = dict(days=days, max_days=r["max_days"],
                                      saturday_ok=None if r["saturday_ok"] is None else bool(r["saturday_ok"]),
                                      earliest=r["earliest"], latest=r["latest"], hard=bool(r["hard"]))
    for r in db.q(engine, "select * from teacher_prefs"):
        off = {(d, h) for d in (r["unavailable_days"] or "").split(",") if d in DAYS for h in TT_HOURS}
        for part in (r["unavailable_hours"] or "").split(","):
            if "-" in part:
                d, h = part.split("-")
                off.add((d, int(h)))
        p.tpref[r["teacher_id"]] = dict(off=off, max_days=r["max_days"],
                                        preferred=r["preferred"], hard=bool(r["hard"]))
        p.tkind[r["teacher_id"]] = r.get("kind") or ""
    for r in db.q(engine, "select department_id, room_id from department_rooms"):
        p.dept_rooms.setdefault(r["department_id"], set()).add(r["room_id"])
    members = defaultdict(list)
    for r in db.q(engine, "select load_id, group_id from elective_members"):
        members[r["load_id"]].append(r["group_id"])
    room_by_name = {r["name"]: r["id"] for r in p.rooms}
    locks = {(r["group_code"], r["subject"], r["teacher"], r["n"]): r
             for r in db.q(engine, "select * from locks")}
    sid = 0
    for r in db.q(engine, "select * from teaching_load order by id"):
        dur = 2 if r["kind"] == "lab" else 1
        block = r.get("block") or None
        groups = sorted(set(members.get(r["id"], [])) | {r["group_id"]},
                        key=lambda g: p.groups[g]["code"]) if block else [r["group_id"]]
        for n in range(r["hours"] // dur):
            sid += 1
            s = dict(id=sid, key=f"L{r['id']}.{n}", n=n, load=r["id"], group=r["group_id"],
                     service=r.get("service_dept_id"),
                     teacher=r["teacher_id"], subject=r["subject"], kind=r["kind"], dur=dur,
                     size=r.get("students") or p.groups[r["group_id"]]["size"],
                     lab_type=r["lab_type"], block=block, meta=n if block else None,
                     groups=groups if block else None, lock=None)
            lk = locks.get((p.groups[r["group_id"]]["code"], r["subject"],
                            p.teachers[r["teacher_id"]]["name"], n))
            if lk and not block:
                if lk["room"] in room_by_name:
                    s["lock"] = (lk["day"], lk["hour"], room_by_name[lk["room"]])
                else:
                    p.lock_notes.append(f"Lock on {p.groups[r['group_id']]['code']} {r['subject']} "
                                        f"names room {lk['room']}, which no longer exists.")
            p.sessions.append(s)
            p.by_key[s["key"]] = sid
    for r in db.q(engine, "select room_id, day, hour, teacher_id from placements "
                          "where source in ('unresolved', 'fixed')"):
        p.blocked.add((r["room_id"], r["day"], r["hour"]))
        if r["teacher_id"] in p.teachers:                 # e.g. an open elective the teacher runs
            tp = p.tpref.setdefault(r["teacher_id"], dict(off=set(), max_days=None, preferred=None, hard=False))
            tp["off"].add((r["day"], r["hour"]))
            p.t_fixed.add((r["teacher_id"], r["day"], r["hour"]))
    for r in db.q(engine, "select group_id, room_id, level from group_rooms"):
        p.allowed.setdefault(r["group_id"], set()).add(r["room_id"])
        if r["level"] == "home":
            p.home.setdefault(r["group_id"], set()).add(r["room_id"])
    for g, ids in p.allowed.items():
        p.dept_classrooms.setdefault(p.groups[g]["dept"], set()).update(ids)
    p.lab_ids = {r["id"] for r in p.rooms if r["kind"] == "lab"}
    served = defaultdict(lambda: defaultdict(int))        # who teaches most of a department's courses
    for s in p.sessions:
        if s.get("service"):
            served[p.groups[s["group"]]["dept"]][s["service"]] += s["dur"]
    for dept, by in served.items():
        if not (p.dept_rooms.get(dept, set()) & p.lab_ids):
            for other in sorted(by, key=by.get, reverse=True):
                if p.dept_rooms.get(other, set()) & p.lab_ids:
                    p.lab_home[dept] = other
                    break
    for r in db.q(engine, "select department_id, room_id from room_loans"):
        p.loans.setdefault(r["department_id"], set()).add(r["room_id"])
    for r in db.q(engine, "select group_id, day, hour from reserved"):
        p.group_off.setdefault(r["group_id"], set()).add((r["day"], r["hour"]))
    ly = db.get_setting(engine, "lunch_years", "")
    p.lunch_years = int(float(ly)) if str(ly).strip() not in ("", "None", "0") else None
    p.room_rule = db.get_setting(engine, "room_rule", "any") or "any"
    p.seat_slack = float(db.get_setting(engine, "seat_tolerance", 0) or 0) / 100
    for r in p.rooms:
        r["fit"] = seats(r, p.seat_slack)
    today = today or date.today()
    for r in db.q(engine, "select room_id, date, hour from bookings"):
        d = r["date"] if isinstance(r["date"], date) else date.fromisoformat(str(r["date"])[:10])
        if d >= today:
            p.blocked.add((r["room_id"], DAYS[d.weekday()], r["hour"]))
    p.canteen_limit = int(float(db.get_setting(engine, "canteen_limit", 0) or 0))
    p.sunday_cost = 4 if db.get_setting(engine, "sunday_mode", "normal") == "only_when_needed" else 0
    p.teacher_max_daily = int(float(db.get_setting(engine, "teacher_max_daily", 0) or 0))
    p.teacher_max_run = int(float(db.get_setting(engine, "teacher_max_run", 0) or 0))
    p.tba_days = db.get_setting(engine, "tba_days", "any") or "any"
    away = {"weekdays": ("Sat", "Sun"), "mon_sat": ("Sun",)}.get(p.tba_days, ())
    for t, kind in p.tkind.items():                       # teachers not yet named
        if kind == "tba" and away:
            p.tpref[t]["off"] |= {(d, h) for d in away for h in TT_HOURS}
    return p


def longest_run(hours):
    """Longest stretch of back-to-back hours in a set of start hours."""
    best = cur = 0
    prev = None
    for h in sorted(hours):
        cur = cur + 1 if prev is not None and h == prev + 1 else 1
        best, prev = max(best, cur), h
    return best


def teacher_day_ok(p, hours):
    """Do these teaching hours of one teacher on one day respect the limits?"""
    if p.teacher_max_daily and len(hours) > p.teacher_max_daily:
        return False
    if p.teacher_max_run and longest_run(hours) > p.teacher_max_run:
        return False
    return True


# ------------------------------------------------------------ feasibility
def check_feasible(p):
    """Plain-language list of things that make a full timetable impossible."""
    out = []
    if not p.sessions:
        return ["There is no teaching load to schedule."]
    t_hours, fam_hours, seen_block = defaultdict(int), defaultdict(int), set()
    for s in p.sessions:
        t_hours[s["teacher"]] += s["dur"]
        for g in p.groups_of(s):
            if s.get("block"):
                if (s["block"], s["meta"], g) in seen_block:
                    continue
                seen_block.add((s["block"], s["meta"], g))
            fam_hours[g] += s["dur"]
        rooms = p.rooms_for(s)
        if not rooms:
            g = p.groups[s["group"]]
            what = (f"a {s['lab_type'] or ''} lab".replace("  ", " ") if s["kind"] == "lab" else "a classroom")
            msg = f"{g['code']} ({s['size']} students) needs {what} for {s['subject']}, but none is big enough or of that type."
            if msg not in out:
                out.append(msg)
        if not any(p.hard_ok(s, d, h) for d in DAYS for h in TT_HOURS):
            msg = (f"{s['subject']} for {p.groups[s['group']]['code']} has no possible time: "
                   f"{p.teachers[s['teacher']]['name']} is never free when the class is on campus.")
            if msg not in out:
                out.append(msg)
    for t, need in t_hours.items():
        free = sum(p.teacher_free(t, d, h) for d in DAYS for h in TT_HOURS)
        days = len({d for d in DAYS for h in TT_HOURS if p.teacher_free(t, d, h)})
        if p.teachers[t]["name"].startswith("TBA"):
            continue
        if need > free - days:                      # one lunch hour a day
            out.append(f"{p.teachers[t]['name']} is assigned {need} hours a week but is only "
                       f"available for {max(free - days, 0)} (after a daily lunch hour).")
    for g in p.leaves():
        need = fam_hours[g] + (fam_hours[p.groups[g]["parent"]] if p.groups[g]["parent"] else 0)
        n_days = len(p.group_days(g))
        gp = p.pref_of(g)
        if gp.get("hard") and gp.get("max_days"):
            n_days = min(n_days, gp["max_days"])
        lunch = 1 if p.needs_lunch(g) else 0
        have = n_days * (len(TT_HOURS) - lunch) - len(p.group_off.get(p.root(g), ()))
        if need > have:
            out.append(f"{p.groups[g]['code']} has {need} hours of classes a week but only "
                       f"{have} hours on campus in {n_days} day(s)"
                       + (" (after a daily lunch hour)." if lunch else "."))
    for kind, label in (("lecture", "classroom"), ("lab", "lab")):
        need = sum(s["dur"] for s in p.sessions if s["kind"] == kind)
        rooms = [r for r in p.rooms if r["kind"] == label]
        have = len(rooms) * len(DAYS) * len(TT_HOURS) - sum(
            1 for (rid, d, h) in p.blocked if h in TT_HOURS and any(r["id"] == rid for r in rooms))
        if need > have:
            out.append(f"{need} {kind} hours a week are needed but the {len(rooms)} {label}s "
                       f"only offer {have}.")
    return out


# ------------------------------------------------------------ constructing
def reserve_lunch(p, board):
    """Give every division a reserved lunch hour per day, rotating through
    12-1, 1-2 and 2-3 so each hour gets about a third of the students."""
    roots = sorted({p.root(g) for g in p.groups},
                   key=lambda g: (-sum(p.groups[x]["size"] for x in board.leaves_of(g)), g))
    load = defaultdict(int)
    for g in roots:
        size = sum(p.groups[x]["size"] for x in board.leaves_of(g))
        board.lunch[g] = {}
        if not p.needs_lunch(g):
            continue
        for d in p.group_days(g):                    # only days the class is on campus
            h = min(LUNCH_HOURS, key=lambda x: (load[d, x], x))
            board.lunch[g][d] = h
            load[d, h] += size


def _slot_score(p, board, s, d, h):
    """Lower is better. Mixes stated preferences with tidy, compact days."""
    score = 10.0 * p.soft_cost(s, d, h)
    fam_hours = set()
    for leaf in board.leaves_of(s["group"]):
        fam_hours.update(board.leaf_hours(leaf, d))
    if not fam_hours:
        days_used = sum(1 for x in DAYS if x != d and any(
            board.leaf_hours(leaf, x) for leaf in board.leaves_of(s["group"])))
        md = p.pref_of(s["group"]).get("max_days")
        score += 80 if md and days_used >= md else 6
    else:
        mine = range(h, h + s["dur"])
        if (h - 1) in fam_hours or (h + s["dur"]) in fam_hours:
            score -= 4
        else:
            score += 2 * min(abs(x - y) for x in mine for y in fam_hours)
        score += 0.6 * len(fam_hours)
    tp = p.tpref.get(s["teacher"], {})
    if tp.get("max_days"):
        used = board.teacher_days.get(s["teacher"], set())
        if d not in used and len(used) >= tp["max_days"]:
            score += 50
    return score + 0.15 * (h - TT_HOURS[0]) + 0.01 * DAYS.index(d)


def place_locked(p, b):
    """Put every locked session exactly where the committee pinned it. A lock
    that breaks a rule now (say the teacher became unavailable) is reported
    and that session is scheduled normally instead."""
    for s in sorted((s for s in p.sessions if s.get("lock")), key=lambda s: s["id"]):
        d, h, room = s["lock"]
        why = b.why_not(s, d, h, room)
        if why:
            p.lock_notes.append(f"Lock on {p.groups[s['group']]['code']} {s['subject']} "
                                f"({d} {h}:00) was not kept: {why}. It was scheduled normally.")
            s["lock"] = None
            b.fixed.discard(s["id"])
            continue
        b.place(s["id"], d, h, room)


def place_blocks(p, b):
    """Place elective blocks before ordinary classes. Every option of one
    hour of a block starts together; each needs its own teacher and room.
    Late-afternoon hours and different days for each hour are preferred,
    so core classes keep the mornings. Unplaceable hours stay unplaced and
    are reported like any other session."""
    blocks = defaultdict(lambda: defaultdict(list))
    for s in p.sessions:
        if s.get("block") and s["id"] not in b.time:
            blocks[s["block"]][s["meta"]].append(s)
    def reach(name):
        return len({g for subs in blocks[name].values() for s in subs for g in p.groups_of(s)})
    for name in sorted(blocks, key=lambda n: (-reach(n), n)):
        used_days = set()
        for meta in sorted(blocks[name]):
            subs = sorted(blocks[name][meta], key=lambda s: (-s["size"], s["id"]))
            cands = [(d, h) for d in DAYS for h in TT_HOURS
                     if all(p.hard_ok(s, d, h) for s in subs)]
            cands.sort(key=lambda dh: (dh[0] in used_days, sum(p.soft_cost(s, *dh) for s in subs),
                                       -dh[1], DAYS.index(dh[0])))
            done = False
            for strict in (True, False):
                for d, h in cands:
                    put = []
                    for s in subs:
                        if b.why_not(s, d, h, strict_lunch=strict):
                            break
                        b.place(s["id"], d, h, b.best_room(s, d, h))
                        put.append(s["id"])
                    if len(put) == len(subs):
                        used_days.add(d)
                        done = True
                        break
                    for x in put:
                        b.remove(x)
                if done:
                    break


def construct(p, seed=0):
    """Place every session greedily, most constrained first, then repair
    leftovers by moving one or two blocking classes. -> Board."""
    import random
    from board import Board
    rng = random.Random(seed)
    b = Board(p)
    b.teacher_days = defaultdict(set)
    reserve_lunch(p, b)
    options = {s["id"]: [(d, h) for d in DAYS for h in TT_HOURS if p.hard_ok(s, d, h)]
               for s in p.sessions}
    t_load = defaultdict(int)
    for s in p.sessions:
        t_load[s["teacher"]] += s["dur"]
    def day_limited(s):                        # a must-have day limit packs a class tightly
        gp = p.pref_of(s["group"])
        return not (gp.get("hard") and gp.get("max_days"))

    place_locked(p, b)
    place_blocks(p, b)
    for sid in b.time:
        b.teacher_days[b.sess[sid]["teacher"]].add(b.time[sid][0])
    order = sorted((s for s in p.sessions if s["id"] not in b.time and not s.get("block")),
                   key=lambda s: (day_limited(s), s["kind"] != "lab", len(options[s["id"]]),
                                  -t_load[s["teacher"]], -s["size"], rng.random()))

    def put(s, strict):
        best = None
        for d, h in options[s["id"]]:
            if b.why_not(s, d, h, strict_lunch=strict):
                continue
            sc = _slot_score(p, b, s, d, h)
            if best is None or sc < best[0]:
                best = (sc, d, h)
        if best:
            b.place(s["id"], best[1], best[2], b.best_room(s, best[1], best[2]))
            b.teacher_days[s["teacher"]].add(best[1])
            return True
        return False

    left = [s for s in order if not put(s, True)]
    left = [s for s in left if not put(s, False)]       # any lunch hour, not just the reserved one
    for _ in range(3):                                   # repair: eject up to two blockers
        still = []
        for s in left:
            done = False
            cands = sorted(options[s["id"]], key=lambda dh: len(b.conflicts(s, *dh)))
            for d, h in cands:
                blockers = list(b.conflicts(s, d, h))
                if len(blockers) > 2:
                    break
                if any(x in b.fixed for x in blockers):           # never eject locked/elective classes
                    continue
                saved = [(x, *b.remove(x)) for x in blockers]
                if b.try_place(s["id"], d, h):
                    if all(put(b.sess[x], False) for x, *_ in saved):
                        done = True
                        break
                    for x, *_ in saved:                   # undo: someone could not be re-homed
                        if x in b.time:
                            b.remove(x)
                    b.remove(s["id"])
                for x, dd, hh, rr in saved:
                    b.place(x, dd, hh, rr)
            if not done:
                still.append(s)
        if len(still) == len(left):
            break
        left = still
    return b


FILL_REWARD = 100000                                  # one placed hour outweighs every preference


def _assign_rooms(p, b, ss, times, optional=(), seconds=10):
    """Give every session in `ss` (at its time in `times`) a real room so no
    room is used twice, preferring own and home rooms to borrowed ones.
    Sessions in `optional` may go without. -> {sid: room id} or None."""
    m = cp_model.CpModel()
    y, by_s, by_cell, cost = {}, defaultdict(list), defaultdict(list), []
    loans_of = {}
    for s in ss:
        if s["id"] not in times:
            continue
        d, h = times[s["id"]]
        home = p.home.get(p.root(s["group"]), set())
        if s["id"] not in loans_of:
            loans_of[s["id"]] = p.loan_ids(s) if p.room_rule == "own" else set()
        for r in b.free_rooms(s, d, h):
            v = m.NewBoolVar(f"y{s['id']}_{r['id']}")
            y[s["id"], r["id"]] = v
            by_s[s["id"]].append(v)
            for k in range(s["dur"]):
                by_cell[r["id"], d, h + k].append(v)
            cost.append((100 * (r["id"] in loans_of[s["id"]]) + 3 * (r["id"] not in home)
                         + max(0, r["capacity"] - s["size"]) // 10) * v)
        if s["id"] in optional:
            if by_s[s["id"]]:
                m.AddAtMostOne(by_s[s["id"]])
                cost.append(-FILL_REWARD * s["dur"] * sum(by_s[s["id"]]))
        elif not by_s[s["id"]]:
            return None
        else:
            m.AddExactlyOne(by_s[s["id"]])
    for vs in by_cell.values():
        if len(vs) > 1:
            m.AddAtMostOne(vs)
    m.Minimize(sum(cost))
    sol = cp_model.CpSolver()
    sol.parameters.max_time_in_seconds = float(seconds)
    sol.parameters.num_workers = 2
    if sol.Solve(m) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    return {sid: r for (sid, r), v in y.items() if sol.Value(v)}


def _apply_section(p, b, ss, wait, new):
    """Place a CP-SAT answer with exact room assignment. -> ok (all of ss placed)."""
    if new and len(next(iter(new.values()))) == 3:          # rooms already chosen by the model
        rooms = {sid: v[2] for sid, v in new.items()}
        new = {sid: v[:2] for sid, v in new.items()}
    else:
        rooms = _assign_rooms(p, b, ss + wait, new, optional={s["id"] for s in wait})
    if rooms is None:
        return False
    for s in sorted(ss, key=lambda s: (s["kind"] != "lab", s["id"])):
        if s["id"] not in new or s["id"] not in rooms or not b.try_place(s["id"], *new[s["id"]], rooms[s["id"]]):
            return False
    groups = defaultdict(list)
    for s in wait:
        groups[(s["block"], s["meta"]) if s.get("block") else ("one", s["id"])].append(s)
    for key, members in groups.items():
        put = []
        for s in members:
            if s["id"] in new and s["id"] in rooms and (
                    b.try_place(s["id"], *new[s["id"]], rooms[s["id"]]) or b.try_place(s["id"], *new[s["id"]])):
                put.append(s["id"])
            elif key[0] != "one":
                break
        if key[0] != "one" and len(put) != len(members):      # an elective hour goes in whole or not at all
            for x in put:
                b.remove(x)
    return True


def fill(p, b, seconds=120, workers=8, seed=0, max_size=300, progress=None):
    """Fit classes that are still waiting by re-planning, with CP-SAT, the part
    of the timetable around them: their department-year plus the other classes
    of the teachers involved. Everything placed stays placed; a section is only
    kept if every class passes the Board's rule check, else it is put back
    exactly as it was. -> list of per-section results."""
    if cp_model is None:
        return []
    import time as _t
    t_end = _t.time() + seconds
    results = []
    for rnd in range(3):
        waiting = [s for s in p.sessions if s["id"] not in b.time and not s.get("lock")]
        hours = defaultdict(list)                         # an elective hour comes in only if none of it is placed
        for s in p.sessions:
            if s.get("block"):
                hours[s["block"], s["meta"]].append(s["id"] in b.time)
        waiting = [s for s in waiting if not s.get("block") or not any(hours[s["block"], s["meta"]])]
        if not waiting:
            break
        sections = defaultdict(list)
        for s in waiting:
            g = p.groups[p.root(s["group"])]
            sections[g["dept"], g["year"]].append(s)
        gained_round = 0
        for (dept, year), wait in sorted(sections.items(), key=lambda kv: -sum(s["dur"] for s in kv[1])):
            left = t_end - _t.time()
            if left < 3:
                break
            teachers = {s["teacher"] for s in wait}
            mine = [s for s in p.sessions if s["id"] in b.time and not p.is_fixed(s)
                    and (p.groups[p.root(s["group"])]["dept"], p.groups[p.root(s["group"])]["year"]) == (dept, year)]
            near = [s for s in p.sessions if s["id"] in b.time and not p.is_fixed(s)
                    and s["teacher"] in teachers and s not in mine]
            if rnd:                                       # later rounds: also the classes sitting in the
                rooms = {r["id"] for s in wait for r in b.candidates(s)}   # rooms the waiting ones could use
                taken = {s["id"] for s in mine} | {s["id"] for s in near}
                near += [s for s in p.sessions if s["id"] in b.time and not p.is_fixed(s)
                         and b.room[s["id"]] in rooms and s["id"] not in taken
                         and s["kind"] == ("lab" if any(w["kind"] == "lab" for w in wait) else s["kind"])]
            ss = (mine + near)[:max_size]
            old = {s["id"]: (b.time[s["id"]], b.room[s["id"]]) for s in ss}
            before = sum(s["dur"] for s in p.sessions if s["id"] in b.time)
            for s in ss:
                b.remove(s["id"])
            share = max(4.0, min(left, seconds / max(1, 2 * len(sections))))
            new = _retime(p, b, ss + wait, old, share, workers, seed + rnd,
                          optional={s["id"] for s in wait}, exact_rooms=True)
            ok = new is not None and _apply_section(p, b, ss, wait, new)
            after = sum(s["dur"] for s in p.sessions if s["id"] in b.time)
            if not ok or after < before:
                for s in ss + wait:
                    if s["id"] in b.time:
                        b.remove(s["id"])
                for s in ss:
                    (d, h), r = old[s["id"]]
                    b.place(s["id"], d, h, r)
                after = before
            res = dict(department=f"{p.depts.get(dept, 'No department')} year {year}", waiting=len(wait),
                       placed=after - before, kept=ok)
            results.append(res)
            gained_round += after - before
            if progress:
                progress(res)
        if not gained_round and rnd:
            break
    return results


def improve(p, b, seconds=60, workers=8, seed=0, progress=None):
    """Polish a constructed timetable with CP-SAT, one department-year at a time.

    A department's sessions are lifted off the board and re-timed by the
    exact solver against everything else (which stays fixed), starting from
    where they were. If the solver's answer cannot be roomed, the department
    is put back exactly as it was. -> list of per-department results.

    If OR-Tools could not be loaded, the timetable is left as constructed
    (still complete and valid) and an empty list is returned."""
    if cp_model is None:
        return []
    by_dept = defaultdict(list)
    for s in p.sessions:
        if s["id"] in b.time and not p.is_fixed(s):      # locked and elective classes stay put
            g = p.groups[s["group"]]
            by_dept[g["dept"], g["year"]].append(s)        # one year of one department
    from validate import score                        # same number the tests and the report use

    def penalty():
        return score(p, to_rows(p, b.time, b.room))["penalty"]

    current = penalty()
    results = []
    share = max(2.0, seconds / max(1, len(by_dept)))
    for (dept, year), ss in sorted(by_dept.items(), key=lambda kv: -len(kv[1])):
        name = f"{p.depts.get(dept, 'No department')} year {year}"
        old = {s["id"]: (b.time[s["id"]], b.room[s["id"]]) for s in ss}
        for s in ss:
            b.remove(s["id"])
        new = _retime(p, b, ss, old, share, workers, seed)
        ok = new is not None
        if ok:
            ok = _apply_section(p, b, ss, [], new)
            if not ok:
                for s in ss:
                    if s["id"] in b.time:
                        b.remove(s["id"])
        if ok:                                        # out of time, CP-SAT can return a worse answer
            after = penalty()
            if after > current:
                for s in ss:
                    if s["id"] in b.time:
                        b.remove(s["id"])
                ok = False
            else:
                current = after
        if not ok:
            for s in ss:
                (d, h), r = old[s["id"]]
                b.place(s["id"], d, h, r)
        moved = sum(1 for s in ss if ok and new[s["id"]] != old[s["id"]][0])
        results.append(dict(department=name, sessions=len(ss), moved=moved, kept=not ok))
        if progress:
            progress(results[-1])
    return results


def _retime(p, b, ss, old, seconds, workers, seed, optional=(), exact_rooms=False):
    """CP-SAT model for one department's sessions; the board holds everyone else.
    Sessions in `optional` are not placed yet: each may stay out, but placing
    one is worth far more than any preference (used by `fill`). With
    exact_rooms the model also picks each session's room, so every answer can be
    placed as it is: -> {sid: (day, hour, room)} instead of {sid: (day, hour)}."""
    z, z_cell = {}, defaultdict(list)
    rep_of = {}                                       # elective hour -> the option that stands for it
    for s in ss:
        if s.get("block"):
            rep_of.setdefault((s["block"], s["meta"]), s["id"])
    m = cp_model.CpModel()
    x, by_s = {}, defaultdict(list)
    cover_t, cover_g = defaultdict(list), defaultdict(list)
    cost = []
    reward = []
    for s in ss:
        (od, oh), _ = old.get(s["id"], ((None, None), None))
        for d in DAYS:
            for h in TT_HOURS:
                if h + s["dur"] > LAST_END:
                    continue
                here = (d, h) == (od, oh)
                if not here and (b.why_not(s, d, h, strict_lunch=True) is not None):
                    continue
                if here and (b.conflicts(s, d, h) or not b.free_rooms(s, d, h)):
                    return None                       # cannot even restore: leave it be
                v = m.NewBoolVar(f"x{s['id']}_{d}_{h}")
                x[s["id"], d, h] = v
                by_s[s["id"]].append((d, h, v))
                m.AddHint(v, 1 if here else 0)
                if exact_rooms:
                    zs = []
                    for r in b.free_rooms(s, d, h):
                        zv = m.NewBoolVar(f"z{s['id']}_{d}_{h}_{r['id']}")
                        z[s["id"], d, h, r["id"]] = zv
                        zs.append(zv)
                        for k in range(s["dur"]):
                            z_cell[r["id"], d, h + k].append(zv)
                        if here:
                            m.AddHint(zv, 1 if r["id"] == old[s["id"]][1] else 0)
                    if not zs:
                        m.Add(v == 0)
                    else:
                        m.Add(sum(zs) == v)
                for k in range(s["dur"]):
                    cover_t[s["teacher"], d, h + k].append(v)
                    if not s.get("block") or rep_of.get((s["block"], s["meta"])) == s["id"]:
                        for g in (p.groups_of(s) if s.get("block") else [s["group"]]):
                            cover_g[g, d, h + k].append(v)
                c = p.soft_cost(s, d, h)
                if c:
                    cost.append(10 * c * v)
        if s["id"] in optional:
            if by_s[s["id"]]:
                m.AddAtMostOne(v for _, _, v in by_s[s["id"]])
                reward.append(FILL_REWARD * s["dur"] * sum(v for _, _, v in by_s[s["id"]]))
        else:
            m.AddExactlyOne(v for _, _, v in by_s[s["id"]])
    for vs in cover_t.values():
        if len(vs) > 1:
            m.AddAtMostOne(vs)

    def occ(g, d, h):
        vs = list(cover_g.get((g, d, h), []))
        par = p.groups[g]["parent"]
        return vs + (cover_g.get((par, d, h), []) if par else [])

    groups = {s["group"] for s in ss}
    leaves = {leaf for g in groups for leaf in b.leaves_of(g)}
    for g in leaves | groups:
        for d in DAYS:
            for h in TT_HOURS:
                vs = occ(g, d, h)
                if len(vs) > 1:
                    m.AddAtMostOne(vs)
    per_load = defaultdict(list)
    for s in ss:
        per_load[s["load"]].append(s)
    for load, group_ss in per_load.items():
        cap = b.day_cap(group_ss[0])
        for d in DAYS:
            vs = [v for s in group_ss for (dd, h, v) in by_s[s["id"]] if dd == d]
            if len(vs) > cap - b.load_day[load, d]:
                m.Add(sum(vs) <= cap - b.load_day[load, d])

    def room_limits(kind_ss, rooms):                  # big classes never outnumber big free rooms
        for d in DAYS:
            for h in TT_HOURS:
                free = [r for r in rooms if (r["id"], d, h) not in p.blocked
                        and (r["id"], d, h) not in b.r_busy]
                for c in [-1] + sorted({seats(r, p.seat_slack) for r in rooms})[:-1]:
                    vs = [x[s["id"], d, hh] for s in kind_ss if s["size"] > c
                          for hh in range(h - s["dur"] + 1, h + 1) if (s["id"], d, hh) in x]
                    cap = sum(seats(r, p.seat_slack) > c for r in free)
                    if len(vs) > cap:
                        m.Add(sum(vs) <= cap)

    def usable(kind_ss, kind):
        if p.room_rule != "own":
            return [r for r in p.rooms if r["kind"] == kind]
        ids = set()
        for s in kind_ss:
            ids |= {r["id"] for r in b.candidates(s)}
        return [r for r in p.rooms if r["id"] in ids]

    if p.room_rule == "own":
        # Each class may use only its own set of rooms. For every set of rooms, the classes that can
        # ONLY use rooms of that set never outnumber its free rooms (Hall's condition), so the
        # answer can always be given real rooms.
        cand = {s["id"]: frozenset(r["id"] for r in b.candidates(s)) for s in ss}
        for room_set in set(cand.values()):
            inside = [s for s in ss if cand[s["id"]] <= room_set]
            for d in DAYS:
                for h in TT_HOURS:
                    vs = [x[s["id"], d, hh] for s in inside
                          for hh in range(h - s["dur"] + 1, h + 1) if (s["id"], d, hh) in x]
                    if not vs:
                        continue
                    free = sum(1 for r in room_set if (r, d, h) not in p.blocked and (r, d, h) not in b.r_busy)
                    if len(vs) > free:
                        m.Add(sum(vs) <= free)
    room_limits([s for s in ss if s["kind"] == "lecture"], usable([s for s in ss if s["kind"] == "lecture"], "classroom"))
    labs = usable([s for s in ss if s["kind"] == "lab"], "lab")
    lab_ss = [s for s in ss if s["kind"] == "lab"]
    room_limits(lab_ss, labs)
    for lt in {(s["lab_type"] or "").upper() for s in lab_ss} - {""}:
        room_limits([s for s in lab_ss if (s["lab_type"] or "").upper() == lt],
                    [r for r in labs if (r["lab_type"] or "").upper() == lt])

    for leaf in leaves:                               # lunch, counting classes that stay fixed
        if not p.needs_lunch(leaf):
            continue
        for d in DAYS:
            fixed = sum(b.leaf_busy(leaf, d, h) for h in LUNCH_HOURS)
            vs = [v for h in LUNCH_HOURS for v in occ(leaf, d, h)]
            if vs and fixed + len(vs) > 2:
                m.Add(sum(vs) <= 2 - fixed)
    for t in {s["teacher"] for s in ss}:
        for d in DAYS:
            fixed = sum((t, d, h) in b.t_busy for h in LUNCH_HOURS)
            vs = [v for h in LUNCH_HOURS for v in cover_t.get((t, d, h), [])]
            if vs and fixed + len(vs) > 2:
                m.Add(sum(vs) <= 2 - fixed)

    if p.teacher_max_daily or p.teacher_max_run:      # teacher workload, counting fixed hours
        for t in {s["teacher"] for s in ss}:
            for d in DAYS:
                fixed = {h for h in TT_HOURS if (t, d, h) in b.t_busy or (t, d, h) in p.t_fixed}
                vs_day = [v for h in TT_HOURS for v in cover_t.get((t, d, h), [])]
                if not vs_day:
                    continue
                if p.teacher_max_daily:
                    m.Add(sum(vs_day) <= max(0, p.teacher_max_daily - len(fixed)))
                if p.teacher_max_run:
                    w = p.teacher_max_run + 1
                    for h0 in range(TT_HOURS[0], LAST_END - w + 1):
                        win = range(h0, h0 + w)
                        vs = [v for h in win for v in cover_t.get((t, d, h), [])]
                        nfix = sum(1 for h in win if h in fixed)
                        if vs and nfix + len(vs) > p.teacher_max_run:
                            m.Add(sum(vs) <= max(0, p.teacher_max_run - nfix))

    for leaf in leaves:                               # compact days and days-per-week
        flags = []
        for d in DAYS:
            fixed = b.leaf_hours(leaf, d)
            dv = [v for h in TT_HOURS for v in occ(leaf, d, h)]
            if not dv:
                flags.append(1 if fixed else 0)
                continue
            lo = m.NewIntVar(TT_HOURS[0], min(fixed) if fixed else LAST_END, f"f{leaf}_{d}")
            hi = m.NewIntVar(max(fixed) + 1 if fixed else TT_HOURS[0], LAST_END, f"l{leaf}_{d}")
            for h in TT_HOURS:
                vs = occ(leaf, d, h)
                if vs:
                    m.Add(hi >= (h + 1) * sum(vs))
                    m.Add(lo <= h + (LAST_END - h) * (1 - sum(vs)))
            sp = m.NewIntVar(0, LAST_END - TT_HOURS[0], f"sp{leaf}_{d}")
            m.Add(sp >= hi - lo)
            cost.append(3 * sp)
            if fixed:
                flags.append(1)
            else:
                u = m.NewBoolVar(f"u{leaf}_{d}")
                m.AddMaxEquality(u, dv)
                flags.append(u)
        md = p.pref_of(leaf).get("max_days")
        if md:
            if p.pref_of(leaf).get("hard"):
                m.Add(sum(flags) <= md)
            else:
                ov = m.NewIntVar(0, 6, f"ov{leaf}")
                m.Add(ov >= sum(flags) - md)
                cost.append(80 * ov)
    for t in {s["teacher"] for s in ss}:
        md = p.tpref.get(t, {}).get("max_days")
        if not md:
            continue
        flags = []
        for d in DAYS:
            if any((t, d, h) in b.t_busy for h in TT_HOURS):
                flags.append(1)
                continue
            vs = [v for h in TT_HOURS for v in cover_t.get((t, d, h), [])]
            if vs:
                u = m.NewBoolVar(f"tu{t}_{d}")
                m.AddMaxEquality(u, vs)
                flags.append(u)
        if p.tpref[t].get("hard"):
            m.Add(sum(flags) <= md)
        else:
            ov = m.NewIntVar(0, 6, f"tov{t}")
            m.Add(ov >= sum(flags) - md)
            cost.append(50 * ov)

    for vs in z_cell.values():
        if len(vs) > 1:
            m.AddAtMostOne(vs)
    opts = defaultdict(list)                          # all options of one elective hour: same time or none
    for s in ss:
        if s.get("block"):
            opts[s["block"], s["meta"]].append(s["id"])
    for ids in opts.values():
        first = ids[0]
        for other in ids[1:]:
            for d in DAYS:
                for h in TT_HOURS:
                    a, c = x.get((first, d, h)), x.get((other, d, h))
                    if a is not None and c is not None:
                        m.Add(a == c)
                    elif a is not None:
                        m.Add(a == 0)
                    elif c is not None:
                        m.Add(c == 0)
    m.Minimize(sum(cost) - sum(reward))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(seconds)
    solver.parameters.num_workers = workers
    solver.parameters.random_seed = seed
    if solver.Solve(m) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    if exact_rooms:
        return {sid: (d, h, r) for (sid, d, h, r), v in z.items() if solver.Value(v)}
    return {sid: (d, h) for (sid, d, h), v in x.items() if solver.Value(v)}


def board_rows(p, b):
    return to_rows(p, b.time, b.room)


def unplaced_reasons(p, b):
    out = []
    for s in p.sessions:
        if s["id"] in b.time:
            continue
        reasons = defaultdict(int)
        for d in DAYS:
            for h in TT_HOURS:
                if h + s["dur"] <= LAST_END:
                    reasons[b.why_not(s, d, h) or "free"] += 1
        top = sorted(((n, r) for r, n in reasons.items() if r != "free"), reverse=True)
        out.append(dict(session=s, reason="No slot works. " + "; ".join(
            f"{n} slots: {r}" for n, r in top[:3]) + "."))
    return out


def to_rows(p, times, room_of):
    """Placement rows: a 2-hour lab becomes two rows sharing a session_key."""
    rows = []
    for s in p.sessions:
        if s["id"] not in times or s["id"] not in room_of:
            continue
        d, h = times[s["id"]]
        g, t = p.groups[s["group"]], p.teachers[s["teacher"]]
        for k in range(s["dur"]):
            rows.append(dict(room_id=room_of[s["id"]], day=d, hour=h + k, group_id=s["group"],
                             teacher_id=s["teacher"], subject=s["subject"], kind=s["kind"],
                             label=(f"{s['block']}: " if s.get("block") else "")
                             + f"{g['code']} · {s['subject']} · {t['name']}"[:200],
                             session_key=p.key_of(s), block=s.get("block")))
    return rows


def generate(engine, seed=0, improve_seconds=0, progress=None):
    """One call. -> (problem, rows, unplaced, info)."""
    import time
    t0 = time.time()
    p = load_problem(engine)
    b = construct(p, seed)
    info = {"sessions": len(p.sessions), "placed": len(b.time)}
    if improve_seconds:
        info["improve"] = improve(p, b, improve_seconds, seed=seed, progress=progress)
    info["seconds"] = round(time.time() - t0, 1)
    return p, board_rows(p, b), unplaced_reasons(p, b), info