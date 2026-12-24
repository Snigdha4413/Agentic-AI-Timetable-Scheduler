"""Full-load engine: fits every class of the whole college, quickly.

solver.construct places classes one after another and stops when a class no
longer fits (about 83% of the real MPSTME load). This engine keeps going: a
class that does not fit may push out the classes in its way, which are then
placed again somewhere else. Each class that is hard to place gains weight, so
the search learns which classes must be given their slot first ("ejection
pool" search, a standard method for tight timetabling and routing problems).

It runs in two phases:

  1. own rooms only  - as many hours as possible in the rooms each class
                       already owns (plus loans already approved);
  2. borrowing       - only what is left over may use another department's
                       room. Nothing is borrowed silently: `build` returns the
                       list of rooms it needs, for an admin to approve.

Everything is kept in Python integers used as bit sets (one bit per hour of
the week), so it needs no compiler and no OR-Tools. The rules are those of
board.Board; the result is loaded into a Board and audited before it is
returned, so a bug here can never reach the published timetable.

  place(p, seconds)          -> Result  (rows, loans needed, statistics)
  repair(p, rows, seconds)   -> Result  keeps the current timetable, moving as
                                        few classes as possible
  own_room_ceiling(p)        -> how many hours the own rooms can hold at best
"""
import random
import time
from collections import defaultdict
from dataclasses import dataclass, field

import solver
from board import Board
from constants import DAYS, LUNCH_HOURS, TT_HOURS

ND, NH, H0 = len(DAYS), len(TT_HOURS), TT_HOURS[0]
DAY_MASK = (1 << NH) - 1
LUNCH = sum(1 << (h - H0) for h in LUNCH_HOURS)
SAT, SUN = DAYS.index("Sat"), DAYS.index("Sun")


def _gap(m):
    """Idle hours inside one day (the first one is lunch, so it is free)."""
    if not m:
        return 0
    span = m.bit_length() - ((m & -m).bit_length() - 1)
    return max(0, span - bin(m).count("1") - 1)


def _run(m):
    n = 0
    while m:
        m &= m >> 1
        n += 1
    return n


GAP = [_gap(m) for m in range(1 << NH)]
RUN = [_run(m) for m in range(1 << NH)]
CNT = [bin(m).count("1") for m in range(1 << NH)]


@dataclass
class Result:
    rows: list
    loans: list = field(default_factory=list)       # dept_id, room_id, department, room, owner, hours, classes
    waiting: list = field(default_factory=list)     # session dicts that did not fit
    stats: dict = field(default_factory=dict)
    kept: int = 0                                   # repair: sessions left exactly where they were
    moved: list = field(default_factory=list)       # repair: session keys that had to move


class _Unit:
    """What is placed as one piece: a session, or all options of one elective hour."""
    __slots__ = ("id", "ses", "dur", "starts", "fixed", "leaves", "teach", "rooms", "loads", "soft",
                 "hours", "members", "lunch_leaves", "size")


