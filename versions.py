"""Publishing, undo, and safe updates when the college's sheets change.

  publish(...)          the ONLY way a generated timetable goes live: re-checked
                        against the database as it is now, the old one is kept
  undo / restore(...)   put an earlier published timetable back
  stage_update(...)     new versions of the four sheets -> a private copy of the
                        database where the change is made, the timetable is
                        repaired and everything is checked. Nothing is live yet.
  apply_update(...)     copy that checked result into the live database in one
                        transaction (all of it, or none of it)

Classes are matched between versions by what they are (class, subject, lecture
or lab, elective block, teacher), never by database ids, which change.
"""
import hashlib
import json
import os
import tempfile
from collections import defaultdict
from datetime import datetime

from sqlalchemy import delete, insert, select, text

import db
import fullload
import loans
import real_import
import solver
import validate

KEEP_VERSIONS = 30
LIVE = ("generated", "manual")
# tables an update from the sheets rewrites, parents first
PLANNING = [db.departments, db.rooms, db.teachers, db.class_groups, db.department_rooms, db.teaching_load,
            db.group_rooms, db.room_loans, db.visiting, db.reserved, db.elective_members, db.locks,
            db.group_prefs, db.teacher_prefs, db.placements, db.unresolved]


# ---------------------------------------------------------------- identity
def _who(code, subject, kind, block):
    return code, subject, kind, block or ""


def identities(p, rows):
    """Placement rows as plain, id-free records (one per class session)."""
    room = {r["id"]: r["name"] for r in p.rooms}
    sess = {p.key_of(s): s for s in p.sessions}
    first = {}
    for r in rows:
        k = r.get("session_key")
        if k in sess and (k not in first or r["hour"] < first[k]["hour"]):
            first[k] = r
    out = []
    for k, r in first.items():
        s = sess[k]
        out.append(dict(code=p.groups[s["group"]]["code"], subject=s["subject"], kind=s["kind"],
                        block=s.get("block") or "", teacher=p.teachers[s["teacher"]]["name"], n=s["n"],
                        dur=s["dur"], day=r["day"], hour=r["hour"], room=room.get(r["room_id"], "?")))
    return out


def rows_for(p, records):
    """Records -> placement rows for problem `p`, plus the records that no longer have a class.
    Only matches them up; legality is checked by whoever loads the rows."""
    want = defaultdict(list)
    for s in sorted(p.sessions, key=lambda s: (s["n"], s["id"])):
        want[_who(p.groups[s["group"]]["code"], s["subject"], s["kind"], s.get("block"))].append(s)
    room = {r["name"]: r["id"] for r in p.rooms}
    times, rooms, left, gone = {}, {}, [], []

    def use(s, x):
        times[s["id"]], rooms[s["id"]] = (x["day"], x["hour"]), room.get(x["room"], -1)

    for x in sorted(records, key=lambda x: x["n"]):           # same teacher and same number first
        pool = want.get(_who(x["code"], x["subject"], x["kind"], x["block"]), [])
        s = next((s for s in pool if p.teachers[s["teacher"]]["name"] == x["teacher"] and s["n"] == x["n"]
                  and s["dur"] == x["dur"]), None)
        if s is None:
            left.append(x)
        else:
            pool.remove(s)
            use(s, x)
    for x in left:                                            # then the same course with a new teacher
        pool = want.get(_who(x["code"], x["subject"], x["kind"], x["block"]), [])
        s = next((s for s in pool if s["dur"] == x["dur"] and (not x["block"] or s["n"] == x["n"])), None)
        if s is None:
            gone.append(x)
        else:
            pool.remove(s)
            use(s, x)
    return solver.to_rows(p, times, rooms), gone


def live_rows(engine):
    return db.q(engine, "select * from placements where source in ('generated', 'manual')")


def fingerprint(engine):
    """Changes when the live timetable, the classes or the approved rooms change."""
    h = hashlib.sha256()
    for sql in ("select room_id, day, hour, session_key from placements where source <> 'sheet' "
                "order by room_id, day, hour",
                "select id, group_id, teacher_id, hours, subject from teaching_load order by id",
                "select department_id, room_id from room_loans order by department_id, room_id",
                "select group_code, subject, teacher, n, day, hour, room from locks order by id",
                "select teacher_id, unavailable_days, unavailable_hours from teacher_prefs order by teacher_id"):
        h.update(repr([tuple(r.values()) for r in db.q(engine, sql)]).encode())
    return h.hexdigest()[:24]


