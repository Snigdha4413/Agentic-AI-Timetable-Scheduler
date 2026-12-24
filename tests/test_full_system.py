"""The full-load engine, publishing with undo, the live link to the college's sheets and the Excel mirror.
Uses small made-up workbooks, so it runs without the college's files."""
import io
from datetime import timedelta

import openpyxl
import pytest
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

import chat_tools
import db
import fullload
import importer
import livesheets
import mirror
import sample_data
import solver
import validate
import versions
from constants import DAYS


# ------------------------------------------------------------ engine
@pytest.fixture
def college(engine):
    sample_data.make_college(engine, scale=0.25)
    return engine


def test_places_everything_and_passes_the_audit(college):
    p = solver.load_problem(college)
    r = fullload.place(p, 6)
    assert r.stats["placed_hours"] == r.stats["total_hours"] and not r.waiting
    assert validate.audit(p, r.rows) == []


def tight(engine):
    """Two departments, one classroom each; department A has more hours than its room holds."""
    with engine.begin() as c:
        c.execute(insert(db.departments), [dict(id=1, name="A"), dict(id=2, name="B")])
        c.execute(insert(db.rooms), [dict(id=1, name="R1", kind="classroom", capacity=60),
                                     dict(id=2, name="R2", kind="classroom", capacity=60)])
        c.execute(insert(db.department_rooms), [dict(department_id=1, room_id=1), dict(department_id=2, room_id=2)])
        c.execute(insert(db.class_groups), [dict(id=i, code=f"G{i}", department_id=1 if i < 4 else 2, year=3, size=50)
                                            for i in range(1, 5)])
        c.execute(insert(db.group_rooms), [dict(group_id=i, room_id=1 if i < 4 else 2, level="allowed")
                                           for i in range(1, 5)])
        c.execute(insert(db.teachers), [dict(id=i, name=f"T{i}", department_id=1) for i in range(1, 17)])
        c.execute(insert(db.teaching_load), [
            dict(id=(g - 1) * 4 + k + 1, group_id=g, subject=f"S{k}", teacher_id=(g - 1) * 4 + k + 1, hours=6,
                 kind="lecture") for g in range(1, 5) for k in range(4)])
    db.set_setting(engine, "room_rule", "own")
    return engine


def test_borrows_only_what_cannot_fit_and_says_so(engine):
    p = solver.load_problem(tight(engine))                   # A needs 72 h, its room offers 60 h a week
    c = fullload.own_room_ceiling(p)
    assert (c["ceiling"], c["total"]) == (84, 96) and c["short"] == [("A", "classrooms", 12)]
    alone = fullload.place(p, 5, borrow=False)
    assert alone.stats["placed_hours"] == 84 and not alone.loans
    r = fullload.place(p, 8)
    assert r.stats["placed_hours"] == 96
    assert [(x["department"], x["room"], x["approved"]) for x in r.loans] == [("A", "R2", False)]
    assert 12 <= r.stats["borrowed_hours"] <= 14
    assert validate.audit(p, r.rows), "an unapproved room must fail the audit"
    assert validate.audit(fullload.with_loans(p, r.loans), r.rows) == []


def test_a_refused_room_is_never_used(engine):
    p = solver.load_problem(tight(engine))
    r = fullload.place(p, 5, refuse={(1, 2)})
    assert not r.loans and r.stats["placed_hours"] == 84


def test_repair_leaves_everyone_else_alone(college):
    p = solver.load_problem(college)
    rows = fullload.place(p, 5).rows
    x = next(r for r in rows if r["kind"] == "lecture" and not r["block"])
    p2 = solver.load_problem(college)                        # that teacher is suddenly away at that hour
    p2.tpref.setdefault(x["teacher_id"], dict(off=set(), max_days=None, preferred=None, hard=False))["off"].add(
        (x["day"], x["hour"]))
    r = fullload.repair(p2, rows, 5)
    assert r.stats["placed_hours"] == len(rows) and validate.audit(p2, r.rows) == []
    assert x["session_key"] in r.moved and len(r.moved) <= 4


