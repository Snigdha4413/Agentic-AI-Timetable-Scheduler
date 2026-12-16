"""Rules added for the real MPSTME sheets: lunch only for junior years,
own rooms only (plus approved loans), open-elective hours kept free,
core faculty on weekdays and visiting faculty at the weekend."""
import db
import loans
import real_import as ri
import solver
import validate
from board import Board
from constants import DAYS, LUNCH_HOURS, TT_HOURS
from solver import Problem

WEEKEND_OFF = {(d, h) for d in ("Sat", "Sun") for h in TT_HOURS}
WEEKDAY_OFF = {(d, h) for d in ("Mon", "Tue", "Wed", "Thu", "Fri") for h in TT_HOURS}


def two_depts():
    """Dept 1 (DS) owns CR-A and lab L-A; dept 2 (IT) owns CR-B. Division 1 is year 1, division 2 year 3."""
    p = Problem()
    p.rooms = [dict(id=1, name="CR-A", kind="classroom", capacity=60, lab_type=None, floor=1),
               dict(id=2, name="CR-B", kind="classroom", capacity=60, lab_type=None, floor=1),
               dict(id=3, name="L-A", kind="lab", capacity=30, lab_type=None, floor=1),
               dict(id=4, name="L-B", kind="lab", capacity=30, lab_type=None, floor=1)]
    p.depts = {1: "Data Science", 2: "IT"}
    p.groups = {1: dict(code="2B DS", size=60, parent=None, dept=1, year=1, programme="B. Tech"),
                2: dict(code="6B IT", size=60, parent=None, dept=2, year=3, programme="B. Tech")}
    p.teachers = {1: dict(name="Core", dept=1), 2: dict(name="Visitor", dept=2), 3: dict(name="Core IT", dept=2)}
    p.tpref = {1: dict(off=set(WEEKEND_OFF)), 2: dict(off=set(WEEKDAY_OFF)), 3: dict(off=set(WEEKEND_OFF))}
    p.dept_rooms = {1: {1, 3}, 2: {2, 4}}
    p.allowed = {1: {1}, 2: {2}}
    p.room_rule, p.lunch_years = "own", 2
    p.gpref = {1: dict(days=list(DAYS)), 2: dict(days=list(DAYS))}   # as the importer sets them
    return p


def add(p, load, group, teacher, n, kind="lecture"):
    for _ in range(n):
        sid = len(p.sessions) + 1
        p.sessions.append(dict(id=sid, key=f"L{load}.{sid}", load=load, group=group, teacher=teacher,
                               subject=f"S{load}", kind=kind, dur=2 if kind == "lab" else 1,
                               size=p.groups[group]["size"], lab_type=None))


def test_only_own_rooms_and_service_labs():
    p = two_depts()
    add(p, 1, 1, 1, 1)
    add(p, 2, 1, 1, 1, "lab")
    s_lec, s_lab = p.sessions
    s_lab["size"] = 30                       # one lab batch
    assert [r["name"] for r in p.rooms_for(s_lec)] == ["CR-A"]
    assert [r["name"] for r in p.rooms_for(s_lab)] == ["L-A"]
    s_lab["service"] = 2                     # a course taught by IT may also use IT's labs
    assert {r["name"] for r in p.rooms_for(s_lab)} == {"L-A", "L-B"}


def test_approved_loan_is_used_only_when_own_room_is_full():
    p = two_depts()
    add(p, 1, 1, 1, 1)
    s = p.sessions[0]
    p.loans = {1: {2}}
    assert {r["name"] for r in p.rooms_for(s)} == {"CR-A", "CR-B"}
    b = Board(p)
    assert b.best_room(s, "Mon", 9) == 1                     # own room first
    b.r_busy[1, "Mon", 9] = 99
    assert b.best_room(s, "Mon", 9) == 2                     # borrowed only when own is taken


