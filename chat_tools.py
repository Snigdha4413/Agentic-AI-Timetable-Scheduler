"""Read-only timetable query tools used by the admin chatbot."""

from datetime import date as Date, datetime
from typing import Optional

from sqlalchemy.engine import Engine

import db
import finder
import views
from constants import DAYS


_engine: Optional[Engine] = None


def set_engine(engine: Engine) -> None:
    """Set the database used by the chatbot tools."""
    global _engine
    _engine = engine


def _get_engine(engine: Optional[Engine] = None) -> Engine:
    global _engine
    if engine is not None:
        return engine
    if _engine is not None:
        return _engine
    return db.get_engine()


def _parse_date(value: Date | str) -> Date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, Date):
        return value
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def _partial_matches(rows: list[dict], name: str, field: str = "name") -> list[dict]:
    needle = (name or "").strip().lower()
    if not needle:
        return []
    exact = [row for row in rows if str(row.get(field, "")).strip().lower() == needle]
    if exact:
        return exact
    return [row for row in rows if needle in str(row.get(field, "")).strip().lower()]


def _teacher_match(engine: Engine, name: str) -> dict:
    rows = db.q(engine, "select t.id, t.name, t.department_id, d.name as department "
                         "from teachers t left join departments d on d.id=t.department_id "
                         "order by t.name")
    if not rows:
        return {"found": False, "reason": "Teacher data is not loaded."}
    matches = _partial_matches(rows, name)
    if not matches:
        return {"found": False, "reason": f"No teacher name matches '{name}'."}
    if len(matches) > 1:
        return {"found": False, "reason": "Multiple teachers match.",
                "matches": [row["name"] for row in matches],
                "ask": "Which teacher did you mean?"}
    return {"found": True, "row": matches[0]}


def _room_match(engine: Engine, name: str) -> dict:
    rows = db.q(engine, "select id, name, kind, room_type, capacity, floor "
                         "from rooms order by name")
    if not rows:
        return {"found": False, "reason": "Room data is not loaded."}
    matches = _partial_matches(rows, name)
    if not matches:
        return {"found": False, "reason": f"No room name matches '{name}'."}
    if len(matches) > 1:
        return {"found": False, "reason": "Multiple rooms match.",
                "matches": [row["name"] for row in matches],
                "ask": "Which room did you mean?"}
    return {"found": True, "row": matches[0]}


def _class_match(engine: Engine, name: str) -> dict:
    rows = db.q(engine, "select g.id, g.code, g.parent_id, d.name as department "
                         "from class_groups g left join departments d on d.id=g.department_id "
                         "order by g.code")
    if not rows:
        return {"found": False, "reason": "Class data is not loaded."}
    matches = _partial_matches(rows, name, "code")
    if not matches:
        return {"found": False, "reason": f"No class name matches '{name}'."}
    if len(matches) > 1:
        return {"found": False, "reason": "Multiple classes match.",
                "matches": [row["code"] for row in matches],
                "ask": "Which class did you mean?"}
    return {"found": True, "row": matches[0]}


