"""The central database: schema, connection and the only write paths.

SQLite is used locally; set DATABASE_URL to a Postgres URL when hosted.
Unique indexes on (room, day, hour) and (room, date, hour) are what make a
double booking impossible, whoever is clicking and however fast.
"""
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
from sqlalchemy import (Boolean, Column, Date, DateTime, ForeignKey, Integer,
                        LargeBinary, MetaData, String, Table, Text, UniqueConstraint,
                        create_engine, delete, insert, inspect, text)

md = MetaData()
INDIA = timezone(timedelta(hours=5, minutes=30))


def now():
    """The time in India, wherever the app is hosted (cloud servers run on UTC)."""
    return datetime.now(INDIA).replace(tzinfo=None)


def today():
    return now().date()

rooms = Table(
    "rooms", md,
    Column("id", Integer, primary_key=True),
    Column("name", String(40), unique=True, nullable=False),
    Column("kind", String(12), nullable=False),          # classroom | lab
    Column("room_type", String(20)),                     # STEP | FLAT | LAB
    Column("capacity", Integer, nullable=False),
    Column("floor", Integer),
    Column("owner_label", String(200)),                  # free text from the sheet
    Column("lab_type", String(60)))                      # e.g. COMPUTER, PHYSICS

departments = Table(
    "departments", md,
    Column("id", Integer, primary_key=True),
    Column("name", String(80), unique=True, nullable=False))

department_rooms = Table(
    "department_rooms", md,
    Column("department_id", ForeignKey("departments.id"), nullable=False),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    UniqueConstraint("department_id", "room_id"))

class_groups = Table(
    "class_groups", md,
    Column("id", Integer, primary_key=True),
    Column("code", String(60), unique=True, nullable=False),
    Column("department_id", ForeignKey("departments.id")),
    Column("programme", String(60)),
    Column("year", Integer),
    Column("size", Integer, nullable=False),
    Column("parent_id", ForeignKey("class_groups.id")))  # a batch's division

teachers = Table(
    "teachers", md,
    Column("id", Integer, primary_key=True),
    Column("name", String(100), unique=True, nullable=False),
    Column("department_id", ForeignKey("departments.id")))

teaching_load = Table(
    "teaching_load", md,
    Column("id", Integer, primary_key=True),
    Column("group_id", ForeignKey("class_groups.id"), nullable=False),
    Column("subject", String(100), nullable=False),
    Column("teacher_id", ForeignKey("teachers.id"), nullable=False),
    Column("hours", Integer, nullable=False),            # hours per week
    Column("kind", String(10), nullable=False),          # lecture | lab
    Column("lab_type", String(60)),
    Column("block", String(60)),                         # elective block: rows run together
    Column("students", Integer),                         # elective strength (else group size)
    Column("service_dept_id", ForeignKey("departments.id")))  # department that teaches it (its labs are usable)

group_rooms = Table(                                     # classrooms allocated to a division (CR sheet)
    "group_rooms", md,
    Column("group_id", ForeignKey("class_groups.id"), nullable=False),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    Column("level", String(10), nullable=False),         # home (its own room) | allowed
    UniqueConstraint("group_id", "room_id"))

room_loans = Table(                                      # another department's room, approved by an admin
    "room_loans", md,
    Column("department_id", ForeignKey("departments.id"), nullable=False),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    Column("approved_by", String(120)), Column("at", DateTime),
    UniqueConstraint("department_id", "room_id"))

visiting = Table(                                        # visiting faculty and the courses they take
    "visiting", md,
    Column("id", Integer, primary_key=True),
    Column("teacher", String(100), nullable=False),
    Column("course", String(120), nullable=False),
    Column("classes", String(300)),                      # optional: "9BTI DS, 6B DS"; blank = every class
    Column("added_by", String(120)), Column("at", DateTime))

reserved = Table(                                        # hours a class is kept free (open electives)
    "reserved", md,
    Column("id", Integer, primary_key=True),
    Column("group_id", ForeignKey("class_groups.id"), nullable=False),
    Column("day", String(3), nullable=False),
    Column("hour", Integer, nullable=False),
    Column("label", String(120)))

elective_members = Table(                                # every class busy during a block
    "elective_members", md,
    Column("load_id", ForeignKey("teaching_load.id"), nullable=False),
    Column("group_id", ForeignKey("class_groups.id"), nullable=False),
    UniqueConstraint("load_id", "group_id"))

locks = Table(                                           # sessions pinned by the committee
    "locks", md,
    Column("id", Integer, primary_key=True),
    Column("group_code", String(60), nullable=False),
    Column("subject", String(100), nullable=False),
    Column("teacher", String(100), nullable=False),
    Column("n", Integer, nullable=False),                # which session of that load row
    Column("day", String(3), nullable=False),
    Column("hour", Integer, nullable=False),
    Column("room", String(40), nullable=False),
    Column("locked_by", String(120)), Column("at", DateTime),
    UniqueConstraint("group_code", "subject", "teacher", "n", name="uq_lock"))