# ------------------------------------------------------------ database and publishing
def test_database_refuses_a_teacher_in_two_places(engine):
    tight(engine)
    row = dict(day="Mon", hour=9, teacher_id=1, source="generated")
    with engine.begin() as c:
        c.execute(insert(db.placements).values(room_id=1, group_id=1, **row))
    with pytest.raises(IntegrityError):
        with engine.begin() as c:
            c.execute(insert(db.placements).values(room_id=2, group_id=2, **row))


def test_hosted_address_names_a_driver_that_is_installed():
    for url in ("postgres://u:p@h/d", "postgresql://u:p@h/d", ' "postgresql://u:p@h/d" '):
        assert db.get_engine(url.strip()).dialect.driver == "psycopg2"


def test_publish_checks_again_and_can_be_undone(engine):
    p = solver.load_problem(tight(engine))
    first = fullload.place(p, 3, borrow=False).rows
    assert versions.publish(engine, first, "me") == (True, [])
    second = fullload.place(p, 3, borrow=False, seed=9).rows
    assert versions.publish(engine, second, "me")[0]
    ok, _, out = versions.restore(engine, versions.history(engine)["id"].iloc[0], "me")
    assert ok and not out
    spot = lambda rows: sorted((r["session_key"], r["day"], r["hour"], r["room_id"]) for r in rows)
    assert spot(versions.live_rows(engine)) == spot(first)
    db.run(engine, "delete from teaching_load where id=1")   # the draft is now out of date
    ok, why = versions.publish(engine, second, "me")
    assert not ok and "not in the teaching load" in why[0]
    assert spot(versions.live_rows(engine)) == spot(first)


def test_copy_tables_keeps_everything(college, tmp_path):
    other = db.get_engine(f"sqlite:///{tmp_path / 'b.db'}")
    db.init_db(other)
    with other.begin() as c:
        n = versions.copy_tables(college, c, db.md.sorted_tables)
    assert n["teaching_load"] > 0
    for t in n:
        assert db.q(other, f"select count(*) n from {t}")[0]["n"] == n[t]


# ------------------------------------------------------------ bookings as the committee writes them
@pytest.mark.parametrize("text,day,kind,days", [
    ("Booked from 14 to 18 Dec for FDP ( 8 am to 6 pm )", "Thu", "dated", [17]),
    ("lab booked from 14-18 December, 9 am - 5 pm daily", "Tue", "dated", [15]),
    ("Booked full December for Prof X", "Mon", "dated", [7, 14, 21, 28]),
    ("Booked for Dr X from 4 pm to 6 pm for the entire semester", "Mon", "code", []),
    ("Booked for X on 7 Dec from 4 pm to 6 pm", "Mon", "dated", [7]),
    ("Booked for dept meeting", "Mon", "unresolved", []),
])
def test_spans_of_dates(text, day, kind, days):
    k, dates = importer.classify_cell(text, 2026, day)
    assert (k, [d.day for d in dates]) == (kind, days)


# ------------------------------------------------------------ the live link
def workbook(cells):
    """A classroom workbook in the college's layout. cells: {(day tab, room, hour): text}"""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    rooms = [f"E.CR.{i}" for i in range(101, 109)]
    for tab, day in list(importer.DAY_TABS.items())[:6]:
        ws = wb.create_sheet(tab)
        for r, label in enumerate(["", "Room No.", "Capacity", "Room type", "Floor"], 1):
            ws.cell(r, 1, label)
        for c, room in enumerate(rooms, 2):
            for r, v in enumerate(["B.Tech Comp", room, 65, "FLAT", 1], 1):
                ws.cell(r, c, v)
        for i, h in enumerate(range(8, 18)):
            ws.cell(6 + i, 1, f"{h if h < 13 else h - 12} :: {h + 1 if h < 12 else h - 11}")
            for c, room in enumerate(rooms, 2):
                ws.cell(6 + i, c, cells.get((day, room, h)))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.fixture