def test_audit_flags_a_room_that_is_not_allocated():
    p = two_depts()
    add(p, 1, 1, 1, 1)
    rows = [dict(room_id=2, day="Mon", hour=9, group_id=1, teacher_id=1, subject="S1", kind="lecture",
                 label="x", session_key=p.sessions[0]["key"], block=None)]
    assert any("neither allocated" in e for e in validate.audit(p, rows))


def test_lunch_only_for_junior_years():
    p = two_depts()
    assert p.needs_lunch(1) and not p.needs_lunch(2)
    for load in (3, 4, 5):                   # senior class: all three lunch hours may be taught
        add(p, load, 2, 3, 1)
    p.tpref[3]["off"] = set(WEEKEND_OFF)
    b = Board(p)
    b.lunch_ok = lambda s, d, h, strict=False: Board.lunch_ok(b, s, d, h, strict) or s["teacher"] == 3
    for s, h in zip(p.sessions, LUNCH_HOURS):
        assert b.try_place(s["id"], "Mon", h, 2)
    rows = solver.board_rows(p, b)
    assert not any("6B IT has no free lunch" in e for e in validate.audit(p, rows))


def test_junior_class_keeps_a_lunch_hour():
    p = two_depts()
    for load, teacher in ((1, 1), (2, 1), (3, 3)):
        add(p, load, 1, teacher, 1)
    b = Board(p)
    placed = [b.try_place(s["id"], "Mon", h, 1) for s, h in zip(p.sessions, LUNCH_HOURS)]
    assert placed.count(True) == 2           # the third would take the last lunch hour


def test_visiting_teacher_only_at_the_weekend_and_core_only_on_weekdays():
    p = two_depts()
    add(p, 4, 2, 2, 1)
    add(p, 5, 2, 3, 1)
    v, c = p.sessions
    assert {d for d in DAYS if any(p.hard_ok(v, d, h) for h in TT_HOURS)} == {"Sat", "Sun"}
    assert {d for d in DAYS if any(p.hard_ok(c, d, h) for h in TT_HOURS)} == {"Mon", "Tue", "Wed", "Thu", "Fri"}


def test_sunday_only_when_saturday_is_full():
    p = two_depts()
    p.sunday_cost = 4
    add(p, 4, 2, 2, 1)
    b = solver.construct(p)
    assert b.time[p.sessions[0]["id"]][0] == "Sat"


def test_open_elective_hours_are_kept_free():
    p = two_depts()
    p.group_off = {2: {("Mon", 16), ("Mon", 17)}}
    add(p, 5, 2, 3, 1)
    s = p.sessions[0]
    assert not p.hard_ok(s, "Mon", 16) and not p.hard_ok(s, "Mon", 17) and p.hard_ok(s, "Mon", 15)


def test_seat_tolerance():
    p = two_depts()
    p.groups[2]["size"] = 65
    add(p, 5, 2, 3, 1)
    s = p.sessions[0]
    assert p.rooms_for(s) == []
    p.seat_slack = 0.10
    assert [r["name"] for r in p.rooms_for(s)] == ["CR-B"]


def test_elective_options_may_use_any_room_of_the_department():
    p = two_depts()
    p.groups[3] = dict(code="4B IT", size=60, parent=None, dept=2, year=2, programme="B. Tech")
    p.rooms.append(dict(id=5, name="CR-C", kind="classroom", capacity=60, lab_type=None, floor=1))
    p.allowed[3] = {5}
    p.dept_classrooms = {2: {2, 5}}
    add(p, 6, 2, 3, 1)
    s = p.sessions[0]
    assert {r["name"] for r in p.rooms_for(s)} == {"CR-B"}
    s["block"], s["size"] = "6B IT DE", 20
    assert {r["name"] for r in p.rooms_for(s)} == {"CR-B", "CR-C"}