archives = Table(                                        # past semesters' timetables
    "archives", md,
    Column("id", Integer, primary_key=True),
    Column("label", String(80), nullable=False),
    Column("created_at", DateTime), Column("created_by", String(120)),
    Column("rows_json", Text))

group_prefs = Table(
    "group_prefs", md,
    Column("group_id", ForeignKey("class_groups.id"), primary_key=True),
    Column("days_on_campus", String(40)),                # "Mon,Tue,Wed" ; blank = all
    Column("max_days", Integer),
    Column("saturday_ok", Boolean, default=True),
    Column("earliest", Integer),
    Column("latest", Integer),                           # last hour a class may END
    Column("hard", Boolean, default=False))              # soft prefs become rules

teacher_prefs = Table(
    "teacher_prefs", md,
    Column("teacher_id", ForeignKey("teachers.id"), primary_key=True),
    Column("unavailable_days", String(40)),              # "Sat" ; never broken
    Column("unavailable_hours", Text),            # "Mon-8,Mon-9" ; never broken
    Column("max_days", Integer),
    Column("preferred", String(12)),                     # morning | afternoon | blank
    Column("hard", Boolean, default=False),
    Column("kind", String(20)),                          # core | visiting | tba (real sheets)
    Column("note", String(300)))

placements = Table(                                      # the weekly timetable
    "placements", md,
    Column("id", Integer, primary_key=True),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    Column("day", String(3), nullable=False),
    Column("hour", Integer, nullable=False),
    Column("group_id", ForeignKey("class_groups.id")),
    Column("teacher_id", ForeignKey("teachers.id")),
    Column("subject", String(100)),
    Column("label", String(200)),                        # what the grid cell shows
    Column("kind", String(10)),                          # lecture | lab
    Column("session_key", String(40)),                   # groups a 2-hour lab's rows
    Column("block", String(60)),                         # elective block, if any
    Column("source", String(12), nullable=False),        # sheet|generated|unresolved|manual
    UniqueConstraint("room_id", "day", "hour", name="uq_placement_cell"))

bookings = Table(                                        # dated one-off bookings
    "bookings", md,
    Column("id", Integer, primary_key=True),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    Column("date", Date, nullable=False),
    Column("hour", Integer, nullable=False),
    Column("department", String(80)),
    Column("purpose", String(300)),
    Column("booked_by", String(120)),
    Column("booking_key", String(40)),                   # groups a multi-hour booking
    Column("created_at", DateTime),
    UniqueConstraint("room_id", "date", "hour", name="uq_booking_cell"))

unresolved = Table(                                      # sheet cells a person must read
    "unresolved", md,
    Column("id", Integer, primary_key=True),
    Column("room_id", ForeignKey("rooms.id"), nullable=False),
    Column("day", String(3)), Column("hour", Integer), Column("text", Text))

users = Table(
    "users", md,
    Column("id", Integer, primary_key=True),
    Column("email", String(120), unique=True, nullable=False),
    Column("pw_hash", String(300), nullable=False),
    Column("role", String(12), nullable=False),
    Column("department", String(80)),
    Column("must_change", Boolean))                      # signed in with a password someone else chose

audit_log = Table(
    "audit_log", md,
    Column("id", Integer, primary_key=True),
    Column("at", DateTime), Column("user", String(120)),
    Column("action", String(40)), Column("detail", Text))

settings = Table(
    "settings", md,
    Column("key", String(60), primary_key=True), Column("value", Text))

sheet_edits = Table(                                     # inbox filled by the sheet script
    "sheet_edits", md,
    Column("id", Integer, primary_key=True),
    Column("at", DateTime), Column("sheet", String(60)),
    Column("room", String(200)), Column("day", String(3)), Column("hour", Integer),
    Column("old_text", Text), Column("new_text", Text), Column("editor", String(120)),
    Column("status", String(12), default="pending"),     # pending|applied|rejected
    Column("note", Text))

sheet_links = Table(                                     # workbooks the college keeps online
    "sheet_links", md,
    Column("kind", String(12), primary_key=True),        # cr | lab | load | faculty
    Column("file_id", String(120), nullable=False),      # Google Drive file id
    Column("name", String(200)), Column("version", String(80)),   # changes whenever the file does
    Column("checked_at", DateTime), Column("changed_at", DateTime),
    Column("status", String(12)), Column("note", Text),  # ok | error | review
    Column("grid", Text),                                # last seen cells (JSON), to find what changed
    Column("content", LargeBinary))                      # last seen file: the four sheets are read together

versions = Table(                                        # every published timetable, for undo
    "versions", md,
    Column("id", Integer, primary_key=True),
    Column("at", DateTime), Column("by_user", String(120)), Column("reason", String(200)),
    Column("cells", Integer), Column("rows_json", Text))


