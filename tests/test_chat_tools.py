from datetime import date

import db
import chat_tools
from sqlalchemy import insert


def add_row(engine, table, **values):
    with engine.begin() as connection:
        connection.execute(insert(table).values(**values))


def load_chat_fixture(engine):
    add_row(engine, db.departments, name="Computer")
    department_id = db.q(engine, "select id from departments where name='Computer'")[0]["id"]
    add_row(engine, db.rooms, name="CR-101", kind="classroom", capacity=60)
    add_row(engine, db.rooms, name="CR-102", kind="classroom", capacity=30)
    add_row(engine, db.rooms, name="Lab-1", kind="lab", capacity=25)
    room1 = db.q(engine, "select id from rooms where name='CR-101'")[0]["id"]
    room2 = db.q(engine, "select id from rooms where name='CR-102'")[0]["id"]
    add_row(engine, db.class_groups, code="3-CSE-A", department_id=department_id, size=60)
    add_row(engine, db.class_groups, code="3-CSE-B", department_id=department_id, size=30)
    group_id = db.q(engine, "select id from class_groups where code='3-CSE-A'")[0]["id"]
    add_row(engine, db.teachers, name="Dr Alice Smith", department_id=department_id)
    add_row(engine, db.teachers, name="Dr Alicia Jones", department_id=department_id)
    teacher_id = db.q(engine, "select id from teachers where name='Dr Alice Smith'")[0]["id"]
    add_row(engine, db.teacher_prefs, teacher_id=teacher_id,
             unavailable_days="Mon", unavailable_hours="Tue-9")
    add_row(engine, db.placements, room_id=room1, day="Tue", hour=10,
             group_id=group_id, teacher_id=teacher_id, subject="AI",
             kind="lecture", source="manual")
    add_row(engine, db.bookings, room_id=room2, date=date(2026, 12, 28),
             hour=10, purpose="Meeting", booked_by="admin@example.com")
    chat_tools.set_engine(engine)
    return {"room1": room1, "room2": room2, "teacher": teacher_id, "group": group_id}


def test_teacher_free_respects_loaded_data_preferences_and_placements(engine):
    chat_tools.set_engine(engine)
    assert chat_tools.is_teacher_free("Nobody", date(2026, 12, 28), 10)["reason"] == "Teacher data is not loaded."

    load_chat_fixture(engine)
    monday = chat_tools.is_teacher_free("Alice", date(2026, 12, 28), 10)
    assert monday["free"] is False
    assert "unavailable" in monday["reason"]

    tuesday = chat_tools.is_teacher_free("Alice", date(2026, 12, 29), 10)
    assert tuesday["free"] is False
    assert "placement" in tuesday["reason"]

    preference_hour = chat_tools.is_teacher_free("Alice", date(2026, 12, 29), 9)
    assert preference_hour["free"] is False
    assert "unavailable" in preference_hour["reason"]


def test_partial_teacher_name_is_ambiguous_and_partial_teacher_schedule_works(engine):
    load_chat_fixture(engine)
    ambiguous = chat_tools.is_teacher_free("Ali", date(2026, 12, 29), 11)
    assert ambiguous["found"] is False
    assert ambiguous["matches"] == ["Dr Alice Smith", "Dr Alicia Jones"]

    schedule = chat_tools.teacher_schedule("Alice", date(2026, 12, 29))
    assert schedule["ok"] is True
    assert schedule["weekday"] == "Tue"
    assert schedule["schedule"][0]["subject"] == "AI"


def test_free_teachers_room_search_and_dated_booking(engine):
    load_chat_fixture(engine)
    free = chat_tools.free_teachers(date(2026, 12, 29), 11, "Computer")
    assert free["ok"] is True
    assert free["free_teachers"] == ["Dr Alice Smith", "Dr Alicia Jones"]

    rooms = chat_tools.free_rooms(date(2026, 12, 28), 10, 1, "classroom", 20)
    names = [item["room"] for item in rooms["free_rooms"]]
    assert "CR-101" in names
    assert "CR-102" not in names


def test_room_and_class_schedules_use_names_and_views_grid(engine):
    fixture = load_chat_fixture(engine)
    room = chat_tools.room_schedule("CR-101", date(2026, 12, 29))
    assert room["ok"] is True
    assert room["schedule"][0]["subject"] == "AI"

    missing_room = chat_tools.room_schedule("Missing", date(2026, 12, 29))
    assert missing_room["found"] is False

    class_result = chat_tools.class_schedule("CSE-A", date(2026, 12, 29))
    assert class_result["ok"] is True
    assert class_result["weekday"] == "Tue"
    assert class_result["schedule"]
    assert "AI" in class_result["schedule"][0]["details"]