def is_teacher_free(
    teacher: str,
    date: Date | str,
    hour: int,
) -> dict:
    """Check whether a teacher is free at one 24-hour start time on a date."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    match = _teacher_match(eng, teacher)
    if not match["found"]:
        return match
    row = match["row"]
    day = DAYS[on.weekday()]
    prefs = db.q(eng, "select unavailable_days, unavailable_hours from teacher_prefs "
                      "where teacher_id=:i", i=row["id"])
    unavailable_days = set()
    unavailable_hours = set()
    if prefs:
        unavailable_days = {x.strip() for x in (prefs[0]["unavailable_days"] or "").split(",") if x.strip()}
        unavailable_hours = {x.strip() for x in (prefs[0]["unavailable_hours"] or "").split(",") if x.strip()}
    reason = None
    if day in unavailable_days:
        reason = f"Teacher preference marks {day} unavailable."
    if f"{day}-{int(hour)}" in unavailable_hours:
        reason = f"Teacher preference marks {day}-{int(hour)} unavailable."
    placed = db.q(eng, """select p.subject, p.label, p.kind, r.name as room
                          from placements p join rooms r on r.id=p.room_id
                          where p.teacher_id=:t and p.day=:d and p.hour=:h""",
                  t=row["id"], d=day, h=int(hour))
    if placed and reason is None:
        reason = "Teacher has a placement."
    return {
        "ok": True,
        "teacher": row["name"],
        "date": on.isoformat(),
        "weekday": day,
        "hour": int(hour),
        "free": reason is None,
        "reason": reason,
        "placements": placed,
    }


def teacher_schedule(
    teacher: str,
    date: Date | str,
) -> dict:
    """Return a teacher's placements for the weekday mapped from a date."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    match = _teacher_match(eng, teacher)
    if not match["found"]:
        return match
    row = match["row"]
    day = DAYS[on.weekday()]
    rows = db.q(eng, """select p.hour, p.subject, p.label, p.kind, r.name as room,
                               g.code as class_group
                        from placements p join rooms r on r.id=p.room_id
                        left join class_groups g on g.id=p.group_id
                        where p.teacher_id=:t and p.day=:d
                        order by p.hour, r.name""",
                t=row["id"], d=day)
    return {"ok": True, "teacher": row["name"], "date": on.isoformat(),
            "weekday": day, "schedule": rows}


def free_teachers(
    date: Date | str,
    hour: int,
    department: Optional[str] = None,
) -> dict:
    """List loaded teachers who are free at a date and 24-hour start time."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    rows = db.q(eng, "select t.id, t.name, d.name as department "
                     "from teachers t left join departments d on d.id=t.department_id "
                     "order by t.name")
    if not rows:
        return {"ok": False, "reason": "Teacher data is not loaded.",
                "date": on.isoformat(), "hour": int(hour)}
    if department:
        needle = department.strip().lower()
        rows = [r for r in rows if needle in (r["department"] or "").lower()]
        if not rows:
            return {"ok": False, "reason": f"No teachers match department '{department}'.",
                    "date": on.isoformat(), "hour": int(hour)}
    free = []
    for row in rows:
        result = is_teacher_free(row["name"], on, int(hour))
        if result.get("free"):
            free.append(row["name"])
    return {"ok": True, "date": on.isoformat(), "weekday": DAYS[on.weekday()],
            "hour": int(hour), "department": department, "free_teachers": free}


def free_rooms(
    date: Date | str,
    start_hour: int,
    duration: int,
    kind: str,
    seats: int,
    department: Optional[str] = None,
) -> dict:
    """Find rooms using finder.find_rooms, including dated bookings and placements."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    room_kind = "lab" if str(kind).lower().startswith("lab") else "classroom"
    rooms = finder.find_rooms(
        eng, on, int(start_hour), int(duration), room_kind, int(seats),
        department=department,
    )
    return {"ok": True, "date": on.isoformat(), "weekday": DAYS[on.weekday()],
            "start_hour": int(start_hour), "duration": int(duration),
            "kind": room_kind, "seats": int(seats), "department": department,
            "free_rooms": rooms}