def drive(monkeypatch):
    """Stands in for Google Drive: drive['data'] is what the file holds now."""
    import hashlib
    box = {}

    def fetch(fid, known=None):
        if box.get("error"):
            raise livesheets.SheetError(box["error"])
        v = hashlib.md5(box["data"]).hexdigest()
        return dict(name="CR.xlsx", version=v, data=None if v == known else box["data"])
    monkeypatch.setattr(livesheets, "fetch", fetch)
    return box


FID = "https://docs.google.com/spreadsheets/d/" + "a" * 30 + "/edit#gid=1"
BASE = {(d, f"E.CR.{r}", h): "3B CS A" for d in ("Mon", "Tue", "Wed") for r in range(101, 105) for h in (9, 10, 11, 14)}


def soon(day):
    d = db.today() + timedelta(days=7)
    while DAYS[d.weekday()] != day:
        d += timedelta(days=1)
    return d


def test_only_changed_cells_are_handled(engine, drive):
    drive["data"] = workbook(BASE)
    kind, _ = livesheets.link(engine, FID, "me")
    assert kind == "cr" and db.q(engine, "select count(*) n from placements")[0]["n"] == len(BASE)
    assert livesheets.check(engine, "cr")["note"] == "No change."
    d = soon("Mon")
    drive["data"] = workbook({**BASE, ("Mon", "E.CR.105", 9): f"Booked on {d:%d.%m.%Y} for Guest talk",
                              ("Tue", "E.CR.101", 9): None})
    r = livesheets.check(engine, "cr")
    assert (r["applied"], r["rejected"]) == (2, 0)
    assert db.q(engine, "select purpose from bookings") == [{"purpose": "Guest talk"}]
    d2 = d + timedelta(days=7)                               # the booking is moved to another week
    drive["data"] = workbook({**BASE, ("Mon", "E.CR.105", 9): f"Booked on {d2:%d.%m.%Y} for Guest talk",
                              ("Tue", "E.CR.101", 9): None})
    livesheets.check(engine, "cr")
    assert [str(b["date"])[:10] for b in db.q(engine, "select date from bookings")] == [d2.isoformat()]


def test_an_accident_in_the_sheet_is_held_back(engine, drive):
    drive["data"] = workbook(BASE)
    livesheets.link(engine, FID, "me")
    drive["data"] = workbook({k: v for k, v in BASE.items() if k[0] == "Mon"})
    r = livesheets.check(engine, "cr")
    assert r["status"] == "review" and "Held back" in r["note"]
    assert db.q(engine, "select count(*) n from placements")[0]["n"] == len(BASE)
    assert livesheets.check(engine, "cr")["status"] == "review"
    assert livesheets.check(engine, "cr", accept=True)["status"] == "ok"
    assert db.q(engine, "select count(*) n from placements")[0]["n"] == len(BASE) / 3


def test_sheet_cannot_overwrite_the_published_timetable(engine, drive):
    drive["data"] = workbook(BASE)
    livesheets.link(engine, FID, "me")
    rid = db.room_ids(engine)["E.CR.106"]
    db.run(engine, "insert into placements (room_id, day, hour, label, source) values (:r,'Mon',9,'5B IT','generated')", r=rid)
    drive["data"] = workbook({**BASE, ("Mon", "E.CR.106", 9): "9M AI"})
    r = livesheets.check(engine, "cr")
    assert (r["applied"], r["rejected"]) == (0, 1)
    assert db.q(engine, "select label from placements where room_id=:r", r=rid) == [{"label": "5B IT"}]


def test_a_broken_link_is_reported_and_changes_nothing(engine, drive):
    drive["data"] = workbook(BASE)
    livesheets.link(engine, FID, "me")
    drive["error"] = "Google refused access to the file."
    assert livesheets.check(engine, "cr")["status"] == "error"
    assert db.q(engine, "select count(*) n from placements")[0]["n"] == len(BASE)
    drive.pop("error")
    assert livesheets.check(engine, "cr")["status"] == "ok"