# ------------------------------------------------------------------ reading the sheets
def test_room_labels():
    c = ri.room_clauses("MCA , MBA Tech 2nd year &3rd year CE Sem-4,6, Div-E")
    assert c[0]["progs"] == {"MCA"}
    assert c[1]["progs"] == {"M"} and c[1]["specs"] == {"CS"} and c[1]["years"] == {2, 3} and c[1]["divs"] == {"E"}
    assert ri.room_clauses("BTech FY")[0]["years"] == {1}
    assert ri.room_clauses("Btech &BTI DS")[0]["progs"] == {"B", "BTI"}
    assert ri.room_clauses("MBA Tech 4th Year")[0] == dict(progs={"M"}, specs=None, years={4}, divs=None)


def test_classes_match_their_rooms():
    rooms = {"FY": ri.room_clauses("BTech FY"), "CSBS": ri.room_clauses("B.Tech CSBS"),
             "CB": ri.room_clauses("B.Tech Comp Sem-4,6 Div-B"), "CC": ri.room_clauses("B.Tech Comp , Sem-4,6,Div-C"),
             "M4": ri.room_clauses("MBA Tech 4th Year"), "MDS": ri.room_clauses("MBA Tech DS 2nd/3rd year")}
    fy = dict(prog="B", spec="CSBS", year=1, div="Q")
    assert ri.match_rooms(fy, rooms) == ({"FY"}, set())          # first years sit in the FY rooms
    comp = dict(prog="B", spec="CS", year=2, div="B")
    assert ri.match_rooms(comp, rooms) == ({"CB", "CC"}, {"CB"})  # division B's own room is its home
    assert ri.match_rooms(dict(prog="M", spec="DS", year=4, div=""), rooms)[0] == {"M4"}
    assert ri.match_rooms(dict(prog="M", spec="DS", year=3, div=""), rooms)[0] == {"MDS"}


def test_faculty_titles_and_hours():
    assert ri.faculty_name("MST (Dr. Manish Tiwari)") == "Manish Tiwari"
    assert ri.faculty_name("MSA: MANOJ SANKHE") == "Manoj Sankhe"
    assert ri.faculty_name("KDU- Dr. Ketakee Durve    :  any day to be kept free other than Friday") == "Ketakee Durve"
    assert ri.faculty_name("UCH  Dr. Udayan Chakraborty") == "Udayan Chakraborty"
    w = ri._parse_window("Prof. SWAPNA GABBUR (SGA) 8 am to 3 pm (9 am to 4 pm)")
    assert w["Mon"] == set(range(8, 15))
    w = ri._parse_window("VF GAURAV MITTAL (VGM) Thursday 2-6pm, Saturday 12-5 pm")
    assert w == {"Thu": set(range(14, 18)), "Sat": set(range(12, 17))}
    w = ri._parse_window("UAH-Ushma Ahuja (09:00 - 11:00 AND 01: - 05:00)")
    assert w["Tue"] == {9, 10, 13, 14, 15, 16}


def test_faculty_matching_spellings():
    fac = [dict(name=n, title=n, dept="X", window=None) for n in
           ("Manish Tiwari", "Manisha Tiwari", "Snigdha Subrasmita", "Diksha", "Poorva Agarwal", "Ishani Saha")]
    m = lambda raw: (ri.match_faculty(raw, fac, {}) or {}).get("name")
    assert m("Dr. Manish Tiwari") == "Manish Tiwari"
    assert m("Prof. Manisha Tiwari") == "Manisha Tiwari"
    assert m("Dr Snigdha Subhrasmita") == "Snigdha Subrasmita"
    assert m("Dr. Diksha Dani") == "Diksha"
    assert m("Dr.Poorva Agrawal") == "Poorva Agarwal"
    assert m("Prof. Ashok Kumar") is None