def schema_version():
    """Changes whenever a table or column is added, so the app knows to upgrade the database."""
    return "|".join(f"{t.name}:{','.join(c.name for c in t.columns)}" for t in md.sorted_tables)


def get_engine(url=None):
    url = url or os.environ.get("DATABASE_URL") or "sqlite:///college.db"
    url = url.strip().strip("'\"")
    for start in ("postgres://", "postgresql://"):       # name the driver: SQLAlchemy 2.1 changed its default
        if url.startswith(start):
            url = "postgresql+psycopg2://" + url[len(start):]
    kw = {"pool_pre_ping": True}
    if not url.startswith("sqlite"):                     # free Postgres plans allow few connections
        kw.update(pool_size=3, max_overflow=2, pool_recycle=300,
                  connect_args={"connect_timeout": 15})
    if url.startswith("sqlite"):
        kw["connect_args"] = {"check_same_thread": False, "timeout": 30}
    return create_engine(url, **kw)


def init_db(engine):
    """Create any missing tables, and add columns that newer versions
    introduced to tables an older database already has. Safe on every start."""
    md.create_all(engine)
    insp = inspect(engine)
    with engine.begin() as c:
        for t in md.sorted_tables:
            have = {col["name"] for col in insp.get_columns(t.name)}
            for col in t.columns:
                if col.name not in have:
                    typ = col.type.compile(dialect=engine.dialect)
                    c.execute(text(f'ALTER TABLE {t.name} ADD COLUMN "{col.name}" {typ}'))
        if engine.dialect.name == "postgresql":          # columns that were too short in older versions
            for table, col, typ in (("teacher_prefs", "unavailable_hours", "TEXT"),
                                    ("sheet_edits", "room", "VARCHAR(200)")):
                now = next(x["type"] for x in insp.get_columns(table) if x["name"] == col)
                if getattr(now, "length", None) and (typ == "TEXT" or now.length < 200):
                    c.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE {typ}"))
    # The database itself refuses a teacher in two places, or a class in two places, in the same
    # hour - as it already does for rooms - whatever code or person writes to it.
    for name, sql in (
            ("uq_teacher_hour", "placements (teacher_id, day, hour) where source in ('generated', 'manual')"),
            ("uq_group_hour", "placements (group_id, day, hour) where source in ('generated', 'manual') "
                              "and block is null")):
        try:
            with engine.begin() as c:
                c.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {sql}"))
        except Exception:                                # an old timetable that already has a clash
            pass


def q(engine, sql, **params):
    with engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), params)]


def df(engine, sql, **params):
    return pd.DataFrame(q(engine, sql, **params))


def run(engine, sql, **params):
    with engine.begin() as c:
        c.execute(text(sql), params)


def log(engine, user, action, detail=""):
    with engine.begin() as c:
        c.execute(insert(audit_log).values(at=now(), user=user,
                                           action=action, detail=str(detail)[:2000]))


def get_setting(engine, key, default=None):
    r = q(engine, "select value from settings where key=:k", k=key)
    return r[0]["value"] if r else default


def set_setting(engine, key, value):
    with engine.begin() as c:
        c.execute(delete(settings).where(settings.c.key == key))
        c.execute(insert(settings).values(key=key, value=str(value)))


def insert_rows(c, table, rows, size=300):
    """Insert many rows with a few statements. On a hosted database every statement is a round
    trip, so one per row would make an import take minutes."""
    for i in range(0, len(rows), size):
        c.execute(insert(table).values(rows[i:i + size]))


def insert_ids(c, table, rows):
    """Like insert_rows, for a table with an `id`. -> the new ids, in the order of `rows`."""
    if not rows:
        return []
    if c.dialect.name == "postgresql":
        ids = sorted(c.execute(text(f"select nextval(pg_get_serial_sequence('{table.name}', 'id')) "
                                    "from generate_series(1, :n)"), {"n": len(rows)}).scalars())
    else:
        top = c.execute(text(f"select coalesce(max(id), 0) from {table.name}")).scalar()
        ids = list(range(top + 1, top + 1 + len(rows)))
    insert_rows(c, table, [{**r, "id": i} for r, i in zip(rows, ids)])
    return ids


def replace_placements(engine, rows, source, clear_sources=None):
    """Swap in a new weekly timetable in ONE transaction: either all of it
    lands or none of it does. `clear_sources` are wiped first (defaults to
    just `source`)."""
    clear = list(clear_sources or [source])
    with engine.begin() as c:
        c.execute(delete(placements).where(placements.c.source.in_(clear)))
        if rows:
            insert_rows(c, placements, [{**r, "source": source} for r in rows])


def room_ids(engine):
    return {r["name"]: r["id"] for r in q(engine, "select id, name from rooms")}