def test_one_checker_at_a_time(engine, drive):
    drive["data"] = workbook(BASE)
    livesheets.link(engine, FID, "me")
    assert not livesheets.claim(engine, "cr", 10)            # just checked
    db.run(engine, "update sheet_links set checked_at=null")
    assert livesheets.claim(engine, "cr", 10) and not livesheets.claim(engine, "cr", 10)


def test_links():
    assert livesheets.file_id(FID) == "a" * 30
    assert livesheets.file_id("https://drive.google.com/open?id=" + "b" * 25) == "b" * 25
    for bad in ("", "https://example.com/x", "C:/x.xlsx"):
        with pytest.raises(livesheets.SheetError):
            livesheets.file_id(bad)


def test_download_paths(monkeypatch):
    """Not shared -> a clear message; an unchanged file is not downloaded again."""
    class R:
        def __init__(self, code=200, content=b"PK..", js=None):
            self.status_code, self.content, self._js, self.headers = code, content, js, {}

        def json(self):
            return self._js
    for k in ("GOOGLE_SERVICE_ACCOUNT_JSON", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    calls = []

    def get(url, **kw):
        calls.append(url)
        if "fields" in kw.get("params", {}):
            return R(js=dict(name="CR", mimeType=livesheets.XLSX, md5Checksum="v1"))
        return R()
    monkeypatch.setattr(livesheets.requests, "get", lambda url, **kw: R(content=b"<html>sign in"))
    with pytest.raises(livesheets.SheetError, match="not shared"):
        livesheets.fetch("x" * 25)
    monkeypatch.setattr(livesheets.requests, "get", lambda url, **kw: R(403))
    with pytest.raises(livesheets.SheetError, match="Anyone with the link"):
        livesheets.fetch("x" * 25)
    monkeypatch.setenv("GOOGLE_API_KEY", "k")
    monkeypatch.setattr(livesheets.requests, "get", get)
    assert livesheets.fetch("x" * 25)["data"] == b"PK.." and len(calls) == 2
    assert livesheets.fetch("x" * 25, "v1")["data"] is None and len(calls) == 3


# ------------------------------------------------------------ Excel mirror
def test_mirror_has_the_live_timetable_and_never_touches_the_master(engine, drive):
    drive["data"] = workbook(BASE)
    livesheets.link(engine, FID, "me")
    db.run(engine, "delete from placements where day='Mon'")
    data, n, missing = mirror.fill(engine, "cr", drive["data"])
    back = importer.parse_classrooms(io.BytesIO(data), 2026)
    assert n == len(back.weekly) == len(BASE) * 2 / 3 and not missing
    assert not any(w["day"] == "Mon" for w in back.weekly)
    with pytest.raises(livesheets.SheetError, match="never writes"):
        mirror.upload(engine, FID, data)


# ------------------------------------------------------------ assistant
def test_new_assistant_tools(college):
    p = solver.load_problem(college)
    rows = fullload.place(p, 4).rows
    assert versions.publish(college, rows, "me")[0]
    chat_tools.set_engine(college)
    s = chat_tools.timetable_status()
    assert s["hours_placed"] == s["hours_needed"] and s["problems"] == []
    x = next(r for r in rows if not p.teachers[r["teacher_id"]]["name"].startswith("TBA"))
    got = chat_tools.substitutes(p.teachers[x["teacher_id"]]["name"], x["day"], x["hour"])
    assert got["found"]
    for c in got["free_colleagues"]:
        t = next(t for t, v in p.teachers.items() if v["name"] == c["teacher"])
        assert not any(r["teacher_id"] == t and (r["day"], r["hour"]) == (x["day"], x["hour"]) for r in rows)
    assert chat_tools.sheet_changes()["edits"] == []