def test_loan_suggestions_name_the_owner(engine):
    """End to end through the database: a class too big for its own room is
    offered another department's room, and placed once that is approved."""
    from sqlalchemy import insert
    with engine.begin() as c:
        c.execute(insert(db.departments), [dict(id=1, name="Data Science"), dict(id=2, name="IT")])
        c.execute(insert(db.rooms), [dict(id=1, name="CR-A", kind="classroom", capacity=40),
                                     dict(id=2, name="CR-B", kind="classroom", capacity=70)])
        c.execute(insert(db.department_rooms), [dict(department_id=1, room_id=1), dict(department_id=2, room_id=2)])
        c.execute(insert(db.class_groups), [dict(id=1, code="4B DS", department_id=1, year=2, size=60)])
        c.execute(insert(db.group_rooms), [dict(group_id=1, room_id=1, level="home")])
        c.execute(insert(db.teachers), [dict(id=1, name="Core", department_id=1)])
        c.execute(insert(db.teacher_prefs), [dict(teacher_id=1, unavailable_days="Sat,Sun", kind="core")])
        c.execute(insert(db.teaching_load), [dict(group_id=1, subject="DBMS", teacher_id=1, hours=3, kind="lecture")])
    db.set_setting(engine, "room_rule", "own")
    db.set_setting(engine, "lunch_years", 2)
    p = solver.load_problem(engine)
    rows = solver.board_rows(p, solver.construct(p))
    assert rows == []                                         # 60 students never fit the 40-seat room
    sug, stuck = loans.suggest(engine, p, rows)
    assert sug[0]["room"] == "CR-B" and sug[0]["owner"].startswith("IT") and sug[0]["count"] == 3 and not stuck
    loans.approve(engine, [(sug[0]["dept_id"], sug[0]["room_id"])], "admin")
    p = solver.load_problem(engine)
    rows = loans.place_leftovers(p, rows)
    assert len(rows) == 3 and {r["room_id"] for r in rows} == {2}
    assert validate.audit(p, rows) == []


def test_visiting_list_by_initials_and_by_class(engine):
    from sqlalchemy import insert
    with engine.begin() as c:
        c.execute(insert(db.departments), [dict(id=1, name="Data Science")])
        c.execute(insert(db.class_groups), [dict(id=1, code="10BTI DS", department_id=1, year=5, size=40),
                                            dict(id=2, code="6B DS", department_id=1, year=3, size=40)])
        c.execute(insert(db.teachers), [dict(id=1, name="TBA · a", department_id=1),
                                        dict(id=2, name="TBA · b", department_id=1),
                                        dict(id=3, name="Siba Panda", department_id=1)])
        c.execute(insert(db.teacher_prefs), [dict(teacher_id=i, kind="tba") for i in (1, 2)] +
                  [dict(teacher_id=3, kind="core", unavailable_days="Sat,Sun")])
        c.execute(insert(db.teaching_load), [
            dict(id=1, group_id=1, subject="Applied Time Series Analysis", teacher_id=1, hours=2, kind="lecture"),
            dict(id=2, group_id=2, subject="Applied Time Series Analysis", teacher_id=3, hours=2, kind="lecture")])
    rep = ri.save_visiting(engine, [dict(teacher="Prof. Saurabh Pandit", course="ATSA", classes="")])
    owner = {r["id"]: r["name"] for r in db.q(engine, "select l.id, t.name from teaching_load l "
                                                      "join teachers t on t.id = l.teacher_id")}
    assert owner == {1: "Saurabh Pandit", 2: "Siba Panda"}       # a named teacher is not replaced...
    assert "Left with the teacher already named for 6B DS" in rep[0]
    ri.save_visiting(engine, [dict(teacher="Prof. Saurabh Pandit", course="ATSA", classes="6B DS, 10BTI DS")])
    owner = {r["id"]: r["name"] for r in db.q(engine, "select l.id, t.name from teaching_load l "
                                                      "join teachers t on t.id = l.teacher_id")}
    assert owner == {1: "Saurabh Pandit", 2: "Saurabh Pandit"}   # ...unless the list names the class
    kind = db.q(engine, "select p.kind, p.unavailable_days from teacher_prefs p join teachers t "
                        "on t.id = p.teacher_id where t.name = 'Saurabh Pandit'")[0]
    assert kind["kind"] == "visiting" and kind["unavailable_days"].startswith("Mon")
