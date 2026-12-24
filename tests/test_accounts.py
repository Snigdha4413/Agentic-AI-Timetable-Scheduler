"""Signing up, approval, temporary passwords and My account, through the real pages."""
import os

import pytest
from streamlit.testing.v1 import AppTest

import auth
import db

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'a.db'}")
    import streamlit as st
    st.cache_resource.clear()
    e = db.get_engine()
    db.init_db(e)
    auth.create_user(e, "boss@x.edu", "bosspassword", "admin")
    yield e
    st.cache_resource.clear()


def btn(at, label):
    return next(b for b in at.button if b.label == label)


def field(at, label):
    return next(t for t in at.text_input if t.label == label)


def sign_in(email, pw):
    at = AppTest.from_file(APP, default_timeout=60).run()
    field(at, "Email").set_value(email)
    field(at, "Password").set_value(pw)
    btn(at, "Sign in").click().run()
    assert not at.exception
    return at


def pages(at):
    return at.sidebar.radio[0].options if at.sidebar.radio else []


def test_sign_up_and_in_at_once_view_only(site):
    def fill(email):
        at = AppTest.from_file(APP, default_timeout=60).run()
        field(at, "Your college email").set_value(email)
        field(at, "Choose a password (8 or more characters)").set_value("mypassword1")
        field(at, "Type it again").set_value("mypassword1")
        btn(at, "Create account").click().run()
        assert not at.exception
        return at
    at = fill("New@x.edu")
    assert "Timetables" in pages(at) and "Users" not in pages(at) and "Generate timetable" not in pages(at)
    assert auth.check_login(site, "new@x.edu", "mypassword1")["role"] == "viewer"
    at = fill("boss@x.edu")                              # signing up again is no way into an account
    assert not pages(at) and "already has an account" in at.error[0].value
    assert auth.check_login(site, "boss@x.edu", "bosspassword")["role"] == "admin"


def test_sign_up_needs_approval(site):
    db.set_setting(site, "sign_up", "approval")
    at = AppTest.from_file(APP, default_timeout=60).run()
    field(at, "Your college email").set_value("New@x.edu")
    field(at, "Choose a password (8 or more characters)").set_value("mypassword1")
    field(at, "Type it again").set_value("mypassword1")
    btn(at, "Ask for an account").click().run()
    assert "Request sent" in at.success[0].value
    at = sign_in("new@x.edu", "mypassword1")
    assert not pages(at) and "waiting for approval" in at.warning[0].value

    boss = sign_in("boss@x.edu", "bosspassword")
    boss.sidebar.radio[0].set_value("Users").run()
    btn(boss, "Approve").click().run()
    assert not boss.exception
    at = sign_in("new@x.edu", "mypassword1")
    assert "Find a room" in pages(at) and "My account" in pages(at)
    assert "Users" not in pages(at) and "Generate timetable" not in pages(at)


def test_signing_up_cannot_change_or_reveal_an_existing_account(site):
    a = auth.request_account(site, "boss@x.edu", "attackerpass")
    b = auth.request_account(site, "nobody@x.edu", "attackerpass")
    assert a == b
    assert auth.check_login(site, "boss@x.edu", "attackerpass") is None
    assert auth.check_login(site, "boss@x.edu", "bosspassword")["role"] == "admin"


def test_temporary_password_must_be_replaced(site):
    auth.create_user(site, "co@x.edu", "temporary1", "coordinator", temporary=True)
    at = sign_in("co@x.edu", "temporary1")
    assert pages(at) == ["My account"]
    for label, v in (("Current password", "wrong-one"), ("New password (8 or more characters)", "myownpass1"),
                     ("New password again", "myownpass1")):
        field(at, label).set_value(v)
    btn(at, "Change password").click().run()
    assert "not correct" in at.error[0].value
    for label, v in (("Current password", "temporary1"), ("New password (8 or more characters)", "myownpass1"),
                     ("New password again", "myownpass1")):
        field(at, label).set_value(v)
    btn(at, "Change password").click().run()
    assert not at.exception and "Find a room" in pages(at)
    assert auth.check_login(site, "co@x.edu", "temporary1") is None


def test_sign_up_can_be_switched_off_and_last_admin_stays(site):
    db.set_setting(site, "sign_up", "off")
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert "Ask for an account" not in [b.label for b in at.button]
    assert not auth.set_role(site, "boss@x.edu", "viewer")[0]