# ---------------------------------------------------------------- publish and undo
def save_version(engine, user, reason, c=None):
    """Keep the timetable that is live now. -> version id or None if there is none."""
    rows = live_rows(engine)
    if not rows:
        return None
    rec = identities(solver.load_problem(engine), rows)
    row = dict(at=db.now(), by_user=user, reason=reason[:200], cells=len(rows), rows_json=json.dumps(rec))

    def write(c):
        vid = c.execute(insert(db.versions).values(**row)).inserted_primary_key[0]
        old = c.execute(select(db.versions.c.id).order_by(db.versions.c.id.desc()).offset(KEEP_VERSIONS)).scalars().all()
        if old:
            c.execute(delete(db.versions).where(db.versions.c.id.in_(old)))
        return vid
    if c is not None:
        return write(c)
    with engine.begin() as c:
        return write(c)


def publish(engine, rows, user, reason="Generated", loans_needed=()):
    """Make `rows` the live timetable. Checked again first, against the classes, teachers, bookings
    and approved rooms as they are in the database NOW. -> (ok, problems)."""
    p = solver.load_problem(engine)
    need = [x for x in loans_needed if x["room_id"] not in p.loans.get(x["dept_id"], set())]
    if need:
        return False, [f"{x['department']} still needs approval to use {x['room']}." for x in need]
    errors = validate.audit(p, rows)
    if errors:
        return False, errors
    with engine.begin() as c:
        save_version(engine, user, f"before: {reason}", c)
        c.execute(delete(db.placements).where(db.placements.c.source.in_(["generated", "sheet", "manual"])))
        db.insert_rows(c, db.placements, [{**{k: r.get(k) for k in (
            "room_id", "day", "hour", "group_id", "teacher_id", "subject", "label", "kind", "session_key", "block")},
            "source": "generated"} for r in rows])
    db.log(engine, user, "publish", f"{reason}: {len(rows)} hours")
    return True, []


def history(engine):
    return db.df(engine, "select id, at, by_user, reason, cells from versions order by id desc")


def restore(engine, version_id, user):
    """Put an earlier version back. Classes that no longer exist, or whose old place breaks a rule
    now, are left out and listed. -> (ok, message, left out)."""
    v = db.q(engine, "select * from versions where id=:i", i=int(version_id))
    if not v:
        return False, "That version no longer exists.", []
    p = solver.load_problem(engine)
    rows, gone = rows_for(p, json.loads(v[0]["rows_json"]))
    e = fullload.Engine(p)
    dropped = e.load(rows)
    out = [f"{x['code']} · {x['subject']}: no longer in the teaching load" for x in gone]
    out += [f"{p.groups[s['group']]['code']} · {s['subject']}: its old place breaks a rule now"
            for u in dropped for s in u.ses]
    ok, problems = publish(engine, e.rows(), user, f"went back to version {version_id}")
    if not ok:
        return False, "It could not be restored: " + problems[0], problems
    return True, f"Version {version_id} is live again ({len(e.rows())} class hours).", out


# ---------------------------------------------------------------- copying databases
def copy_tables(src, dst_conn, tables, wipe=True):
    """Copy whole tables with their ids. Used for staging and for moving to a hosted database."""
    from sqlalchemy import null
    rows = {}
    with src.connect() as c:
        for t in tables:
            rows[t.name] = [dict(r._mapping) for r in c.execute(select(t))]
    if wipe:
        if db.class_groups in tables:
            dst_conn.execute(db.class_groups.update().values(parent_id=null()))
        for t in reversed(tables):
            dst_conn.execute(delete(t))
    for t in tables:
        rs = rows[t.name]
        if t is db.class_groups:                              # divisions before their batches
            rs = sorted(rs, key=lambda r: r["parent_id"] is not None)
            top = [r for r in rs if r["parent_id"] is None]
            db.insert_rows(dst_conn, t, top)
            db.insert_rows(dst_conn, t, rs[len(top):])
        elif t is db.sheet_links:                             # large file contents: one at a time
            for r in rs:
                dst_conn.execute(insert(t).values(**r))
        else:
            db.insert_rows(dst_conn, t, rs)
    fix_sequences(dst_conn, tables)
    return {k: len(v) for k, v in rows.items()}


