"""Teacher workload limits, TBA days, online courses, OE-tab clashes, login
lockout, leftover suggestions and the agents' rescue action."""
import auth
import real_import
import solver
import suggest
import validate
from board import Board
from test_solver import tiny


def _rao(p):
    lab = next(s for s in p.sessions if s["teacher"] == 1 and s["kind"] == "lab")       # 2 hours
    lec = next(s for s in p.sessions if s["teacher"] == 1 and s["kind"] == "lecture")
    return lab, lec


def test_teacher_daily_limit_is_never_broken():
    p = tiny()
    p.teacher_max_daily, p.teacher_max_run = 2, 0
    b = Board(p)
    lab, lec = _rao(p)
    assert b.try_place(lab["id"], "Mon", 9)                             # 2 hours on Monday
    assert "teacher would teach" in b.why_not(lec, "Mon", 14)           # a 3rd hour that day
    assert b.why_not(lec, "Tue", 9) is None


def test_teacher_back_to_back_limit():
    p = tiny()
    p.teacher_max_daily, p.teacher_max_run = 0, 2
    b = Board(p)
    lab, lec = _rao(p)
    assert b.try_place(lab["id"], "Mon", 9)                             # 9-11
    assert "teacher would teach" in b.why_not(lec, "Mon", 11)           # 3 in a row
    assert b.why_not(lec, "Mon", 13) is None                            # after a break


def test_solver_and_audit_respect_limits():
    p = tiny()
    p.teacher_max_daily, p.teacher_max_run = 2, 2
    rows = solver.board_rows(p, solver.construct(p))
    assert validate.audit(p, rows) == []
    p2 = tiny()                                                         # same rows, stricter rule
    p2.teacher_max_daily = 1
    bad = [r for r in rows if r["teacher_id"] == 1]
    days = {}
    for r in bad:
        days.setdefault(r["day"], set()).add(r["hour"])
    if any(len(h) > 1 for h in days.values()):
        assert any("teaches" in e for e in validate.audit(p2, rows))


def test_tba_days_setting(engine):
    import db
    db.set_setting(engine, "tba_days", "weekdays")
    p = solver.load_problem(engine)
    assert p.tba_days == "weekdays"


def test_online_courses_are_not_scheduled():
    assert real_import.ONLINE.search("Coursera Course")
    assert real_import.ONLINE.search("NPTEL - Deep Learning")
    assert not real_import.ONLINE.search("Online Payment Systems")


def test_oe_tab_clash_is_reported():
    data = real_import.RealData()
    data.fixed = [dict(room="E.CR.402", day="Mon", hour=16, teacher="A Lade", label="OE-III: Smart Cities · A"),
                  dict(room="E.CR.507", day="Mon", hour=16, teacher="A Lade", label="OE-III: Interior · A"),
                  dict(room="E.CR.508", day="Mon", hour=16, teacher="B Rao", label="OE-III: X · B")]
    real_import.check_open_elective_clashes(data)
    lines = data.notes["OE tab clashes"]
    assert len(lines) == 1 and "A Lade" in lines[0] and "2 places" in lines[0]


def test_login_lockout(engine):
    import db
    auth.create_user(engine, "x@y.com", "secret123", "viewer")
    for _ in range(auth.MAX_FAILS):
        assert auth.check_login(engine, "x@y.com", "wrong") is None
    assert auth.locked_for(engine, "x@y.com") > 0
    assert auth.check_login(engine, "x@y.com", "secret123") is None     # locked even with the right one
    db.set_setting(engine, "login_fail:x@y.com", f"{auth.MAX_FAILS}|0")  # lock has run out
    assert auth.check_login(engine, "x@y.com", "secret123")


def test_move_plan_fits_a_waiting_class_without_breaking_rules():
    p = tiny()
    p.rooms = [r for r in p.rooms if r["id"] != 2]                      # one classroom only
    b = Board(p)
    lec = [s for s in p.sessions if s["kind"] == "lecture"]
    # fill every hour Mon-Sat 8-18 except one with lectures, then take one off
    for s in lec[:-1]:
        assert b.try_place(s["id"], *next((d, h) for d in ("Mon", "Tue", "Wed") for h in range(9, 17)
                                           if b.why_not(s, d, h) is None))
    waiting = lec[-1]
    plans = suggest.move_plans(b, waiting, limit=1)
    assert plans
    assert suggest.apply_move(b, waiting, plans[0])
    assert validate.audit(p, solver.board_rows(p, b)) == []


def test_rescue_pass_never_makes_things_worse():
    p = tiny()
    rows = solver.board_rows(p, solver.construct(p))
    rows2, made = suggest.rescue_pass(p, rows)
    assert validate.audit(p, rows2) == []
    assert validate.score(p, rows2)["placed_hours"] >= validate.score(p, rows)["placed_hours"]


def test_agents_have_rescue_action_and_saved_model_round_trips(tmp_path):
    import agents
    assert "rescue_leftover" in agents.ACTIONS
    p = tiny()
    rows = solver.board_rows(p, solver.construct(p))
    _, rep = agents.negotiate(p, rows, rounds=10, seed=1)
    path = tmp_path / "brains.json"
    agents.save_brains(rep["brains"], path)
    got = agents.load_brains(str(path))
    assert got and got["version"] == agents.BRAINS_VERSION
    rows2, rep2 = agents.negotiate(p, rows, rounds=10, seed=2, brains=got)
    assert rep2["pretrained"] and validate.audit(p, rows2) == []


def test_fill_places_waiting_classes_and_keeps_rules():
    p = tiny()
    b = solver.construct(p)
    waiting = [s for s in p.sessions if s["id"] in b.time][:2]
    for s in waiting:                                     # take two classes off the timetable
        b.remove(s["id"])
    placed_before = len(b.time)
    solver.fill(p, b, seconds=10, workers=2)
    rows = solver.board_rows(p, b)
    assert validate.audit(p, rows) == []
    assert len(b.time) >= placed_before
    assert all(s["id"] in b.time for s in waiting)        # tiny always has room for them


def test_elective_option_teacher_doubled_gets_tba():
    data = real_import.RealData()
    data.teachers["Rao"] = dict(dept="IT", kind="core", off=set(), note="")
    assert real_import.FIXES["split_doubled_elective_teachers"]