def room_schedule(
    room: str,
    date: Date | str,
) -> dict:
    """Return weekly placements and dated bookings for a room on a date."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    match = _room_match(eng, room)
    if not match["found"]:
        return match
    row = match["row"]
    day = DAYS[on.weekday()]
    weekly = db.q(eng, """select p.hour, p.subject, p.label, p.kind,
                                 t.name as teacher, g.code as class_group
                          from placements p
                          left join teachers t on t.id=p.teacher_id
                          left join class_groups g on g.id=p.group_id
                          where p.room_id=:r and p.day=:d order by p.hour""",
                  r=row["id"], d=day)
    dated = db.q(eng, """select hour, department, purpose, booked_by
                         from bookings where room_id=:r and date=:d order by hour""",
                 r=row["id"], d=on)
    grid = views.grid(eng, "room", row["name"], on)
    return {"ok": True, "room": row["name"], "date": on.isoformat(),
            "weekday": day, "schedule": weekly, "dated_bookings": dated,
            "grid": grid.to_dict()}


def class_schedule(
    class_group: str,
    date: Date | str,
) -> dict:
    """Return a class timetable using views.grid so batches and electives are correct."""
    eng = _get_engine()
    try:
        on = _parse_date(date)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "A valid date is required (YYYY-MM-DD)."}
    match = _class_match(eng, class_group)
    if not match["found"]:
        return match
    row = match["row"]
    day = DAYS[on.weekday()]
    grid = views.grid(eng, "student", row["code"], on)
    cells = []
    if day in grid.columns:
        for hour_label, text in grid[day].items():
            if text:
                cells.append({"time": str(hour_label), "details": str(text)})
    return {"ok": True, "class": row["code"], "date": on.isoformat(),
            "weekday": day, "schedule": cells}


def timetable_status() -> dict:
    """How complete the live timetable is: hours placed, classes with no place yet, and any rule broken."""
    import solver
    import validate
    import versions
    engine = _get_engine()
    p, rows = solver.load_problem(engine), versions.live_rows(engine)
    have = {r["session_key"] for r in rows}
    waiting = [f"{p.groups[s['group']]['code']} {s['subject']}" for s in p.sessions if p.key_of(s) not in have]
    return {"hours_placed": len(rows), "hours_needed": sum(s["dur"] for s in p.sessions),
            "classes_without_a_place": waiting[:40], "how_many_without_a_place": len(waiting),
            "problems": validate.audit(p, rows)[:10]}


def sheet_changes(limit: int = 20) -> dict:
    """The latest edits that arrived from the college's linked workbooks, and whether each was applied."""
    engine = _get_engine()
    rows = db.q(engine, "select at, sheet, room, day, hour, new_text, status, note from sheet_edits "
                        "order by id desc limit :n", n=max(1, min(int(limit), 50)))
    links = db.q(engine, "select kind, name, status, note, checked_at from sheet_links")
    return {"workbooks": [{k: str(v) for k, v in r.items()} for r in links],
            "edits": [{k: str(v) for k, v in r.items()} for r in rows]}


def substitutes(teacher: str, day: str, hour: int) -> dict:
    """Who could stand in for a teacher at a weekday (Mon..Sun) and start hour: teachers of the same
    department with no class then, those already on campus that day first."""
    engine = _get_engine()
    match = _teacher_match(engine, teacher)
    if not match["found"]:
        return match
    import solver
    p = solver.load_problem(engine)
    me, day, hour = match["row"]["id"], str(day)[:3].title(), int(hour)
    if day not in DAYS:
        return {"found": False, "reason": "Give the day as Mon to Sun."}
    busy = {}
    for r in db.q(engine, "select teacher_id, hour from placements where day=:d and teacher_id is not null", d=day):
        busy.setdefault(r["teacher_id"], set()).add(r["hour"])
    out = []
    for t, v in p.teachers.items():
        if t == me or v["dept"] != p.teachers[me]["dept"] or v["name"].startswith("TBA"):
            continue
        hours = busy.get(t, set())
        if hour in hours or not p.teacher_free(t, day, hour) or not solver.teacher_day_ok(p, hours | {hour}):
            continue
        out.append({"teacher": v["name"], "on_campus_that_day": bool(hours), "hours_that_day": len(hours)})
    out.sort(key=lambda x: (not x["on_campus_that_day"], x["hours_that_day"], x["teacher"]))
    return {"found": True, "for": match["row"]["name"], "day": day, "hour": hour, "free_colleagues": out[:12],
            "note": "Free and in the same department. Whether they can teach the subject is not on file."}