def fix_sequences(conn, tables):
    """Postgres: continue numbering after the ids that were copied in."""
    if conn.dialect.name != "postgresql":
        return
    for t in tables:
        if "id" in t.c:
            conn.execute(text(f"select setval(pg_get_serial_sequence('{t.name}', 'id'), "
                              f"(select coalesce(max(id), 0) + 1 from {t.name}), false)"))


# ---------------------------------------------------------------- the sheets changed
def _load_summary(engine):
    out = defaultdict(lambda: [0, set()])
    for r in db.q(engine, """select g.code, l.subject, l.kind, l.hours, l.block, t.name as teacher from teaching_load l
                             join class_groups g on g.id = l.group_id join teachers t on t.id = l.teacher_id"""):
        x = out[r["code"], r["subject"], r["kind"]]
        x[0] += r["hours"]
        x[1].add(r["teacher"])
    return out


def load_changes(old, new):
    """What differs between two teaching loads, in plain words."""
    out = []
    for k in sorted(set(old) | set(new)):
        what = f"{k[0]} · {k[1]} ({'lab' if k[2] == 'lab' else 'lecture'})"
        if k not in new:
            out.append(dict(change="removed", course=what, detail=f"{old[k][0]} h a week"))
        elif k not in old:
            out.append(dict(change="added", course=what, detail=f"{new[k][0]} h a week, {', '.join(sorted(new[k][1]))}"))
        else:
            if old[k][0] != new[k][0]:
                out.append(dict(change="hours", course=what, detail=f"{old[k][0]} h to {new[k][0]} h a week"))
            a, b = sorted(old[k][1]), sorted(new[k][1])
            if a != b and not (all(x.startswith("TBA") for x in a + b)):
                out.append(dict(change="teacher", course=what, detail=f"{', '.join(a)} to {', '.join(b)}"))
    return out


def stage_update(engine, files, user, seconds=60, progress=None):
    """files: dict load/faculty/cr/lab -> path, file or bytes. Works on a private copy.
    -> dict describing the result; pass it to apply_update."""
    import io
    files = {k: io.BytesIO(v) if isinstance(v, (bytes, bytearray)) else v for k, v in files.items()}
    data = real_import.read_all(files["load"], files["faculty"], files["cr"], files["lab"])
    print_before = fingerprint(engine)
    path = os.path.join(tempfile.mkdtemp(prefix="timetable-"), "staged.db")
    copy = db.get_engine("sqlite:///" + path)
    db.init_db(copy)
    others = [db.settings, db.bookings]
    with copy.begin() as c:
        copy_tables(engine, c, PLANNING + others)
    p_old = solver.load_problem(copy)
    records = identities(p_old, live_rows(copy))
    old_load = _load_summary(copy)
    keep_settings = {r["key"]: r["value"] for r in db.q(copy, "select key, value from settings")}
    keep_loans = db.q(copy, "select d.name as dept, r.name as room, l.approved_by, l.at from room_loans l "
                            "join departments d on d.id = l.department_id join rooms r on r.id = l.room_id")
    keep_locks = db.q(copy, "select * from locks")
    by_hand = db.q(copy, "select t.name, x.* from teacher_prefs x join teachers t on t.id = x.teacher_id "
                         "where x.note like 'set to %'")
    first_time = not old_load
    real_import.save(copy, data, user)
    # decisions people made in the app survive a new version of the sheets
    with copy.begin() as c:
        dept = {r.name: r.id for r in c.execute(select(db.departments.c.id, db.departments.c.name))}
        room = {r.name: r.id for r in c.execute(select(db.rooms.c.id, db.rooms.c.name))}
        teacher = {r.name: r.id for r in c.execute(select(db.teachers.c.id, db.teachers.c.name))}
        db.insert_rows(c, db.room_loans, [dict(department_id=dept[x["dept"]], room_id=room[x["room"]],
                                               approved_by=x["approved_by"], at=_when(x["at"]))
                                          for x in keep_loans if x["dept"] in dept and x["room"] in room])
        db.insert_rows(c, db.locks, [{**{k: v for k, v in x.items() if k != "id"}, "at": _when(x["at"])}
                                     for x in keep_locks])
        for x in by_hand:
            if x["name"] in teacher:
                c.execute(db.teacher_prefs.update().where(db.teacher_prefs.c.teacher_id == teacher[x["name"]]).values(
                    **{k: x[k] for k in ("unavailable_days", "unavailable_hours", "max_days", "preferred",
                                         "hard", "kind", "note")}))
    if not first_time:
        for k, v in keep_settings.items():
            db.set_setting(copy, k, v)
    p = solver.load_problem(copy)
    rows, gone = rows_for(p, records)
    owners = loans._owners(copy)
    if rows:
        res = fullload.repair(p, rows, seconds, progress=progress, owners=owners)
    else:
        res = fullload.place(p, seconds, progress=progress, owners=owners)
    errors = validate.audit(fullload.with_loans(p, res.loans), res.rows)
    ident = lambda x: (x["code"], x["subject"], x["kind"], x["block"], x["teacher"], x["n"])
    spot = lambda x: (x["day"], x["hour"], x["room"])
    was_at, now_at = defaultdict(list), defaultdict(list)     # some courses share a name: compare as groups
    for x in records:
        was_at[ident(x)].append(x)
    for x in identities(p, res.rows):
        now_at[ident(x)].append(x)
    moved = []
    for k, xs in now_at.items():
        old, new = list(was_at.get(k, [])), []
        for x in xs:
            same = next((o for o in old if spot(o) == spot(x)), None)
            if same:
                old.remove(same)
            else:
                new.append(x)
        for o, x in zip(old, new):
            moved.append({"Class": x["code"], "Subject": x["subject"], "Teacher": x["teacher"],
                          "Was": f"{o['day']} {o['hour']}:00 {o['room']}",
                          "Now": f"{x['day']} {x['hour']}:00 {x['room']}"})
    return dict(path=path, before=print_before, rows=res.rows, loans=res.loans, stats=res.stats,
                errors=errors, moved=moved, kept=sum(map(len, now_at.values())) - len(moved) - (0 if records else len(p.sessions)), summary=real_import.summary(data),
                changes=[] if first_time else load_changes(old_load, _load_summary(copy)),
                removed=[f"{x['code']} · {x['subject']}" for x in gone], notes=dict(data.notes),
                waiting=[f"{p.groups[s['group']]['code']} · {s['subject']}" for s in res.waiting])