class Engine:
    def __init__(self, p, borrow=False, seed=0, refuse=()):
        self.p, self.rng, self.refuse = p, random.Random(seed), set(refuse)   # refuse: loans an admin said no to
        self.board = Board(p)
        self.T, self.R, self.L = defaultdict(int), defaultdict(int), defaultdict(int)
        self.TU, self.RU, self.LU = {}, {}, {}
        self.load_day = defaultdict(set)
        for rid, d, h in p.blocked:
            if h in TT_HOURS and d in DAYS:
                self.R[rid] |= 1 << (DAYS.index(d) * NH + h - H0)
        self.t_fixed = defaultdict(int)
        for t, d, h in p.t_fixed:
            if h in TT_HOURS:
                self.t_fixed[t] |= 1 << (DAYS.index(d) * NH + h - H0)
        self.hard_groups = any(g.get("hard") and g.get("max_days") for g in p.gpref.values())
        self.hard_teachers = any(t.get("hard") and t.get("max_days") for t in p.tpref.values())
        self.units, self.unit_of = [], {}
        self.at, self.room = {}, {}                  # unit id -> start bit ; unit id -> [room id per member]
        self.weight = defaultdict(lambda: 1)
        self.pref_at = {}                            # repair: where the unit used to be
        self.fill_mode = False
        self.pairs = defaultdict(int)                # (dept, room) loans in use -> hours
        self._make_units()
        self.set_borrow(borrow)

    # ------------------------------------------------------------ set-up
    def _make_units(self):
        p, groups = self.p, defaultdict(list)
        for s in p.sessions:
            groups[("b", s["block"], s["meta"]) if s.get("block") else ("s", s["id"])].append(s)
        base_load = defaultdict(int)
        self.base = {}                               # division -> classroom it should settle in
        for g in sorted((g for g, v in p.groups.items() if not v["parent"]),
                        key=lambda g: -p.groups[g]["size"]):
            opts = p.home.get(g) or p.allowed.get(g) or ()
            if p.room_rule != "own":                 # no allocation on file: any classroom, own department's first
                rooms = {r["id"] for r in p.rooms if r["kind"] == "classroom"}
                opts = p.dept_rooms.get(p.groups[g]["dept"], set()) & rooms or rooms
            fits = [r for r in p.rooms if r["id"] in opts and solver.seats(r, p.seat_slack) >= p.groups[g]["size"]]
            if fits:
                r = min(fits, key=lambda r: (base_load[r["id"]], r["capacity"], r["id"]))
                self.base[g] = r["id"]
                base_load[r["id"]] += 1
        for ss in groups.values():
            u = _Unit()
            u.id, u.ses = len(self.units), ss
            u.dur = max(s["dur"] for s in ss)
            u.hours = sum(s["dur"] for s in ss)
            u.fixed = any(s.get("lock") for s in ss)
            u.starts, u.soft = 0, {}
            for d, day in enumerate(DAYS):
                for h in TT_HOURS:
                    if all(p.hard_ok(s, day, h) for s in ss):
                        b = d * NH + h - H0
                        u.starts |= 1 << b
                        u.soft[b] = 10 * sum(p.soft_cost(s, day, h) for s in ss)
            u.members = []
            leaves = defaultdict(int)                # leaf -> hours it is busy (from the start)
            for s in ss:
                pat = (1 << s["dur"]) - 1
                u.members.append((s, s["teacher"], pat, s["dur"]))
                for g in p.groups_of(s):
                    for leaf in self.board.leaves_of(g):
                        leaves[leaf] |= pat
            u.leaves = list(leaves.items())
            u.lunch_leaves = [(x, pt) for x, pt in u.leaves if p.needs_lunch(x)]
            u.loads = [(s["load"], self.board.day_cap(s)) for s in ss]
            u.size = max(s["size"] for s in ss)
            self.units.append(u)
            for s in ss:
                self.unit_of[s["id"]] = u

    def set_borrow(self, on):
        """Which rooms each class may use, cheapest first: (cost, room, loan pair or None)."""
        p = self.p
        self.borrow = on
        cache = {}
        for u in self.units:
            u.rooms = []
            for s, *_ in u.members:
                root = p.root(s["group"])
                key = (root, s["kind"], s.get("service"), s["size"], s["lab_type"], bool(s.get("block")))
                if key not in cache:
                    base, home = self.base.get(root), p.home.get(root, set())
                    loans = p.loan_ids(s) if p.room_rule == "own" else set()
                    own_dept = p.dept_rooms.get(p.groups[root]["dept"], set())
                    out = []
                    for r in p.rooms_for(s):
                        waste = max(0, r["capacity"] - s["size"]) // 10
                        c = waste + (40 if r["id"] in loans else 0)
                        if s["kind"] != "lab" and not s.get("block"):
                            c += 0 if r["id"] == base else 3 if r["id"] in home else 6
                        elif p.room_rule != "own" and r["id"] not in own_dept:
                            c += 8
                        out.append((c, r["id"], (p.groups[root]["dept"], r["id"]) if r["id"] in loans else None))
                    if on and p.room_rule == "own":
                        have = {x[1] for x in out}
                        kind = "lab" if s["kind"] == "lab" else "classroom"
                        for r in p.rooms:
                            if r["kind"] == kind and r["id"] not in have and \
                                    (p.groups[root]["dept"], r["id"]) not in self.refuse and \
                                    solver.seats(r, p.seat_slack) >= s["size"] and \
                                    (kind != "lab" or not s["lab_type"]
                                     or (r["lab_type"] or "").upper() == s["lab_type"].upper()):
                                out.append((60 + max(0, r["capacity"] - s["size"]) // 10, r["id"],
                                            (p.groups[root]["dept"], r["id"])))
                    cache[key] = sorted(out, key=lambda x: x[:2])
                u.rooms.append(cache[key])

    # ------------------------------------------------------------ moves
    def put(self, u, b, rooms):
        self.at[u.id], self.room[u.id] = b, rooms
        for (s, t, pat, dur), r in zip(u.members, rooms):
            m = pat << b
            self.T[t] |= m
            self.R[r] |= m
            for k in range(b, b + dur):
                self.TU[t, k] = u
                self.RU[r, k] = u
            self.load_day[s["load"], b // NH].add(u.id)
            pair = self._pair(u, s, r)
            if pair:
                self.pairs[pair] += dur
        for leaf, pat in u.leaves:
            self.L[leaf] |= pat << b
            for k in range(b, b + pat.bit_length()):
                self.LU[leaf, k] = u

    def take(self, u):
        b, rooms = self.at.pop(u.id), self.room.pop(u.id)
        for (s, t, pat, dur), r in zip(u.members, rooms):
            m = ~(pat << b)
            self.T[t] &= m
            self.R[r] &= m
            for k in range(b, b + dur):
                del self.TU[t, k]
                del self.RU[r, k]
            self.load_day[s["load"], b // NH].discard(u.id)
            pair = self._pair(u, s, r)
            if pair:
                self.pairs[pair] -= dur
                if not self.pairs[pair]:
                    del self.pairs[pair]
        for leaf, pat in u.leaves:
            self.L[leaf] &= ~(pat << b)
            for k in range(b, b + pat.bit_length()):
                del self.LU[leaf, k]
        return b, rooms

    def _pair(self, u, s, r):
        for c, rid, pair in u.rooms[u.ses.index(s)] if len(u.ses) > 1 else u.rooms[0]:
            if rid == r:
                return pair
        return None

    def _open(self, u):
        """Start bits where neither the teachers nor the students are busy."""
        free = u.starts
        for _, t, _, dur in u.members:
            m = self.T[t]
            free &= ~m
            if dur == 2:
                free &= ~(m >> 1)
        for leaf, pat in u.leaves:
            m = self.L[leaf]
            free &= ~m
            if pat > 1:
                free &= ~(m >> 1)
        return free

    def _quiet(self, u, b):
        """Rules beyond plain clashes: subject per day, lunch, teacher workload, must-have days."""
        d = b // NH
        sh = d * NH
        for load, cap in u.loads:
            if len(self.load_day[load, d]) >= cap:
                return False
        off = b - sh
        for leaf, pat in u.lunch_leaves:
            if (((self.L[leaf] >> sh) & DAY_MASK) | (pat << off)) & LUNCH == LUNCH:
                return False
        p = self.p
        for _, t, pat, _ in u.members:
            busy = (self.T[t] >> sh) & DAY_MASK | (pat << off)
            if busy & LUNCH == LUNCH:
                return False
            busy |= (self.t_fixed[t] >> sh) & DAY_MASK
            if p.teacher_max_daily and CNT[busy] > p.teacher_max_daily:
                return False
            if p.teacher_max_run and RUN[busy] > p.teacher_max_run:
                return False
        return self._days_ok(u, d) if self.hard_groups or self.hard_teachers else True

    def _days_ok(self, u, d):
        p = self.p
        for s in u.ses:
            for g in p.groups_of(s):
                gp = p.pref_of(g)
                if gp.get("hard") and gp.get("max_days"):
                    m = 0
                    for leaf in self.board.leaves_of(p.root(g)):
                        m |= self.L[leaf]
                    used = {x for x in range(ND) if (m >> (x * NH)) & DAY_MASK}
                    if d not in used and len(used) >= gp["max_days"]:
                        return False
            tp = p.tpref.get(s["teacher"], {})
            if tp.get("hard") and tp.get("max_days"):
                used = {x for x in range(ND) if (self.T[s["teacher"]] >> (x * NH)) & DAY_MASK}
                if d not in used and len(used) >= tp["max_days"]:
                    return False
        return True

    def _free_rooms(self, u, b):
        """Cheapest free room for every member. -> (cost, rooms) or None."""
        taken, out, cost = [], [], 0
        was = self.pref_at.get(u.id)                 # repair: at its old time, a class keeps its old room
        stay = [None] * len(u.members)
        if was and was[0] == b:
            stay = [r if not self.R[r] & (pat << b) and any(o[1] == r for o in opts) else None
                    for (_, _, pat, _), r, opts in zip(u.members, was[1], u.rooms)]
            taken = [r for r in stay if r is not None]
        for (s, t, pat, dur), opts, old in zip(u.members, u.rooms, stay):
            if old is not None:
                out.append(old)
                continue
            m = pat << b
            best = None
            for c, r, pair in opts:
                if best is not None and c >= best[0]:
                    break
                if self.R[r] & m or r in taken:
                    continue
                if pair and pair not in self.pairs:
                    c += 60                          # opening one more loan costs more than reusing one
                if best is None or c < best[0]:
                    best = (c, r)
            if best is None:
                return None
            cost += best[0]
            out.append(best[1])
            taken.append(best[1])
        return cost, out

    def comfort(self, u, b):
        """Preference points of starting u at b (lower is better), u being off the board."""
        d = b // NH
        sh, off = d * NH, b - d * NH
        c = u.soft[b]
        n = len(u.leaves)
        few = u.leaves if n <= 8 else u.leaves[:8]
        for leaf, pat in few:
            week = self.L[leaf]
            old = (week >> sh) & DAY_MASK
            c += 3 * (GAP[old | (pat << off)] - GAP[old])
            if not old:
                md = self.p.pref_of(leaf).get("max_days")
                c += 4
                if md:
                    used = sum(1 for x in range(ND) if (week >> (x * NH)) & DAY_MASK)
                    c += 80 if used >= md else 0
        if d == SAT:
            c += 4 * u.dur
        for _, t, _, _ in u.members:
            md = self.p.tpref.get(t, {}).get("max_days")
            if md and not (self.T[t] >> sh) & DAY_MASK and \
                    sum(1 for x in range(ND) if (self.T[t] >> (x * NH)) & DAY_MASK) >= md:
                c += 50
        was = self.pref_at.get(u.id)
        if was is not None and was[0] != b:
            c += 200                                 # repair: stay put if at all possible
        return c

    def best_free(self, u, among=None):
        """Best place that disturbs nobody. -> (cost, start, rooms) or None."""
        free = self._open(u) if among is None else among
        best = None
        while free:
            low = free & -free
            free ^= low
            b = low.bit_length() - 1
            if not self._quiet(u, b):
                continue
            rooms = self._free_rooms(u, b)
            if rooms is None:
                continue
            c = self.comfort(u, b) + rooms[0] + self.rng.random()
            if best is None or c < best[0]:
                best = (c, b, rooms[1])
        return best

    # ------------------------------------------------------------ pushing out
    def _price(self, x):
        """What it costs to push x out: mostly its hours while filling, its weight while finishing."""
        return x.hours * 1000 + min(self.weight[x.id], 900) if self.fill_mode else self.weight[x.id] * x.hours

    def _blockers(self, u, b, limit):
        """The placed units that must leave for u to start at b, and u's rooms.
        -> (total weight, units, rooms) or None if impossible or above `limit`."""
        out = {}
        total = 0

        def add(x):
            nonlocal total
            if x is None or x.fixed:
                return False
            if x.id not in out:
                out[x.id] = x
                total += self._price(x)
            return total < limit

        d = b // NH
        sh, off = d * NH, b - d * NH
        for _, t, pat, dur in u.members:
            if self.T[t] & (pat << b):
                for k in range(b, b + dur):
                    x = self.TU.get((t, k))
                    if x is not None and not add(x):
                        return None
        for leaf, pat in u.leaves:
            if self.L[leaf] & (pat << b):
                for k in range(b, b + pat.bit_length()):
                    x = self.LU.get((leaf, k))
                    if x is not None and not add(x):
                        return None
        for load, cap in u.loads:
            here = [i for i in self.load_day[load, d] if i not in out]
            here.sort(key=lambda i: self.weight[i])
            while len(here) >= cap:
                if not add(self.units[here.pop(0)]):
                    return None

        def lightest(cells):
            xs = {x.id: x for x in cells if x is not None and x.id not in out and not x.fixed}
            return min(xs.values(), key=lambda x: self._price(x), default=None)

        for leaf, pat in u.lunch_leaves:
            mine = pat << off
            if not mine & LUNCH:
                continue
            day = {k: self.LU.get((leaf, sh + k)) for k in range(NH) if LUNCH >> k & 1}
            busy = [k for k, x in day.items() if mine >> k & 1 or (x is not None and x.id not in out)]
            if len(busy) == len(LUNCH_HOURS):
                if not add(lightest(day[k] for k in busy if not mine >> k & 1)):
                    return None
        p = self.p
        for _, t, pat, _ in u.members:
            mine = pat << off
            for _guard in range(NH):
                cells = {k: self.TU.get((t, sh + k)) for k in range(NH)}
                busy = mine
                for k, x in cells.items():
                    if x is not None and x.id not in out:
                        busy |= 1 << k
                full = busy | (self.t_fixed[t] >> sh) & DAY_MASK
                if mine & LUNCH and busy & LUNCH == LUNCH:
                    x = lightest(cells[k] for k in range(NH) if LUNCH >> k & 1)
                elif (p.teacher_max_daily and CNT[full] > p.teacher_max_daily) or \
                        (p.teacher_max_run and RUN[full] > p.teacher_max_run):
                    x = lightest(cells.values())
                else:
                    break
                if not add(x):
                    return None
        if (self.hard_groups or self.hard_teachers) and not self._days_ok(u, d):
            return None
        rooms, taken = [], set()
        for (s, t, pat, dur), opts in zip(u.members, u.rooms):
            m = pat << b
            best = None
            for c, r, pair in opts:
                if r in taken:
                    continue
                w, who = 0, []
                if self.R[r] & m:
                    ok = True
                    for k in range(b, b + dur):
                        if self.R[r] >> k & 1:
                            x = self.RU.get((r, k))
                            if x is None or x.fixed:
                                ok = False
                                break
                            if x.id not in out and x not in who:
                                who.append(x)
                                w += self._price(x)
                    if not ok:
                        continue
                key = (w, c + (60 if pair and pair not in self.pairs else 0) + self.rng.random())
                if best is None or key < best[0]:
                    best = (key, r, who)
                    if w == 0:
                        break
            if best is None:
                return None
            for x in best[2]:
                if not add(x):
                    return None
            rooms.append(best[1])
            taken.add(best[1])
        return total, list(out.values()), rooms

    def _shake(self, n):
        """A few random harmless moves, so the search does not go in circles."""
        ids = list(self.at)
        for _ in range(n):
            u = self.units[self.rng.choice(ids)]
            if u.fixed or u.id not in self.at:
                continue
            was = self.pref_at.get(u.id)
            if was and was[0] == self.at[u.id]:
                continue                             # repair: never disturb a class for no reason
            free = self._open(u)
            if not free:
                continue
            opts = [i for i in range(free.bit_length()) if free >> i & 1]
            b = self.rng.choice(opts)
            if b // NH == self.at[u.id] // NH and abs(b - self.at[u.id]) < u.dur:
                continue
            old = self.take(u)
            rooms = self._free_rooms(u, b) if self._quiet(u, b) else None
            if rooms and (self.borrow or not rooms[0] >= 40):
                self.put(u, b, rooms[1])
            else:
                self.put(u, *old)

    # ------------------------------------------------------------ search
    def hours(self):
        return sum(self.units[i].hours for i in self.at)

    def snapshot(self):
        return {i: (b, list(self.room[i])) for i, b in self.at.items()}

    def restore(self, snap):
        for i in list(self.at):
            self.take(self.units[i])
        for i, (b, rooms) in snap.items():
            self.put(self.units[i], b, rooms)

    def place_locks(self):
        """Put every locked class exactly where the committee pinned it, or say why not."""
        p = self.p
        for s in p.sessions:
            if s.get("lock"):
                d, h, room = s["lock"]
                b = DAYS.index(d) * NH + h - H0
                u = self.unit_of[s["id"]]
                ok = (u.starts >> b) & 1 and self._open(u) >> b & 1 and self._quiet(u, b) and \
                    not self.R[room] & (((1 << s["dur"]) - 1) << b) and any(r == room for _, r, _ in u.rooms[0])
                if ok:
                    self.put(u, b, [room])
                else:
                    p.lock_notes.append(f"Lock on {p.groups[s['group']]['code']} {s['subject']} "
                                        f"({d} {h}:00) was not kept: it breaks a rule now. It was scheduled normally.")
                    s["lock"], u.fixed = None, False

    def start(self):
        """Locked classes first, then everything that fits, most constrained first."""
        self.place_locks()
        order = [u for u in self.units if u.id not in self.at]
        order.sort(key=lambda u: (len(u.ses) == 1, u.dur == 1, min(len(r) for r in u.rooms),
                                  CNT_WEEK(u.starts), -u.size, self.rng.random()))
        for u in order:
            best = self.best_free(u)
            if best:
                self.put(u, best[1], best[2])

    def search(self, seconds, progress=None, stop_at=None, skip=()):
        """Ejection-pool search. Keeps (and returns to) the best state seen."""
        t_end = time.time() + seconds
        pool = [u for u in self.units if u.id not in self.at and u.id not in skip
                and all(u.rooms) and u.starts]
        self.rng.shuffle(pool)
        best_h, best = self.hours(), self.snapshot()
        n = last_note = 0
        while pool and time.time() < t_end and (stop_at is None or best_h < stop_at):
            n += 1
            u = pool.pop()
            free = self.best_free(u)
            if free:
                self.put(u, free[1], free[2])
            else:
                self.weight[u.id] += 1
                limit = float("inf")
                pick = None
                opts = [i for i in range(u.starts.bit_length()) if u.starts >> i & 1]
                self.rng.shuffle(opts)
                for b in opts:
                    r = self._blockers(u, b, limit)
                    if r and r[0] < limit:
                        limit, pick = r[0], (b, r[1], r[2])
                if pick is None:
                    pool.insert(0, u)
                    self._shake(20)
                    continue
                b, out, rooms = pick
                for x in out:
                    self.take(x)
                self.put(u, b, rooms)
                self.rng.shuffle(out)
                pool.extend(out)
                self._shake(6)
            h = self.hours() if len(pool) < 400 else 0
            if h > best_h:
                best_h, best = h, self.snapshot()
            if progress and time.time() - last_note > 1:
                last_note = time.time()
                progress(best_h)
        if self.hours() < best_h:
            self.restore(best)
        return n

    def fill(self, seconds, progress=None):
        """Get as many hours in as possible when not everything can fit: a class goes in only if it
        pushes out no more hours than it brings, so the total never drops. Classes that swap back
        and forth gain weight, which steers the search to swaps it has not tried."""
        t_end = time.time() + seconds
        self.fill_mode = True
        rng, last_note = self.rng, 0
        pool = [u for u in self.units if u.id not in self.at and all(u.rooms) and u.starts]
        while pool and time.time() < t_end:
            rng.shuffle(pool)
            nxt = []
            for u in pool:
                if time.time() > t_end:
                    nxt.append(u)
                    continue
                free = self.best_free(u)
                if free:
                    self.put(u, free[1], free[2])
                    continue
                limit, pick = u.hours * 1000 + 950, None
                opts = [i for i in range(u.starts.bit_length()) if u.starts >> i & 1]
                rng.shuffle(opts)
                for b in opts:
                    r = self._blockers(u, b, limit)
                    if r and r[0] < limit:
                        limit, pick = r[0], (b, r[1], r[2])
                if pick is None:
                    nxt.append(u)
                    continue
                for x in pick[1]:
                    self.take(x)
                self.put(u, pick[0], pick[2])
                self.weight[u.id] += 1
                for x in pick[1]:                    # most of them simply fit somewhere else
                    got = self.best_free(x)
                    if got:
                        self.put(x, got[1], got[2])
                    else:
                        nxt.append(x)
                if progress and time.time() - last_note > 1:
                    last_note = time.time()
                    progress(self.hours())
            pool = nxt
            self._shake(60)
        self.fill_mode = False
        self.weight.clear()

    def anneal(self, seconds, hot=14.0, cold=0.8, progress=None):
        """Try random legal moves, allowing slightly worse ones at first so the timetable can work
        its way out of a dead end (simulated annealing). Every state on the way is a legal, complete
        timetable. Borrowed rooms are expensive here, so this also gives rooms back."""
        import math
        t0, rng, n = time.time(), self.rng, 0
        ids = [i for i in self.at if not self.units[i].fixed]
        starts = {i: [b for b in range(self.units[i].starts.bit_length()) if self.units[i].starts >> b & 1]
                  for i in ids}
        ids = [i for i in ids if starts[i]]
        temp = hot
        while ids:
            n += 1
            if n % 64 == 0:
                gone = (time.time() - t0) / max(seconds, 0.01)
                if gone >= 1:
                    break
                temp = hot * (cold / hot) ** gone
                if progress and n % 4096 == 0:
                    progress(self.hours())
            i = rng.choice(ids)
            u = self.units[i]
            old = self.take(u)
            b = old[0] if rng.random() < 0.15 else rng.choice(starts[i])
            if (self._open(u) >> b) & 1 and self._quiet(u, b):
                rooms = self._free_rooms(u, b)
                if rooms:
                    diff = (self.comfort(u, b) + rooms[0]
                            - self.comfort(u, old[0]) - self._room_cost(u, old[1]))
                    if diff <= 0 or rng.random() < math.exp(-diff / temp):
                        self.put(u, b, rooms[1])
                        continue
            self.put(u, *old)
        return n

    def polish(self, seconds):
        """Move classes one at a time to places that suit everyone better; nothing is ever unplaced."""
        t_end = time.time() + seconds
        ids = [i for i in self.at if not self.units[i].fixed]
        moved = 1
        while moved and time.time() < t_end:
            moved = 0
            self.rng.shuffle(ids)
            for i in ids:
                if time.time() > t_end:
                    break
                u = self.units[i]
                b, rooms = self.take(u)
                now = self.comfort(u, b) + self._room_cost(u, rooms)
                got = self.best_free(u)
                if got and got[0] < now - 1:
                    self.put(u, got[1], got[2])
                    moved += 1
                else:
                    self.put(u, b, rooms)

    def _room_cost(self, u, rooms):
        total = 0
        for opts, r in zip(u.rooms, rooms):
            for c, rid, pair in opts:
                if rid == r:
                    total += c + (60 if pair and pair not in self.pairs else 0)
                    break
        return total

    def step_aside(self, u, most=2):
        """Fit u by moving at most `most` classes, each straight into a place that is free already.
        Picks the fix that disturbs the fewest classes. -> done?"""
        tries = []
        for b in (i for i in range(u.starts.bit_length()) if u.starts >> i & 1):
            r = self._blockers(u, b, float("inf"))
            if r and len(r[1]) <= most:
                tries.append((len(r[1]), sum(len(x.ses) for x in r[1]), self.rng.random(), b, r[1], r[2]))
        for _, _, _, b, out, rooms in sorted(tries, key=lambda t: t[:3])[:150]:
            old = [(x, self.take(x)) for x in out]
            self.put(u, b, rooms)
            done = []
            for x in out:
                got = self.best_free(x)
                if not got:
                    break
                self.put(x, got[1], got[2])
                done.append(x)
            if len(done) == len(out):
                return True
            for x in done:
                self.take(x)
            self.take(u)
            for x, (xb, xr) in old:
                self.put(x, xb, xr)
        return False

    def return_loans(self, seconds):
        """Bring borrowed classes back to their own rooms: directly, or by moving the class in the way."""
        t_end = time.time() + seconds
        for _ in range(4):
            changed = False
            out = [u for u in self.units if u.id in self.at and not u.fixed
                   and any(self._pair(u, s, r) for (s, *_), r in zip(u.members, self.room[u.id]))]
            self.rng.shuffle(out)
            for u in out:
                if time.time() > t_end:
                    return
                if u.id not in self.at or len(u.ses) > 1:
                    continue
                b0, r0 = self.take(u)
                own = [[x for x in opts if x[2] is None] for opts in u.rooms]
                keep, u.rooms = u.rooms, own
                done = False
                got = self.best_free(u) if all(own) else None
                if got:
                    self.put(u, got[1], got[2])
                    done = True
                elif all(own):
                    tries = []
                    for b in (i for i in range(u.starts.bit_length()) if u.starts >> i & 1):
                        r = self._blockers(u, b, float("inf"))
                        if r and len(r[1]) == 1 and len(r[1][0].ses) == 1:
                            tries.append((b, r[1][0], r[2]))
                    self.rng.shuffle(tries)
                    for b, x, rooms in tries[:12]:
                        xb, xr = self.take(x)
                        xkeep = x.rooms
                        x.rooms = [[o for o in opts if o[2] is None] for opts in xkeep]
                        self.put(u, b, rooms)
                        g = self.best_free(x) if all(x.rooms) else None
                        x.rooms = xkeep
                        if g:
                            self.put(x, g[1], g[2])
                            done = True
                            break
                        self.take(u)
                        self.put(x, xb, xr)
                u.rooms = keep
                if not done:
                    self.put(u, b0, r0)
                changed |= done
            if not changed:
                break

    # ------------------------------------------------------------ result
    def rows(self):
        times, rooms = {}, {}
        for i, b in self.at.items():
            for s, r in zip(self.units[i].ses, self.room[i]):
                times[s["id"]] = (DAYS[b // NH], b % NH + H0)
                rooms[s["id"]] = r
        return solver.to_rows(self.p, times, rooms)

    def load(self, rows, prefer=False):
        """Start from an existing timetable; cells that break a rule now are left out."""
        first = {}
        for r in rows:
            sid = self.p.by_key.get(r.get("session_key"))
            if sid is not None and (sid not in first or r["hour"] < first[sid][1]):
                first[sid] = (r["day"], r["hour"], r["room_id"])
        dropped = []
        for u in self.units:
            if u.id in self.at:
                continue
            spots = [first.get(s["id"]) for s in u.ses]
            if not all(spots):
                continue
            if len({x[:2] for x in spots}) > 1:
                dropped.append(u)
                continue
            b = DAYS.index(spots[0][0]) * NH + spots[0][1] - H0
            rooms = [x[2] for x in spots]
            if prefer:
                self.pref_at[u.id] = (b, rooms)
            ok = (u.starts >> b) & 1 and (self._open(u) >> b) & 1 and self._quiet(u, b)
            taken = set()
            for (s, t, pat, dur), r, opts in zip(u.members, rooms, u.rooms):
                ok = ok and r not in taken and not self.R[r] & (pat << b) and any(x[1] == r for x in opts)
                taken.add(r)
            if ok:
                self.put(u, b, rooms)
            else:
                dropped.append(u)
        return dropped


def CNT_WEEK(m):
    return bin(m).count("1")


# ---------------------------------------------------------------- public calls
def loans_used(p, rows, owners=None):
    """Which rooms of other departments these rows use, for whom, and whether that is approved yet."""
    names = {r["id"]: r["name"] for r in p.rooms}
    room_of = {r["session_key"]: r["room_id"] for r in rows}
    out = {}
    for s in p.sessions:
        r = room_of.get(p.key_of(s))
        if r is None or p.room_rule != "own" or r in p.own_room_ids(s):
            continue
        dept = p.groups[p.root(s["group"])]["dept"]
        x = out.setdefault((dept, r), dict(
            dept_id=dept, department=p.depts.get(dept, "?"), room_id=r, room=names[r],
            owner=(owners or {}).get(r, ""), hours=0, classes=set(), approved=r in p.loans.get(dept, set())))
        x["hours"] += s["dur"]
        x["classes"].add(p.groups[p.root(s["group"])]["code"])
    out = sorted(out.values(), key=lambda x: (x["department"], -x["hours"], x["room"]))
    for x in out:
        x["classes"] = ", ".join(sorted(x["classes"]))
    return out


def _finish(p, e, stats, owners=None):
    rows = e.rows()
    out = loans_used(p, rows, owners)
    have = {r["session_key"] for r in rows}
    stats.update(placed_hours=len(rows), total_hours=sum(s["dur"] for s in p.sessions),
                 borrowed_hours=sum(x["hours"] for x in out), borrowed_rooms=len(out),
                 new_loans=sum(not x["approved"] for x in out),
                 weekend_hours=sum(r["day"] in ("Sat", "Sun") for r in rows))
    return Result(rows=rows, loans=out, waiting=[s for s in p.sessions if p.key_of(s) not in have], stats=stats)


def with_loans(p, loans):
    """The problem as it would be once `loans` are approved (nothing is saved)."""
    import copy
    q = copy.copy(p)
    q.loans = {d: set(v) for d, v in p.loans.items()}
    for x in loans:
        q.loans.setdefault(x["dept_id"], set()).add(x["room_id"])
    return q


def without_borrowed(p, rows):
    """Rows of `rows` that need no loan beyond those already approved."""
    sess = {p.key_of(s): s for s in p.sessions}
    bad = set()
    for r in rows:
        s = sess.get(r["session_key"])
        if s and p.room_rule == "own" and r["room_id"] not in (p.own_room_ids(s) | p.loan_ids(s)):
            bad.add((s["block"], s["meta"]) if s.get("block") else r["session_key"])
    keep = []
    for r in rows:
        s = sess.get(r["session_key"])
        k = (s["block"], s["meta"]) if s and s.get("block") else r["session_key"]
        if k not in bad:
            keep.append(r)
    return keep


def place(p, seconds=90, borrow=True, seed=0, progress=None, owners=None, refuse=()):
    """Build the whole timetable. progress(stage, hours placed, total hours)."""
    total = sum(s["dur"] for s in p.sessions)
    say = lambda stage: (lambda h: progress(stage, h, total)) if progress else None
    t0 = time.time()
    e = Engine(p, borrow=False, seed=seed, refuse=refuse)
    e.start()
    stats = {"first_pass": e.hours()}
    e.fill(seconds * 0.35, say("Own rooms"))
    stats["own_rooms"] = e.hours()
    if borrow and p.room_rule == "own" and len(e.at) < len(e.units):
        e.set_borrow(True)
        e.fill(seconds * 0.05, say("Finding rooms to borrow"))
        e.search(seconds * 0.20, say("Finding rooms to borrow"))
        e.return_loans(seconds * 0.10)
    left = max(3.0, seconds - (time.time() - t0))
    e.anneal(left * 0.85, progress=say("Making days compact and returning borrowed rooms"))
    e.polish(left * 0.15)
    stats["seconds"] = round(time.time() - t0, 1)
    return _finish(p, e, stats, owners)


def repair(p, rows, seconds=30, borrow=True, seed=0, progress=None, owners=None, refuse=(), tidy=0):
    """The sheets, a teacher or a room changed: keep the timetable people already have and
    move as little as possible. Classes that are still legal stay exactly where they are; only
    those in the way of a class that no longer fits are moved. `tidy`: seconds to spend making the
    result neat again, moving anything; only for drafts nobody follows yet."""
    total = sum(s["dur"] for s in p.sessions)
    e = Engine(p, borrow=False, seed=seed, refuse=refuse)
    e.place_locks()                                  # locks are honoured before anything else
    dropped = e.load(rows, prefer=True)
    t0 = time.time()
    for u in dropped + [u for u in e.units if u.id not in e.at]:
        if u.id not in e.at:
            was = e.pref_at.get(u.id)
            got = e.best_free(u, among=(1 << was[0]) & e._open(u)) if was else None   # same time, other room
            got = got or e.best_free(u)
            if got:
                e.put(u, got[1], got[2])
    say = (lambda h: progress("Repairing", h, total)) if progress else None
    for on in ((False, True) if borrow and p.room_rule == "own" else (False,)):   # smallest fix first
        if on and len(e.at) < len(e.units):
            e.set_borrow(True)
        for u in e.units:
            if u.id not in e.at and all(u.rooms) and u.starts:
                got = e.best_free(u)
                if got:
                    e.put(u, got[1], got[2])
                else:
                    e.step_aside(u)
    e.search(seconds * 0.5, say)
    if len(e.at) < len(e.units):
        e.search(seconds * 0.4, say)
    for _ in range(6):                               # send back anyone who can return by now
        back = 0
        for i, (b, rooms) in e.pref_at.items():
            u = e.units[i]
            if i not in e.at or u.fixed or (e.at[i] == b and e.room[i] == rooms):
                continue
            old = e.take(u)
            got = None
            if (e._open(u) >> b) & 1 and (u.starts >> b) & 1 and e._quiet(u, b):
                same = all(not e.R[r] & (pat << b) and any(o[1] == r for o in opts)
                           for (_, _, pat, _), r, opts in zip(u.members, rooms, u.rooms))
                got = (b, rooms) if same else None
                if got is None and old[0] != b:
                    other = e._free_rooms(u, b)
                    got = (b, other[1]) if other else None
            e.put(u, *(got or old))
            back += got is not None
        if not back:
            break
    if tidy:
        keep, e.pref_at = e.pref_at, {}
        e.anneal(tidy * 0.85)
        e.polish(tidy * 0.15)
        e.pref_at = keep
    res = _finish(p, e, {"seconds": round(time.time() - t0, 1)}, owners)
    for i, (b, rooms) in e.pref_at.items():
        u = e.units[i]
        for k, s in enumerate(u.ses):
            if i in e.at and e.at[i] == b and e.room[i][k] == rooms[k]:
                res.kept += 1
            else:
                res.moved.append(p.key_of(s))
    return res


def own_room_ceiling(p):
    """The most hours that can fit in own (and approved) rooms, even if nobody ever clashed.
    -> dict(ceiling, total, short=[(department, kind, hours that cannot fit)]) or None without OR-Tools."""
    try:
        from ortools.graph.python import max_flow
    except Exception:
        return None
    need = defaultdict(int)
    for s in p.sessions:
        rooms = frozenset(r["id"] for r in p.rooms_for(s))
        days = frozenset(d for d in DAYS if any(p.hard_ok(s, d, h) for h in TT_HOURS))
        need[p.groups[p.root(s["group"])]["dept"], s["kind"], rooms, days] += s["dur"]
    f, node, cells, arcs = max_flow.SimpleMaxFlow(), 2, {}, []
    for (dept, kind, rooms, days), h in need.items():
        g = node
        node += 1
        arcs.append((f.add_arc_with_capacity(0, g, h), dept, kind, h))
        for r in rooms:
            for d in days:
                if (r, d) not in cells:
                    cells[r, d] = node
                    node += 1
                    f.add_arc_with_capacity(cells[r, d], 1, sum((r, d, x) not in p.blocked for x in TT_HOURS))
                f.add_arc_with_capacity(g, cells[r, d], h)
    f.solve(0, 1)
    short = defaultdict(int)
    for a, dept, kind, h in arcs:
        if h - f.flow(a):
            short[p.depts.get(dept, "?"), "labs" if kind == "lab" else "classrooms"] += h - f.flow(a)
    return dict(ceiling=f.optimal_flow(), total=sum(need.values()),
                short=sorted(((d, k, h) for (d, k), h in short.items()), key=lambda x: -x[2]))
