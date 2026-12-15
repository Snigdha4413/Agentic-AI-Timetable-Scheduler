"""The committee's four real workbooks, end to end. Copy them into
tests/data/ as real_load.xlsx, real_faculty.xlsx, real_cr.xlsx and
real_labs.xlsx (git ignores them: they list staff names and phone numbers)."""
from pathlib import Path

import pytest

import loans
import real_import as ri
import solver
import validate

DATA = Path(__file__).parent / "data"
FILES = [DATA / f"real_{n}.xlsx" for n in ("load", "faculty", "cr", "labs")]
pytestmark = pytest.mark.skipif(not all(f.exists() for f in FILES),
                                reason="copy the four real workbooks into tests/data/ (see the docstring)")


@pytest.fixture(scope="module")
def real():
    return ri.read_all(*FILES)


def test_reads_every_department(real):
    depts = {g["dept"] for g in real.groups}
    assert {"First Year", "Data Science", "AI", "Computer", "IT", "EXTC", "Mechanical", "Mechatronics",
            "Civil", "CSBS", "CSCS", "CSDS", "MCA", "Diploma"} <= depts
    assert sum(1 for g in real.groups if not g["parent"]) >= 70
    codes = {g["code"] for g in real.groups}
    assert {"4B DS", "8BTI DS", "2B DS-M", "2B DS-N", "4B CS-B", "2MCA"} <= codes


def test_special_labs_are_data_science_only(real):
    assert real.room_depts["BD Lab"] == {"Data Science"} and real.room_depts["AI Lab (DS)"] == {"Data Science"}


def test_first_years_use_the_fy_rooms(real):
    rooms = {r for c, r, _ in real.group_rooms if c == "2B DS-M"}
    assert rooms and all(r.startswith("E.CR.10") for r in rooms)


def test_everyone_named_in_the_sheets_is_full_time(real):
    assert real.teachers["Manish Tiwari"]["kind"] == "core"
    assert ("Sat", 10) in real.teachers["Manish Tiwari"]["off"]
    assert real.teachers["Deepa Krishnan"]["kind"] == "core"       # in the load sheet, no faculty grid
    assert not [t for t in real.teachers.values() if t["kind"] == "visiting"]


def test_visiting_list_takes_unnamed_courses(real, engine):
    ri.save(engine, real)
    # a course with no faculty named (online courses such as Coursera are no longer timetabled)
    subject = solver.db.q(engine, """select l.subject from teaching_load l join teachers t on t.id = l.teacher_id
            where t.name like 'TBA%' and l.block is null order by l.id limit 1""")[0]["subject"]
    report = ri.save_visiting(engine, [dict(teacher="Prof. Rushabh Shah", course=subject, classes="")])
    assert "teaches it for" in report[0]
    left = solver.db.q(engine, """select count(*) n from teaching_load l join teachers t on t.id = l.teacher_id
            where l.subject = :s and t.name like 'TBA%' and l.block is null""", s=subject)[0]["n"]
    assert left == 0
    p = solver.load_problem(engine)
    rs = next(t for t, v in p.teachers.items() if v["name"] == "Rushabh Shah")
    assert ("Mon", 10) in p.tpref[rs]["off"] and ("Sat", 10) not in p.tpref[rs]["off"]


def test_open_electives_keep_classes_free(real):
    oe = {(r["day"], r["hour"]) for r in real.reserved if r["group"] == "6B CS-1"}
    assert ("Mon", 16) in oe and ("Thu", 17) in oe


def test_generate_is_clean(real, engine):
    ri.save(engine, real)
    p = solver.load_problem(engine)
    assert p.lunch_years == 2 and p.room_rule == "own"
    rows = solver.board_rows(p, solver.construct(p))
    assert validate.audit(p, rows) == []
    sug, _ = loans.suggest(engine, p, rows)
    assert sug and all(s["owner"] for s in sug)
    # the app's full chain: approve the suggested rooms, fit the leftovers, apply the safe moves
    # (with teacher workload limits on, the first pass alone places less than this)
    loans.approve(engine, [(s["dept_id"], s["room_id"]) for s in sug], "test")
    p = solver.load_problem(engine)
    rows = loans.place_leftovers(p, rows)
    import suggest
    rows, _ = suggest.rescue_pass(p, rows)
    assert validate.audit(p, rows) == []
    placed = len({r["session_key"] for r in rows})
    assert placed >= 0.9 * len(p.sessions)