def _when(v):
    return datetime.fromisoformat(v) if isinstance(v, str) else v


def apply_update(engine, staged, user):
    """Make a staged update live. `staged['loans']` must have been approved by the person clicking.
    -> (ok, message)."""
    if staged["errors"]:
        return False, "The staged timetable breaks a rule, so it was not applied: " + staged["errors"][0]
    if fingerprint(engine) != staged["before"]:
        return False, ("Someone changed the timetable, the classes or the approved rooms since this preview "
                       "was made. Preview again so their change is not lost.")
    copy = db.get_engine("sqlite:///" + staged["path"])
    loans.approve(copy, [(x["dept_id"], x["room_id"]) for x in staged["loans"] if not x["approved"]], user)
    db.replace_placements(copy, staged["rows"], "generated", ["generated", "sheet", "manual"])
    p = solver.load_problem(copy)
    errors = validate.audit(p, live_rows(copy))
    if errors:
        return False, "The final check failed, so nothing was changed: " + errors[0]
    with engine.begin() as c:
        save_version(engine, user, "before: update from the sheets", c)
        _replace_planning(copy, c)
        for r in db.q(copy, "select key, value from settings"):
            if not c.execute(db.settings.update().where(db.settings.c.key == r["key"]).values(value=r["value"])).rowcount:
                c.execute(insert(db.settings).values(**r))
    db.log(engine, user, "update from sheets", dict(kept=staged["kept"], moved=len(staged["moved"]),
                                                    changes=len(staged["changes"]), **staged["stats"]))
    return True, (f"Updated. {staged['kept']} class sessions stayed exactly where they were and "
                  f"{len(staged['moved'])} moved.")


def _replace_planning(copy, c):
    """Swap the planning tables. Rooms and departments keep their ids, because bookings point at them."""
    stay = [db.departments, db.rooms]
    rest = [t for t in PLANNING if t not in stay]
    c.execute(db.class_groups.update().values(parent_id=None))
    for t in reversed(rest):
        c.execute(delete(t))
    with copy.connect() as x:
        for t in stay:
            have = set(c.execute(select(t.c.id)).scalars())
            rows = [dict(r._mapping) for r in x.execute(select(t))]
            for r in rows:
                if r["id"] in have:
                    c.execute(t.update().where(t.c.id == r["id"]).values(**{k: v for k, v in r.items() if k != "id"}))
            db.insert_rows(c, t, [r for r in rows if r["id"] not in have])
    fix_sequences(c, stay)
    copy_tables(copy, c, rest, wipe=False)
