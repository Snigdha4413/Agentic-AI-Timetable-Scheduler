"""MPSTME timetable and room booking: the Streamlit app.

Run:  streamlit run app.py     (from inside the college-timetable folder)
"""
import json
import os
import time
from collections import defaultdict
from datetime import date, timedelta

import pandas as pd
import streamlit as st

st.set_page_config(page_title="MPSTME Timetable", page_icon="🗓️", layout="wide")

try:                                                      # hosted: secrets -> environment
    for _k in ("DATABASE_URL", "ADMIN_EMAIL", "ADMIN_PASSWORD", "GEMINI_API_KEY", "GEMINI_MODEL",
               "GOOGLE_API_KEY", "GOOGLE_SERVICE_ACCOUNT_JSON"):
        if _k in st.secrets and not os.environ.get(_k):
            _v = st.secrets[_k]                           # the JSON key may be pasted as text or as a TOML table
            os.environ[_k] = _v if isinstance(_v, str) else json.dumps(dict(_v))
except Exception:
    pass

import agents
import auth
import chatbot
import report
import suggest
import db
import editor
import finder
import fullload
import importer
import livesheets
import loans
import mirror
import pdfs
import real_import
import sample_data
import semester
import solver
import sync
import templates
import validate
import versions
import views
from constants import BOOK_HOURS, DAYS, ROLES, hour_label
from theme import grid_html, header, inject_theme

inject_theme()


@st.cache_resource
def get_engine(schema):
    """Cached per schema version: after an update that adds tables or columns,
    the database is upgraded without restarting the app."""
    e = db.get_engine()
    db.init_db(e)
    return e


engine = get_engine(db.schema_version())
S = st.session_state
HOSTED = bool(os.environ.get("DATABASE_URL"))


def flash(msg, kind="success"):
    S["_flash"] = (kind, msg)
    st.rerun()


if "_flash" in S:
    _kind, _msg = S.pop("_flash")
    getattr(st, _kind)(_msg)


# ------------------------------------------------------------------ sign in
def sign_in_page():
    header("MPSTME Timetable and Room Booking",
           "Mukesh Patel School of Technology Management and Engineering")
    note = auth.ensure_admin(engine)
    no_users = not db.q(engine, "select 1 from users limit 1")
    left, _ = st.columns([1, 1])
    with left:
        if no_users and not HOSTED:
            st.info("First run on this computer: create the admin account.")
            with st.form("first_admin"):
                email = st.text_input("Admin email")
                pw = st.text_input("Password (8 or more characters)", type="password")
                if st.form_submit_button("Create admin account", type="primary"):
                    ok, msg = auth.create_user(engine, email, pw, "admin")
                    if ok:
                        flash(msg + " Now sign in.")
                    st.error(msg)
            return
        if note and no_users:
            st.error(note)
            return
        with st.form("login"):
            st.subheader("Sign in")
            email = st.text_input("Email")
            pw = st.text_input("Password", type="password")
            if st.form_submit_button("Sign in", type="primary"):
                user = auth.check_login(engine, email, pw)
                if user and user["role"] == auth.PENDING:
                    st.warning("Your account is waiting for approval by the timetable committee.")
                    return
                if user:
                    S.user = user
                    db.log(engine, user["email"], "login")
                    st.rerun()
                mins = auth.locked_for(engine, email)
                if mins:
                    st.error(f"Too many wrong passwords. This account is locked for {mins} more minute(s).")
                else:
                    st.error("Email or password is not correct.")
        mode = auth.sign_up_mode(engine)
        if mode != "off":
            label = "Create account" if mode == "open" else "Ask for an account"
            with st.expander(f"New here? {label}"):
                with st.form("sign_up"):
                    new = st.text_input("Your college email")
                    p1 = st.text_input("Choose a password (8 or more characters)", type="password")
                    p2 = st.text_input("Type it again", type="password")
                    names = [d["name"] for d in db.q(engine, "select name from departments order by name")]
                    dp = st.selectbox("Department", ["(none)"] + names)
                    if st.form_submit_button(label):
                        dp = None if dp == "(none)" else dp
                        if p1 != p2:
                            st.error("The two passwords are not the same.")
                        elif mode == "open":              # account and sign-in in one step, view only
                            ok, msg = auth.create_user(engine, new, p1, "viewer", dp)
                            if ok:
                                S.user = auth.check_login(engine, new, p1)
                                db.log(engine, S.user["email"], "sign up")
                                flash("Welcome! Your account is ready.")
                            st.error(msg)
                        else:
                            ok, msg = auth.request_account(engine, new, p1, dp)
                            (st.success if ok else st.error)(msg)
        else:
            st.caption("Accounts are created by the timetable committee.")


if "user" not in S:
    sign_in_page()
    st.stop()

_now = db.q(engine, "select email, role, department, must_change from users where email=:e", e=S.user["email"])
if not _now or _now[0]["role"] == auth.PENDING:                                              # removed while signed in
    del S["user"]
    st.rerun()
user = S.user = {**S.user, **_now[0]}                     # a changed role counts at once
role = user["role"]
if not S.get("sheets_checked"):
    S.sheets_checked = True
    livesheets.check_in_background(engine)
inbox = sync.process_inbox(engine)                        # apply any waiting sheet edits

PAGES = ["Find a room", "Timetables", "Bookings", "My account"]
if auth.can(role, "import"):
    PAGES += ["Assistant", "Live sheets", "Data", "Generate timetable", "Edit timetable", "Report", "Versions",
              "Users", "System check"]
if user.get("must_change"):                               # signed in with a temporary password
    PAGES = ["My account"]
with st.sidebar:
    st.markdown("### MPSTME Timetable")
    st.caption(semester.label(semester.get(engine)))
    page = st.radio("Go to", PAGES, label_visibility="collapsed")
    st.divider()
    st.caption(f"Signed in as\n\n**{user['email']}**\n\n{role.title()}"
               + (f" · {user['department']}" if user.get("department") else ""))
    if st.button("Sign out"):
        del S["user"]
        st.rerun()

dept_names = [d["name"] for d in db.q(engine, "select name from departments order by name")]
n_rooms = db.q(engine, "select count(*) n from rooms")[0]["n"]


def need_rooms():
    if n_rooms == 0:
        st.info("No rooms are loaded yet. An admin needs to import the classroom and lab "
                "workbooks on the Data page.")
        return True
    return False


# ------------------------------------------------------------------ find a room
def page_find():
    header("Find a room", "Enter what you need. The best free room comes first, with alternatives.")
    if need_rooms():
        return
    lab_types = sorted({r["lab_type"] for r in db.q(engine, "select distinct lab_type from rooms where kind='lab'")
                        if r["lab_type"]})
    c1, c2, c3, c4 = st.columns(4)
    on = c1.date_input("Date", value=S.get("f_date", db.today()), min_value=db.today() - timedelta(days=1))
    start = c2.selectbox("Start time", BOOK_HOURS, index=2, format_func=lambda h: hour_label(h).split("-")[0]
                         + (" AM" if h < 12 else " PM"))
    duration = c3.number_input("Hours", min_value=1, max_value=6, value=1)
    seats = c4.number_input("Seats needed", min_value=1, max_value=500, value=40)
    c5, c6, c7 = st.columns(3)
    kind = c5.radio("Room", ["Classroom", "Lab"], horizontal=True)
    if kind == "Classroom":
        rt = c6.selectbox("Classroom type", ["Any", "STEP", "FLAT"])
        need = dict(kind="classroom", room_type=None if rt == "Any" else rt)
    else:
        lt = c6.selectbox("Lab type", ["Any"] + lab_types)
        need = dict(kind="lab", lab_type=None if lt == "Any" else lt)
    opts = ["(none)"] + dept_names
    default = opts.index(user["department"]) if user.get("department") in opts else 0
    dept = c7.selectbox("Your department", opts, index=default,
                        help="Rooms assigned to your department are offered first.")
    dept = None if dept == "(none)" else dept
    need.update(seats=int(seats), department=dept)

    bad = finder.check_request(on, int(start), int(duration))
    if bad:
        st.warning(bad)
        return
    rooms = finder.find_rooms(engine, on, int(start), int(duration), **need)
    when = f"{on:%A %d %b %Y}, {start}:00 to {int(start) + int(duration)}:00"
    if not rooms:
        st.error(f"No {kind.lower()} with {int(seats)}+ seats is free on {when}.")
        alt = finder.nearest_free(engine, on, int(start), int(duration), **need)
        if alt:
            st.markdown("**Nearest free times for the same need**")
            st.dataframe(pd.DataFrame([{"Date": f"{a['date']:%a %d %b}",
                                        "Time": f"{a['start_hour']}:00 to {a['start_hour'] + int(duration)}:00",
                                        "Best room": a["room"], "Rooms free": a["rooms_free"]} for a in alt]),
                         width="stretch", hide_index=True)
        else:
            st.caption("Nothing suitable is free in the next week either. Try fewer seats or a shorter time.")
        return

    best = rooms[0]
    tag = '<span class="tt-tag">your department</span>' if best["own_department"] else ""
    st.markdown(
        f'<div class="tt-pick"><span>Best match for {when}</span><br><b>{best["room"]}</b>{tag}<br>'
        f'<span>{best["capacity"]} seats · {best["room_type"] or ""}'
        f'{" · " + best["lab_type"] if best["lab_type"] else ""} · floor {best["floor"]}'
        f'{" · usually: " + best["owner"] if best["owner"] else ""}</span></div>', unsafe_allow_html=True)
    st.markdown(f"**All {len(rooms)} free rooms that fit**")
    st.dataframe(pd.DataFrame([{
        "Room": r["room"], "Seats": r["capacity"], "Spare seats": r["spare_seats"],
        "Type": r["lab_type"] or r["room_type"], "Floor": r["floor"],
        "Your dept": "yes" if r["own_department"] else "", "Usually used by": r["owner"]} for r in rooms]),
        width="stretch", hide_index=True, height=min(420, 40 + 35 * len(rooms)))

    if not auth.can(role, "book"):
        st.caption("Your account can view availability but not book. Ask the committee for coordinator access.")
        return
    with st.form("book"):
        st.subheader("Book it")
        b1, b2 = st.columns([1, 2])
        pick = b1.selectbox("Room", [r["room"] for r in rooms])
        purpose = b2.text_input("What is it for?", placeholder="e.g. Extra lecture, 5B IT, Prof. Rao")
        if st.form_submit_button(f"Book for {when}", type="primary"):
            ok, msg = finder.book(engine, pick, on, int(start), int(duration), dept, purpose, user["email"])
            S.f_date = on
            flash(msg, "success" if ok else "error")


# ------------------------------------------------------------------ timetables
def page_timetables():
    header("Timetables", "Four views of the same timetable: by class, teacher, department or room.")
    if need_rooms():
        return
    f = views.frame(engine)
    has_generated = bool((f["source"] == "generated").any()) if len(f) else False
    by_label = st.radio("View by", ["Class", "Teacher", "Department", "Room"], horizontal=True,
                        index=0 if has_generated else 3)
    by = {"Class": "student", "Teacher": "teacher", "Department": "department", "Room": "room"}[by_label]
    names = views.keys(engine, by, f)
    if not names:
        st.info("Class, teacher and department timetables appear once a timetable has been generated "
                "and published. Until then, the Room view shows what was imported from the sheets.")
        return
    c1, c2 = st.columns([2, 1])
    key = c1.selectbox(by_label, names)
    week = None
    if by == "room":
        week = c2.date_input("Show bookings for the week of", value=db.today())
    if by != "room" and not has_generated:
        st.caption("Showing imported data only.")
    table = views.grid(engine, by, key, week, f)
    st.markdown(grid_html(table), unsafe_allow_html=True)
    st.write("")
    d1, d2, d3 = st.columns(3)
    d1.download_button(f"Download this {by_label.lower()} (CSV)", table.to_csv(), f"{key}.csv", "text/csv")
    if d2.button(f"Prepare all {by_label.lower()} timetables (Excel)"):
        S["_xl"] = (by, views.export_excel(engine, by, week))
    if S.get("_xl", (None,))[0] == by:
        d2.download_button("Download Excel", S["_xl"][1], f"timetables_by_{by}.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    d3.download_button("Download full list (CSV)", views.flat(engine, f).to_csv(index=False),
                       "timetable_full.csv", "text/csv")
    if by in ("student", "teacher"):
        st.markdown("**Printable sheets in the college format**")
        p1, p2 = st.columns(3)[:2]
        one = pdfs.class_pdf(engine, key) if by == "student" else pdfs.teacher_pdf(engine, key)
        p1.download_button(f"Download PDF for {key}", one, f"{key}.pdf", "application/pdf")
        if p2.button(f"Prepare all {by_label.lower()} sheets (PDF)"):
            with st.spinner("Building one page per " + by_label.lower() + "..."):
                S["_pdf"] = (by, pdfs.all_pdf(engine, by))
        if S.get("_pdf", (None,))[0] == by:
            p2.download_button("Download PDF (all)", S["_pdf"][1], f"timetables_{by}.pdf", "application/pdf")


# ------------------------------------------------------------------ bookings
def page_bookings():
    header("Bookings", "One-off room bookings. Each one applies to its date only.")
    show_all = auth.can(role, "cancel_any") or st.toggle("Show everyone's bookings", value=False)
    upcoming = st.toggle("Upcoming only", value=True)
    rows = finder.list_bookings(engine, None if show_all else user["email"],
                                db.today() if upcoming else None)
    if not rows:
        st.info("No bookings to show.")
        return
    table = pd.DataFrame([{
        "Date": pd.Timestamp(r["date"]).strftime("%a %d %b %Y"), "Room": r["room"],
        "Time": f"{r['start_hour']}:00 to {r['start_hour'] + r['hours']}:00",
        "Department": r["department"] or "", "Purpose": r["purpose"] or "",
        "Booked by": r["booked_by"] or ""} for r in rows])
    st.dataframe(table, width="stretch", hide_index=True, height=min(520, 40 + 35 * len(table)))
    st.download_button("Download (CSV)", table.to_csv(index=False), "bookings.csv", "text/csv")
    mine = [r for r in rows if auth.can(role, "cancel_any")
            or (auth.can(role, "cancel_own") and r["booked_by"] == user["email"])]
    if mine:
        st.subheader("Cancel a booking")
        label = lambda r: (f"{pd.Timestamp(r['date']):%d %b} · {r['room']} · {r['start_hour']}:00 · "
                           f"{(r['purpose'] or '')[:40]} · {r['booked_by']}")
        pick = st.selectbox("Booking", mine, format_func=label)
        if st.button("Cancel this booking"):
            ok, msg = finder.cancel(engine, pick["booking_key"], user["email"], auth.can(role, "cancel_any"))
            flash(msg, "success" if ok else "error")


# ------------------------------------------------------------------ assistant (admin)
def page_assistant():
    header("Assistant", "Ask about teachers, rooms and class schedules.")
    if "assistant_messages" not in S:
        S.assistant_messages = []
    for message in S.assistant_messages:
        with st.chat_message(message["role"]):
            st.write(message["content"])
    prompt = st.chat_input("Ask the timetable assistant")
    if prompt:
        S.assistant_messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.write(prompt)
        with st.chat_message("assistant"):
            with st.spinner("Checking the timetable..."):
                answer = chatbot.respond(engine, prompt, db.today(), S.assistant_messages[:-1])
            st.write(answer)
        S.assistant_messages.append({"role": "assistant", "content": answer})


# ------------------------------------------------------------------ data (admin)
def page_data():
    header("Data", "Rooms, classes, teachers and preferences. Everything the timetable is built from.")
    counts = {t: db.q(engine, f"select count(*) n from {t}")[0]["n"]
              for t in ("rooms", "class_groups", "teachers", "teaching_load", "placements", "bookings")}
    m = st.columns(6)
    for col, (label, key) in zip(m, [("Rooms and labs", "rooms"), ("Class groups", "class_groups"),
                                     ("Teachers", "teachers"), ("Load rows", "teaching_load"),
                                     ("Weekly cells", "placements"), ("Dated bookings", "bookings")]):
        col.metric(label, counts[key])
    t0, tt, t1, t2, t3, t4, t5 = st.tabs(["MPSTME sheets", "Teachers", "Room workbooks only",
                                          "Inputs template", "Needs checking", "Sheet edits", "Settings"])

    with t0:
        _real_sheets_tab()

    with tt:
        _teachers_tab()

    with t1:
        st.write("Upload the two workbooks the committee already maintains, exactly as they are.")
        for label, parser, key in (("Classroom workbook (one tab per day)", importer.parse_classrooms, "cr"),
                                   ("Lab workbook (one tab per floor)", importer.parse_labs, "lab")):
            up = st.file_uploader(label, type=["xlsx"], key=f"up_{key}")
            if up is None:
                continue
            try:
                res = parser(up)
            except Exception as err:
                st.error(f"That workbook could not be read: {err}")
                continue
            if not res.rooms:
                st.error("No rooms were found. Is this the right workbook?")
                continue
            st.success(f"Read {len(res.rooms)} rooms, {len(res.weekly)} weekly class cells, "
                       f"{len(res.dated)} dated bookings and {len(res.unresolved)} cells that need a person.")
            for n in res.notes:
                st.warning(n)
            diff = sync.diff_upload(engine, res)
            if counts["rooms"] and len(diff):
                st.markdown(f"**{len(diff)} change(s) compared with what is stored**")
                st.dataframe(diff, width="stretch", hide_index=True, height=min(300, 40 + 35 * len(diff)))
            elif counts["rooms"]:
                st.caption("The weekly grid matches what is already stored.")
            if st.button(f"Save {len(res.rooms)} rooms to the database", key=f"save_{key}", type="primary"):
                c = importer.load_into_db(engine, res, user["email"])
                flash(f"Saved {c['rooms']} rooms, {c['weekly']} weekly cells, {c['dated']} new dated bookings. "
                      f"{c['unresolved']} cells need checking." +
                      (f" {c['weekly_skipped']} cells were skipped because the published timetable already uses them."
                       if c["weekly_skipped"] else ""))
        rooms = db.df(engine, "select name, kind, room_type, lab_type, capacity, floor, owner_label from rooms order by kind, name")
        if len(rooms):
            with st.expander(f"Room list ({len(rooms)})"):
                st.dataframe(rooms, width="stretch", hide_index=True)

    with t2:
        st.write("Departments, class groups, teachers, teaching load and preferences come in one workbook "
                 "with eight tabs (Electives is optional).")
        a, b, c = st.columns(3)
        a.download_button("Download blank template", templates.build_template_workbook(),
                          "timetable_inputs_template.xlsx")
        if counts["class_groups"]:
            b.download_button("Download current data", templates.export_current(engine),
                              "timetable_inputs_current.xlsx")
        up = st.file_uploader("Upload the filled workbook", type=["xlsx"], key="up_inputs")
        if up is not None and st.button("Check and save", type="primary"):
            problems = templates.load_workbook_into_db(engine, up, user["email"])
            if problems:
                st.error(f"Nothing was saved. Fix these {len(problems)} problem(s) and upload again:")
                st.dataframe(pd.DataFrame({"Problem": problems}), width="stretch", hide_index=True)
            else:
                flash("Classes, teachers, load and preferences saved.")
        st.divider()
        st.write("No real teaching-load sheet yet? Load a made-up college of realistic size to try the generator.")
        if n_rooms == 0:
            st.caption("Import the room workbooks first so the sample uses the real rooms.")
        s1, s2 = st.columns([1, 3])
        scale = s1.select_slider("Size", options=[0.25, 0.5, 1.0], value=1.0,
                                 format_func=lambda v: {0.25: "Small", 0.5: "Medium", 1.0: "Full college"}[v])
        if s2.button("Load sample college (replaces classes, teachers and load)"):
            problems = sample_data.make_college(engine, seed=0, scale=scale)
            flash("Sample college loaded." if not problems else "; ".join(problems[:3]),
                  "success" if not problems else "error")
        if counts["class_groups"]:
            with st.expander("Department rooms (which rooms each department is authorised to use)"):
                st.dataframe(templates.read_current(engine)["DepartmentRooms"], width="stretch", hide_index=True)
                st.caption("Guessed from the labels in the room workbooks unless you upload a DepartmentRooms tab.")

    with t3:
        un = db.df(engine, """select u.id, r.name as room, u.day, u.hour, u.text from unresolved u
                              join rooms r on r.id=u.room_id order by r.name, u.day, u.hour""")
        if un.empty:
            st.success("Nothing needs checking.")
        else:
            st.write(f"{len(un)} sheet cell(s) say a room is booked but give no date the system could read. "
                     "Each stays blocked every week until you clear it here.")
            st.dataframe(un.drop(columns="id"), width="stretch", hide_index=True)
            pick = st.multiselect("Cells that are no longer needed", un["id"].tolist(),
                                  format_func=lambda i: "{room} {day} {hour}:00 — {text}".format(
                                      **un[un["id"] == i].iloc[0].to_dict())[:110])
            if pick and st.button("Unblock selected cells"):
                for i in pick:
                    row = db.q(engine, "select room_id, day, hour from unresolved where id=:i", i=int(i))[0]
                    db.run(engine, "delete from placements where room_id=:r and day=:d and hour=:h and source='unresolved'",
                           r=row["room_id"], d=row["day"], h=row["hour"])
                    db.run(engine, "delete from unresolved where id=:i", i=int(i))
                flash(f"Unblocked {len(pick)} cell(s).")

    with t4:
        st.write("Edits made on the linked Google Sheet arrive here. Clashing edits are rejected, never applied.")
        if inbox["applied"] or inbox["rejected"]:
            st.info(f"Just processed: {inbox['applied']} applied, {inbox['rejected']} rejected.")
        ed = db.df(engine, "select at, sheet, room, day, hour, new_text, editor, status, note from sheet_edits order by id desc limit 300")
        if ed.empty:
            st.caption("No sheet edits received yet. See SETUP.md to link the Google Sheet.")
        else:
            only = st.toggle("Rejected only", value=False)
            st.dataframe(ed[ed["status"] == "rejected"] if only else ed, width="stretch", hide_index=True)

    with t5:
        sem = semester.get(engine)
        st.markdown("**Semester**")
        st.caption("Used for semester numbers, the importer's year and the PDF headers.")
        with st.form("semester"):
            a1, a2, a3, a4 = st.columns(4)
            ay = a1.text_input("Academic year", sem["academic_year"], help="For example 2026-27")
            term = a2.selectbox("Term", ["Odd", "Even"], index=0 if sem["term"] == "Odd" else 1)
            wef = a3.text_input("With effect from", sem["wef"], placeholder="e.g. 20 July 2026")
            campus = a4.text_input("Campus", sem["campus"])
            if st.form_submit_button("Save semester settings"):
                try:
                    semester.save(engine, academic_year=ay, term=term, wef=wef, campus=campus)
                    flash("Semester settings saved.")
                except ValueError as err:
                    st.error(str(err))
        with st.expander("Start a new semester"):
            st.write("This archives the published timetable (you can download it below at any time), then "
                     "clears generated and hand-edited classes and all locks. Rooms, bookings, classes, "
                     "teachers and the teaching load are kept: upload the new semester's load afterwards.")
            with st.form("new_sem"):
                n1, n2, n3 = st.columns(3)
                nay = n1.text_input("New academic year", sem["academic_year"])
                nterm = n2.selectbox("New term", ["Even", "Odd"], index=0 if sem["term"] == "Odd" else 1)
                nwef = n3.text_input("With effect from", "")
                sure = st.checkbox("I understand the current timetable will be archived and cleared")
                if st.form_submit_button("Start new semester", type="primary"):
                    if not sure:
                        st.error("Tick the box to confirm.")
                    else:
                        try:
                            flash(semester.start_new(engine, nay, nterm, nwef, user["email"]))
                        except ValueError as err:
                            st.error(str(err))
        arch = semester.archives(engine)
        if len(arch):
            st.markdown("**Archived timetables**")
            pick = st.selectbox("Archive", arch["id"].tolist(),
                                format_func=lambda i: f"{arch.set_index('id').at[i, 'label']} "
                                                      f"(saved {pd.Timestamp(arch.set_index('id').at[i, 'created_at']):%d %b %Y})")
            st.download_button("Download archived timetable (Excel)", semester.archive_excel(engine, int(pick)),
                               f"archive_{pick}.xlsx",
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.divider()
        st.markdown("**Sunday classes**")
        st.caption("Sunday is used only for classes whose days_on_campus list Sun (for example the final "
                   "and second-last years). Choose how the generator treats it for them.")
        modes = {"normal": "Like any other day", "only_when_needed": "Only when the weekdays cannot fit the class"}
        cur_mode = db.get_setting(engine, "sunday_mode", "normal")
        mode = st.radio("Sunday", list(modes), format_func=modes.get, index=list(modes).index(cur_mode),
                        horizontal=True)
        if mode != cur_mode and st.button("Save Sunday setting"):
            db.set_setting(engine, "sunday_mode", mode)
            flash("Saved. Generate again to apply it.")
        st.divider()
        st.markdown("**MPSTME rules**")
        with st.form("rules"):
            r1, r2, r3 = st.columns(3)
            ly = int(float(db.get_setting(engine, "lunch_years", 0) or 0))
            new_ly = r1.number_input("Lunch break required up to year (0 = every year)", 0, 6, ly)
            rr = db.get_setting(engine, "room_rule", "any") or "any"
            rules = {"own": "Own allocated rooms only (borrowing needs approval)", "any": "Any suitable room"}
            new_rr = r2.radio("Rooms", list(rules), format_func=rules.get, index=list(rules).index(rr))
            tol = int(float(db.get_setting(engine, "seat_tolerance", 0) or 0))
            new_tol = r3.number_input("Students allowed over a room's capacity (%)", 0, 30, tol,
                                      help="The CR sheet itself seats some classes above capacity "
                                           "(e.g. 65 students in a 60-seat room).")
            if st.form_submit_button("Save rules"):
                db.set_setting(engine, "lunch_years", int(new_ly))
                db.set_setting(engine, "room_rule", new_rr)
                db.set_setting(engine, "seat_tolerance", int(new_tol))
                S.pop("draft", None)
                flash("Saved. Generate again to apply.")
        lent = loans.current(engine)
        if lent:
            st.markdown("**Rooms you have approved for borrowing**")
            for ln in lent:
                a, b2 = st.columns([4, 1])
                a.write(f"{ln['department']} may use {ln['room']} when its own rooms are full "
                        f"(approved by {ln['approved_by']})")
                if b2.button("Withdraw", key=f"rv{ln['department_id']}_{ln['room_id']}"):
                    loans.revoke(engine, ln["department_id"], ln["room_id"], user["email"])
                    flash("Withdrawn. Generate again to apply.")
        st.divider()
        cur = int(float(db.get_setting(engine, "canteen_limit", 0) or 0))
        lim = st.number_input("Canteen limit: most students who should be at lunch in the same hour (0 = not set)",
                              min_value=0, max_value=20000, value=cur, step=50)
        if st.button("Save setting") and lim != cur:
            db.set_setting(engine, "canteen_limit", int(lim))
            flash("Saved.")
        st.caption("Lunch hours are always spread across 12-1, 1-2 and 2-3. The generator reports whether "
                   "the busiest hour stays under this limit.")
        log = db.df(engine, 'select at, "user", action, detail from audit_log order by id desc limit 200')
        with st.expander("Activity log"):
            st.dataframe(log, width="stretch", hide_index=True)


def _real_sheets_tab():
    st.write("Upload the committee's four workbooks exactly as they are. Together they replace the classes, "
             "teachers and teaching load. Filled class cells in the CR, lab and faculty grids are not "
             "imported: the timetable is built fresh from the load sheet.")
    ups = st.file_uploader("The four workbooks: load distribution, individual faculty, CR and lab (any order)",
                           type=["xlsx"], accept_multiple_files=True, key="rs_files")
    if not ups:
        return
    files, problems = real_import.sort_uploads(ups)
    for msg in problems:
        st.warning(msg)
    if problems:
        return
    st.caption(" · ".join(f"{k.upper() if k in ('cr',) else k.title()}: {f.name}" for k, f in files.items()))
    if st.button("Read the four sheets", type="primary"):
        with st.spinner("Reading the sheets..."):
            try:
                S.real = real_import.read_all(files["load"], files["faculty"], files["cr"], files["lab"])
            except Exception as err:
                st.error(f"The sheets could not be read: {err.__class__.__name__}: {err}")
                return
    data = S.get("real")
    if data is None:
        return
    sm = real_import.summary(data)
    m = st.columns(5)
    m[0].metric("Divisions", sm["divisions"])
    m[1].metric("Lab / tutorial batches", sm["batches"])
    m[2].metric("Class hours a week", sm["class hours"])
    m[3].metric("Full-time teachers", sm["core teachers"])
    m[4].metric("Courses with no faculty named", sm["not yet named (TBA)"])
    st.caption(f"{sm['classrooms']} classrooms and {sm['labs']} labs, including the BD lab and AI lab "
               "(Data Science only). Every teacher named in these sheets is full-time: Monday to Friday, "
               "8 AM to 6 PM or the hours written in their faculty grid. Visiting faculty are added on the "
               "Teachers tab (teacher and course) and teach on Saturday, Sunday only if Saturday is full. "
               "Only years 1 and 2 must get a lunch break.")
    if data.notes.get("OE tab clashes"):
        st.warning(f"The OE tab books {len(data.notes['OE tab clashes'])} teacher(s) in two places at once. "
                   "These bookings are copied as they are; fix them in the load sheet (see 'OE tab clashes').")
    for topic, lines in data.notes.items():
        with st.expander(f"{topic} ({len(lines)})"):
            for line in lines:
                st.write("• " + line)
    with st.expander("Classes and the classrooms allocated to them"):
        home = {}
        for code, room, level in data.group_rooms:
            home.setdefault(code, []).append(room + (" (own room)" if level == "home" else ""))
        st.dataframe(pd.DataFrame([{"Class": g["code"], "Department": g["dept"], "Students": g["size"],
                                    "Year": g["year"], "Classrooms": ", ".join(home.get(g["code"], [])) or "none"}
                                   for g in data.groups if not g["parent"]]), width="stretch", hide_index=True)
    if st.button("Save to the database (replaces classes, teachers and load)", type="primary"):
        with st.spinner("Saving..."):
            sm = real_import.save(engine, data, user["email"])
        S.pop("real", None)
        S.pop("draft", None)
        flash(f"Saved {sm['divisions']} divisions, {sm['batches']} batches and {sm['class hours']} class hours "
              "a week. Go to Generate timetable.")


def _visiting_section():
    st.markdown("**Visiting faculty**")
    st.write("Visiting faculty are not in the sheets. List each one with the course they teach, as in the "
             "legend under a printed timetable (one row per course; the course can be its full name or its "
             "initials, e.g. ATSA). Leave Classes blank to give them that course wherever no teacher is named "
             "yet, or list classes (e.g. 9BTI DS) to give it to them there. They are timetabled on Saturday, "
             "and Sunday only if Saturday is full.")
    cur = db.df(engine, "select teacher as \"Teacher\", course as \"Course\", classes as \"Classes\" "
                        "from visiting order by id")
    if cur.empty:
        cur = pd.DataFrame({"Teacher": pd.Series(dtype=str), "Course": pd.Series(dtype=str),
                            "Classes": pd.Series(dtype=str)})
    up = st.file_uploader("Or upload a list (Excel or CSV with columns Teacher, Course, Classes)",
                          type=["xlsx", "csv"], key="vf_up")
    if up is not None:
        try:
            cur = pd.DataFrame(real_import.read_visiting_file(up)).rename(
                columns={"teacher": "Teacher", "course": "Course", "classes": "Classes"})
        except Exception as err:
            st.error(f"That list could not be read: {err}")
    ed = st.data_editor(cur.fillna(""), num_rows="dynamic", hide_index=True, width="stretch", key="vf_edit")
    if st.button("Save visiting faculty and assign their courses", type="primary"):
        rep_lines = real_import.save_visiting(engine, [dict(teacher=r["Teacher"], course=r["Course"],
                                                            classes=r["Classes"]) for _, r in ed.iterrows()],
                                              user["email"])
        S.vf_report = rep_lines
        S.pop("draft", None)
        st.rerun()
    for line in S.get("vf_report", []):
        (st.warning if ("no course" in line or "Left with" in line) else st.success)(line)


def _teachers_tab():
    tt = real_import.teachers_table(engine)
    if tt.empty:
        st.info("No teachers yet.")
        return
    _visiting_section()
    st.divider()
    st.write("Everyone named in the sheets is full-time (Monday to Friday); visiting faculty teach only at "
             "the weekend. Switch anyone who is listed wrongly, then generate again.")
    kinds = ["core", "visiting"]
    show = st.radio("Show", ["Everyone", "Visiting", "Full-time", "Not yet named (TBA)"], horizontal=True)
    view = tt if show == "Everyone" else tt[tt["kind"] == {"Visiting": "visiting", "Full-time": "core",
                                                             "Not yet named (TBA)": "tba"}[show]]
    edited = st.data_editor(view.rename(columns={"teacher": "Teacher", "department": "Department", "kind": "Kind",
                                                 "note": "When they can teach", "hours": "Hours a week"}),
                            column_config={"id": None, "Kind": st.column_config.SelectboxColumn(
                                "Kind", options=kinds + ["tba", "open elective"])},
                            disabled=["Teacher", "Department", "When they can teach", "Hours a week"],
                            hide_index=True, width="stretch", key="teacher_kinds")
    changed = [(int(r["id"]), r["Kind"]) for _, r in edited.iterrows()
               if r["Kind"] in kinds and r["Kind"] != view.set_index("id").at[r["id"], "kind"]]
    if changed and st.button(f"Save {len(changed)} change(s)", type="primary"):
        for tid, kind in changed:
            real_import.set_teacher_kind(engine, tid, kind, user["email"])
        S.pop("draft", None)
        flash(f"Saved. {len(changed)} teacher(s) changed; generate again to use it.")


# ------------------------------------------------------------------ generate (admin)
def _dept_table(d):
    """Hours placed per department in this draft, and rooms of other departments used."""
    p = solver.load_problem(engine)
    placed = {r["session_key"]: r for r in d["rows"]}
    tot, got, other = defaultdict(int), defaultdict(int), defaultdict(int)
    own = defaultdict(set)
    for g, v in p.groups.items():
        if not v["parent"]:
            own[v["dept"]] |= p.allowed.get(g, set())
    for dep, ids in p.dept_rooms.items():
        own[dep] |= ids
    for s in p.sessions:
        dep = p.groups[p.root(s["group"])]["dept"]
        tot[dep] += s["dur"]
        r = placed.get(p.key_of(s))
        if r:
            got[dep] += s["dur"]
            if r["room_id"] not in own[dep]:
                other[dep] += s["dur"]
    rows = [{"Department": p.depts.get(k, "-"), "Hours": tot[k], "Placed": got[k],
             "Placed %": round(100 * got[k] / max(1, tot[k]), 1), "In other depts' rooms (h)": other[k]}
            for k in tot]
    rows.sort(key=lambda r: (-r["Placed %"], r["Department"]))
    with st.expander("By department", expanded=True):
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
        done = [r["Department"] for r in rows if r["Placed %"] == 100]
        if done:
            st.caption("Fully placed: " + ", ".join(done))


def _score_row(label, sc):
    return {"Stage": label, "Hours placed": f"{sc['placed_hours']}/{sc['total_hours']}",
            "Hours with no complaint": f"{sc['preference']}%", "Worst-off dept (0-10)": sc["fairness_min"],
            "In own dept rooms": "n/a" if sc["own_room_share"] is None else f"{sc['own_room_share']}%",
            "Lectures in home room": f"{sc['home_room_share']}%",
            "Busiest lunch hour": f"{sc['lunch_peak_share']}% of students",
            "Idle hours per class-day": sc["gaps"], "Penalty": sc["penalty"]}


def page_generate():
    header("Generate timetable", "Check the inputs, build the timetable, let the agents negotiate, then publish.")
    if need_rooms():
        return
    if not db.q(engine, "select 1 from teaching_load limit 1"):
        st.info("There is no teaching load yet. Upload the inputs workbook, or load the sample college, "
                "on the Data page.")
        return
    p = solver.load_problem(engine)
    hours = sum(s["dur"] for s in p.sessions)
    m = st.columns(6)
    m[0].metric("Class hours a week", hours)
    m[1].metric("Class groups", len(p.groups))
    m[2].metric("Teachers", len(p.teachers))
    m[3].metric("Rooms and labs", len(p.rooms))
    m[4].metric("Elective blocks", len({s["block"] for s in p.sessions if s.get("block")}))
    m[5].metric("Locked classes", sum(1 for s in p.sessions if s.get("lock")))
    problems = solver.check_feasible(p)
    if problems:
        st.error(f"{len(problems)} thing(s) make a complete timetable impossible. You can still generate; "
                 "the affected classes will be listed as not placed.")
        st.dataframe(pd.DataFrame({"Problem": problems}), width="stretch", hide_index=True)
    else:
        st.success("Inputs check passed: nothing obviously impossible.")

    if solver.CP_SAT_ERROR:
        st.warning("The exact solver (OR-Tools) could not be loaded on this computer, so the "
                   "polish step is skipped. Timetables are still complete and checked. "
                   "See 'OR-Tools will not load on Windows' in README.md to fix it.\n\n"
                   f"Details: {solver.CP_SAT_ERROR}")
    _ceiling_note(p)
    c0, c1, c2, c3 = st.columns(4)
    secs = c0.slider("Time to build (seconds)", 30, 600, 90, step=30,
                     help="On the real even-semester load every class was placed in about 90 seconds. "
                          "More time returns more borrowed rooms and makes days more compact.")
    may_borrow = c0.checkbox("Look for rooms to borrow", value=True, disabled=p.room_rule != "own",
                             help="Classes that cannot fit in their own rooms are planned in other departments' "
                                  "rooms. You approve or refuse every such room before publishing.")
    polish = c1.slider("Exact-solver polish (seconds)", 0, 300, 0, step=30,
                       disabled=bool(solver.CP_SAT_ERROR),
                       help="CP-SAT re-times one department-year at a time. 0 skips this step.")
    rounds = c2.slider("Negotiation rounds", 0, 400, 150, step=50,
                       help="Department and room agents trade slots and rooms. 0 skips this step.")
    brains = _trained_model()
    algos = ["expected_sarsa", "q_learning"]
    algo = c3.radio("Agents learn with", algos,
                    index=algos.index(brains["algo"]) if brains and brains.get("algo") in algos else 0,
                    format_func=lambda a: {"expected_sarsa": "Expected SARSA", "q_learning": "Q-Learning"}[a])
    use_model = False
    with st.expander("Trained agent model" + (" (loaded)" if brains else " (none)")):
        if brains:
            info = brains.get("info", {})
            st.write(f"Trained with **{brains.get('algo', '?').replace('_', ' ').title()}**"
                     + (f" on {info['trained_on']}" if info.get("trained_on") else "")
                     + (f", {info['episodes']} episodes" if info.get("episodes") else "")
                     + f"; knows {len(brains.get('dept', {}))} departments.")
            use_model = st.checkbox("Start the agents from this model", value=True,
                                    help="Agents begin with what they learned in training instead of from zero. "
                                         "New departments start from the average of the others.")
        else:
            st.caption("No model yet: agents learn from zero on every run. Train one with the Colab "
                       "notebook and upload agent_brains.json here.")
        if auth.can(role, "generate"):
            up = st.file_uploader("Upload agent_brains.json", type=["json"], key="brains_up")
            if up is not None:
                got = agents.load_brains(up.getvalue().decode("utf-8", "ignore"))
                if got:
                    db.set_setting(engine, "agent_brains", json.dumps(got))
                    db.log(engine, user["email"], "upload agent model", got.get("info", {}))
                    st.success("Model saved. It is used from the next Generate.")
                else:
                    st.error("That file is not an agent model made by this app's notebook.")
    _rules_panel()
    if st.button("Generate", type="primary"):
        with st.status("Building the timetable...", expanded=True) as status:
            bar = st.progress(0.0, "Placing every class...")
            owners = loans._owners(engine)
            res = fullload.place(p, secs, borrow=may_borrow, owners=owners,
                                 progress=lambda what, h, tot: bar.progress(min(1.0, h / max(1, tot)),
                                                                            f"{what}: {h} of {tot} hours placed"))
            bar.empty()
            rows = res.rows
            base_p, p = p, fullload.with_loans(p, res.loans)      # checked as if the loans were approved
            stages = [_score_row("1 · Built", validate.score(p, rows))]
            if polish:
                st.write(f"Polishing with the exact solver (about {polish} seconds)...")
                from board import Board
                b = Board(p).load_rows(rows)
                solver.reserve_lunch(p, b)
                solver.improve(p, b, polish, workers=max(2, min(8, os.cpu_count() or 2)))
                rows = solver.board_rows(p, b)
                stages.append(_score_row("2 · After exact-solver polish", validate.score(p, rows)))
            report = None
            if rounds:
                st.write(f"Agents negotiating for {rounds} rounds...")
                rows, report = agents.negotiate(p, rows, rounds=rounds, algo=algo, seed=0,
                                                brains=brains if use_model else None)
                stages.append(_score_row("3 · After agent negotiation", report["after"]))
            st.write("Auditing every rule independently...")
            errors = validate.audit(p, rows)
            from board import Board
            unplaced = solver.unplaced_reasons(p, Board(p).load_rows(rows))
            S.draft = dict(rows=rows, stages=stages, report=report, errors=errors, unplaced=[
                {"Class": p.groups[u["session"]["group"]]["code"], "Subject": u["session"]["subject"],
                 "Teacher": p.teachers[u["session"]["teacher"]]["name"], "Why": u["reason"]} for u in unplaced],
                score=validate.score(p, rows), lunch=validate.lunch_plan(p, rows)[0],
                students=sum(p.groups[g]["size"] for g in p.leaves()), limit=p.canteen_limit,
                lock_notes=list(base_p.lock_notes), loans=fullload.loans_used(base_p, rows, owners), refused=[])
            status.update(label="Done", state="complete", expanded=False)

    d = S.get("draft")
    if not d:
        return
    st.subheader("Result (draft, not yet published)")
    for note in d.get("lock_notes", []):
        st.warning(note)
    if d["errors"]:
        st.error(f"The audit found {len(d['errors'])} rule violation(s). This is a bug; do not publish.")
        st.dataframe(pd.DataFrame({"Violation": d["errors"]}), width="stretch", hide_index=True)
    else:
        ly = int(float(db.get_setting(engine, "lunch_years", 0) or 0))
        st.success("Audit passed: no double-booked rooms, teachers or classes; every class fits its room; "
                   + (f"years 1 to {ly} have a lunch hour." if ly else "everyone has a lunch hour.")
                   + (" Every class is in its own allocated room or an approved borrowed one."
                      if db.get_setting(engine, "room_rule", "any") == "own" else ""))
    sc = d["score"]
    m = st.columns(4)
    m[0].metric("Hours placed", f"{sc['placed_hours']} of {sc['total_hours']}")
    m[1].metric("Still waiting (sessions)", len(d["unplaced"]))
    m[2].metric("Hours in borrowed rooms", sum(x["hours"] for x in d["loans"]))
    m[3].metric("Rooms needing your approval", sum(not x["approved"] for x in d["loans"]))
    st.dataframe(pd.DataFrame(d["stages"]), width="stretch", hide_index=True)
    st.caption("Penalty is the single number the solver and agents try to lower: unmet preferences, "
               "extra days on campus and idle hours. Lower is better.")
    _dept_table(d)
    approve = _loan_plan(d)
    if d["unplaced"]:
        st.warning(f"{len(d['unplaced'])} class session(s) could not be placed:")
        st.dataframe(pd.DataFrame(d["unplaced"]), width="stretch", hide_index=True)
        if db.get_setting(engine, "room_rule", "any") == "own":
            _borrow_section(d)
        _suggest_section(d)

    lunch = pd.DataFrame([{"Day": day, **{hour_label(h): d["lunch"].get((day, h), 0) for h in (12, 13, 14)}}
                          for day in DAYS]).set_index("Day")
    st.markdown("**Students at lunch in each hour**")
    st.dataframe(lunch, width="stretch")
    peak = int(lunch.values.max()) if lunch.size else 0
    if d["limit"]:
        (st.success if peak <= d["limit"] else st.warning)(
            f"Busiest lunch hour: {peak} students. Canteen limit: {d['limit']}.")

    rep = d["report"]
    if rep:
        with st.expander("What the agents did"):
            a = st.columns(4)
            a[0].metric("Requests made", rep["proposals"])
            a[1].metric("Accepted", rep["accepted"])
            a[2].metric("Room disputes ruled on", rep["contested"])
            a[3].metric("Requests conceded", rep["conceded"])
            st.line_chart(pd.DataFrame(rep["history"], columns=["Round", "Penalty"]).set_index("Round"))
            st.markdown("**Department agents**")
            st.dataframe(pd.DataFrame([{"Department": k, "Penalty per hour before": v["before"],
                                        "After": v["after"], "Reward earned": v["reward"], **v["actions"]}
                                       for k, v in rep["per_dept"].items()]), width="stretch", hide_index=True)
            if rep["room_rules"]:
                st.markdown("**Room agents: how often each floor used each rule**")
                st.dataframe(pd.DataFrame(rep["room_rules"]).T, width="stretch")
            if rep.get("brains"):
                st.caption(("Started from the trained model. " if rep.get("pretrained") else "")
                           + "Download what the agents know now to reuse it as the model.")
                st.download_button("Download agent_brains.json", json.dumps(rep["brains"]),
                                   "agent_brains.json", "application/json")

    st.divider()
    st.write("Publishing makes this the live timetable. It replaces the weekly classes imported from the "
             "sheets and any earlier generated timetable. Dated bookings are kept.")
    ok = st.checkbox("I have reviewed the result")
    if approve is None:
        st.info("You refused some rooms above. Plan again without them before publishing.")
        return
    if st.button("Publish timetable", type="primary", disabled=bool(d["errors"]) or not ok):
        if approve:
            loans.approve(engine, approve, user["email"])
        done, why = versions.publish(engine, d["rows"], user["email"])
        if not done:
            st.error("Not published: the classes, rooms or bookings changed after this draft was made. "
                     "Generate again. First problem: " + why[0])
            return
        del S["draft"]
        flash("Timetable published. See it under Timetables.")


def _redo_draft(p, rows, d, label="After borrowing rooms"):
    """Recompute the audit, the unplaced list and the score after rows changed."""
    from board import Board
    need = fullload.loans_used(p, rows, loans._owners(engine))
    p = fullload.with_loans(p, need)
    unplaced = solver.unplaced_reasons(p, Board(p).load_rows(rows))
    d.update(loans=need, rows=rows, errors=validate.audit(p, rows), score=validate.score(p, rows),
             lunch=validate.lunch_plan(p, rows)[0], unplaced=[
                 {"Class": p.groups[u["session"]["group"]]["code"], "Subject": u["session"]["subject"],
                  "Teacher": p.teachers[u["session"]["teacher"]]["name"], "Why": u["reason"]} for u in unplaced])
    d["stages"].append(_score_row(f"{len(d['stages']) + 1} · {label}", d["score"]))


def _ceiling_note(p):
    """The most the own rooms can hold, so nobody blames the generator for a shortage of rooms."""
    if p.room_rule != "own":
        return
    c = fullload.own_room_ceiling(p)
    if c and c["ceiling"] < c["total"]:
        st.info(f"The rooms allocated to each department can hold at most {c['ceiling']} of the {c['total']} class "
                f"hours, even if nothing ever clashed. At least {c['total'] - c['ceiling']} hours must use another "
                "department's room.")
        with st.expander("Where rooms are short"):
            st.dataframe(pd.DataFrame(c["short"], columns=["Department", "Short of", "Hours that cannot fit"]),
                         width="stretch", hide_index=True)
            st.caption("When departments share rooms, the shortage is listed under one of them.")


def _loan_plan(d):
    """Every borrowed room in the draft, for the admin to approve or refuse.
    -> [(department id, room id)] to approve, or None if some were refused."""
    new = [x for x in d["loans"] if not x["approved"]]
    if not new:
        return []
    st.markdown("#### Rooms this timetable borrows")
    st.write("These classes did not fit in their own department's rooms. Publishing approves the ticked rooms. "
             "Untick any you do not agree to and plan again.")
    ed = st.data_editor(pd.DataFrame([{"Approve": True, "Department": x["department"], "Borrows": x["room"],
                                       "Room belongs to": x["owner"], "Hours a week": x["hours"],
                                       "Classes": x["classes"]} for x in new]),
                        hide_index=True, width="stretch", key=f"loan_plan_{len(d['stages'])}",
                        disabled=["Department", "Borrows", "Room belongs to", "Hours a week", "Classes"])
    refused = [x for x, ok in zip(new, ed["Approve"]) if not ok]
    if not refused:
        return [(x["dept_id"], x["room_id"]) for x in new]
    if st.button(f"Plan again without {len(refused)} room(s)", type="primary"):
        p = solver.load_problem(engine)
        no = {tuple(x) for x in d["refused"]} | {(x["dept_id"], x["room_id"]) for x in refused}
        yes = [x for x in d["loans"] if (x["dept_id"], x["room_id"]) not in no]
        with st.spinner("Planning again without those rooms (about a minute)..."):
            q = fullload.with_loans(p, yes)
            res = fullload.repair(q, fullload.without_borrowed(q, d["rows"]), 60, refuse=no, tidy=45,
                                  owners=loans._owners(engine))
        d["refused"] = [list(x) for x in no]
        _redo_draft(p, res.rows, d, "Without refused rooms")
        flash(f"Planned again. {len(d['unplaced'])} session(s) are still waiting.")
    return None


def _trained_model():
    """The agents' saved learning: uploaded on this page (kept in the database)
    first, else agent_brains.json next to app.py. -> dict or None."""
    saved = db.get_setting(engine, "agent_brains")
    got = agents.load_brains(saved) if saved else None
    if got:
        return got
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_brains.json")
    return agents.load_brains(path) if os.path.exists(path) else None


KIND_LABEL = {"move": "Move classes (safe, can apply)", "teacher": "Another teacher",
              "saturday": "Saturday with a visiting teacher", "split": "Split the division",
              "none": "Nothing single fits"}


def _suggest_section(d):
    """Other ways to fit what is still waiting; every idea is checked against all rules."""
    st.markdown("#### Other ways to fit the remaining classes")
    p = solver.load_problem(engine)
    ideas = suggest.suggest_all(p, d["rows"])
    if not ideas:
        return
    moves = sum(1 for i in ideas if i["kind"] == "move")
    st.write("Each idea below was tried against every rule (clashes, rooms, teacher hours and limits, "
             "lunch, open electives) before being shown. **Moves** only shift classes in this draft and "
             "can be applied here; the others need a decision by the HoD or the committee.")
    counts = pd.Series([KIND_LABEL[i["kind"]] for i in ideas]).value_counts()
    st.caption(" · ".join(f"{k}: {v}" for k, v in counts.items()))
    st.dataframe(pd.DataFrame([{"Class": i["cls"], "Idea": KIND_LABEL[i["kind"]], "Details": i["text"]}
                               for i in ideas]), width="stretch", hide_index=True)
    if moves and st.button(f"Apply the safe moves ({moves} idea(s); classes are re-checked one by one)",
                           type="primary"):
        rows, made = suggest.rescue_pass(p, d["rows"], rounds=3)
        _redo_draft(p, rows, d, "After suggested moves")
        flash(f"Made {len(made)} move(s). {len(d['unplaced'])} session(s) are still waiting.")
    st.markdown("**Fill the rest with the exact solver**")
    st.write("Re-plans, with CP-SAT, the part of the timetable around each waiting class (its department-year, "
             "the other classes of the teachers involved and the classes in the rooms it could use) and keeps "
             "the new plan only if everything placed stays placed and every rule is met. Rooms you have "
             "approved for borrowing are used; approve more above and run it again to fit more. "
             "On the real sheets this reached every class (100%) at maximum load.")
    secs = st.slider("Time for the exact solver (seconds)", 60, 900, 300, step=60, key="fill_secs")
    if st.button("Fill the rest", type="primary"):
        with st.spinner(f"Re-planning around the waiting classes (up to about {secs // 60} min)..."):
            p, rows, log = suggest.fill_to_max(engine, p, d["rows"], fill_seconds=secs, cycles=3,
                                               approve_loans=False)
        _redo_draft(p, rows, d, "After exact fill")
        flash(f"Placed {sum(c['gained'] for c in log)} more hour(s). "
              f"{len(d['unplaced'])} session(s) are still waiting.")


def _rules_panel():
    """College rules the solver keeps (admins can change them without touching code)."""
    with st.expander("College rules"):
        c1, c2, c3, c4 = st.columns(4)
        daily = c1.number_input("Teacher: most hours a day (0 = no limit)", 0, 10,
                                int(float(db.get_setting(engine, "teacher_max_daily", 0) or 0)))
        run = c2.number_input("Teacher: most hours in a row (0 = no limit)", 0, 10,
                              int(float(db.get_setting(engine, "teacher_max_run", 0) or 0)))
        opts = {"any": "Any day", "mon_sat": "Monday to Saturday", "weekdays": "Monday to Friday"}
        cur = db.get_setting(engine, "tba_days", "any") or "any"
        tba = c3.selectbox("Teachers not yet named (TBA) teach", list(opts), index=list(opts).index(cur),
                           format_func=opts.get)
        tol = c4.number_input("Seats: % over capacity allowed", 0, 30,
                              int(float(db.get_setting(engine, "seat_tolerance", 0) or 0)))
        st.caption("Changes apply from the next Generate. The independent check on the Report page tests "
                   "the same rules.")
        if st.button("Save rules"):
            for k, v in (("teacher_max_daily", daily), ("teacher_max_run", run), ("tba_days", tba),
                         ("seat_tolerance", tol)):
                db.set_setting(engine, k, v)
            db.log(engine, user["email"], "change rules", dict(daily=daily, run=run, tba=tba, tolerance=tol))
            flash("Rules saved. Generate again to use them.")


# ------------------------------------------------------------------ report (admin)
def page_report():
    header("Report", "How much of the load is in the published timetable, what is left and why, "
                     "teacher workload, and an independent check of every rule.")
    if not db.q(engine, "select 1 from placements where session_key is not null limit 1"):
        st.info("Publish a timetable first (Generate timetable page).")
        return
    names = report.departments(engine)
    saved = db.get_setting(engine, "report_department", "") or ""
    opts = ["All departments"] + names
    pick = st.selectbox("Department", opts, index=opts.index(saved) if saved in opts else 0,
                        help="Show the numbers, waiting classes, workload and PDF for one department.")
    dept = None if pick == "All departments" else pick
    if pick != saved:
        db.set_setting(engine, "report_department", pick)
    if st.button("Refresh") or S.get("report_for") != pick or "report" not in S:
        with st.spinner("Checking the timetable..."):
            S.report = report.build(engine, dept)
            S.report_for = pick
    r = S.report
    L = r["load"]
    m = st.columns(5)
    m[0].metric("Class hours placed", f"{L['placed']} / {L['hours']}", f"{L['pct']}%", delta_color="off")
    m[1].metric("Divisions / batches", f"{L['divisions']} / {L['batches']}")
    m[2].metric("Teachers (TBA)", f"{L['teachers']} ({L['tba']})")
    if dept:
        m[3].metric("Hours in other depts' rooms", L["borrowed_hours"])
    else:
        m[3].metric("Room loans approved", L["loans"])
    m[4].metric("Saturday / Sunday hours", f"{L['saturday']} / {L['sunday']}")
    if dept and L["pct"] == 100:
        st.success(f"Every {dept} class is in the timetable"
                   + (" and none of it uses another department's room." if not L["borrowed_hours"] else "."))
    fails = sum(len(pr) for _, _, pr in r["check"]["rules"])
    (st.success if not fails else st.error)(
        "Independent check: every rule is met." if not fails else f"Independent check: {fails} problem(s) found.")
    t1, t2, t3, t4 = st.tabs(["By department", "Not yet placed", "Teacher workload", "Independent check"])
    with t1:
        st.dataframe(pd.DataFrame(r["by_dept"]), width="stretch", hide_index=True)
    with t2:
        if r["leftovers"]:
            st.dataframe(pd.DataFrame(r["leftovers"]), width="stretch", hide_index=True)
            st.caption("Ideas to fit them are on the Generate timetable page (generate, then see "
                       "'Other ways to fit the remaining classes').")
        else:
            st.success("Every class session is in the timetable.")
    with t3:
        w = pd.DataFrame(r["workload"])
        over = int((w["Over limit"] == "yes").sum()) if len(w) else 0
        st.caption(f"Limits: {r['rules']['max_daily'] or '-'} h a day, {r['rules']['max_run'] or '-'} in a row. "
                   f"{over} teacher(s) over the limits.")
        st.dataframe(w, width="stretch", hide_index=True)
    with t4:
        st.caption("Reads the published timetable from the database and tests every rule with its own code "
                   "(check_timetable.py), separately from the app's own audit.")
        st.dataframe(pd.DataFrame([{"Rule": rule, "Checks": n, "Problems": len(pr),
                                    "Result": "OK" if not pr else "FAIL",
                                    "First problems": "; ".join(pr[:3])} for rule, n, pr in r["check"]["rules"]]),
                     width="stretch", hide_index=True)
        if r["check"]["sheet_clashes"]:
            st.warning("Clashes inside the OE tab of the load sheet (fixed bookings copied as they are; "
                       "fix them in the sheet): " + "; ".join(r["check"]["sheet_clashes"][:12]))
    st.caption("The rule check always covers the whole timetable, since departments share teachers and rooms.")
    st.download_button(f"Download the report (PDF){' for ' + dept if dept else ''}",
                       report.pdf(engine, semester=semester.label(semester.get(engine)), department=dept),
                       f"timetable_report{'_' + dept.replace(' ', '_') if dept else ''}.pdf", "application/pdf")


def _borrow_section(d):
    """Rooms of other departments that are free when a waiting class could come in.
    Nothing is used until an admin ticks it and approves."""
    st.markdown("#### Rooms to borrow from other departments")
    p = solver.load_problem(engine)
    sug, stuck = loans.suggest(engine, p, d["rows"])
    if not sug:
        st.info("No other department's room would help: the classes still waiting have no free time "
                "left (see below).")
    else:
        st.write("These classes could not fit into their own department's rooms. Each line is a room that "
                 "belongs to another department and is free at a time the class could come in. Tick the ones "
                 "you approve; your department's classes will use an approved room only when their own rooms "
                 "are full.")
        table = pd.DataFrame([{"Approve": False, "Borrowing department": e["department"], "Room": e["room"],
                               "Seats": e["capacity"], "Room belongs to": e["owner"],
                               "Classes it would take": e["count"],
                               "Which": "; ".join(e["sessions"][:4]) + (" …" if e["count"] > 4 else ""),
                               "Free for them at": e["when"]} for e in sug])
        ed = st.data_editor(table, hide_index=True, width="stretch", key="borrow_pick",
                            disabled=[c for c in table.columns if c != "Approve"])
        picked = [(sug[i]["dept_id"], sug[i]["room_id"]) for i, ok in enumerate(ed["Approve"]) if ok]
        if st.button(f"Approve {len(picked)} room(s) and place the waiting classes", type="primary",
                     disabled=not picked):
            loans.approve(engine, picked, user["email"])
            p = solver.load_problem(engine)
            rows = loans.place_leftovers(p, d["rows"])
            _redo_draft(p, rows, d)
            flash(f"Approved {len(picked)} room(s). {len(d['unplaced'])} session(s) are still waiting.")
    if stuck:
        with st.expander(f"{len(stuck)} session(s) no borrowed room can help"):
            st.caption("The students or the teacher have no free time left that week (for example a "
                       "visiting teacher with more hours than a weekend holds).")
            st.dataframe(pd.DataFrame(stuck).rename(columns={"session": "Class", "teacher": "Teacher",
                                                             "why": "Why"}), width="stretch", hide_index=True)


# ------------------------------------------------------------------ edit (admin)
def page_edit():
    header("Edit timetable", "Move or swap a class by hand, and lock classes so regenerating keeps them.")
    if not db.q(engine, "select 1 from placements where session_key is not null limit 1"):
        st.info("Publish a timetable first (Generate timetable page).")
        return
    p, b = editor.current(engine)
    c1, c2 = st.columns([1, 3])
    by = c1.radio("Find classes by", ["Class", "Teacher"], horizontal=True)
    if by == "Class":
        names = sorted(v["code"] for v in p.groups.values())
        key = c2.selectbox("Class", names)
        items = editor.sessions(p, b, group_code=key)
    else:
        names = sorted(v["name"] for v in p.teachers.values())
        key = c2.selectbox("Teacher", names)
        items = editor.sessions(p, b, teacher=key)
    if not items:
        st.info("No classes for this selection.")
        return
    labels = {i["key"]: i["text"] for i in items}
    sel = st.selectbox("Class session", list(labels), format_func=labels.get)
    item = next(i for i in items if i["key"] == sel)

    tab_move, tab_swap, tab_lock = st.tabs(["Move", "Swap", "Lock"])
    with tab_move:
        if not item["movable"]:
            st.info("This is part of an elective block: all its options run together, so it cannot be moved "
                    "alone. Change the Electives tab and generate again.")
        elif item["locked"]:
            st.info("This class is locked. Unlock it on the Lock tab to move it.")
        else:
            opts = [o for o in editor.options(p, b, sel) if not o["current"]]
            if not opts:
                st.warning("There is no other time this class could go without breaking a rule.")
            else:
                st.caption(f"{len(opts)} legal time(s). Every one keeps the students, the teacher and the room "
                           "clash-free, keeps a lunch hour and respects campus days and must-have limits.")
                o_lab = {i: f"{o['day']} {hour_label(o['hour'])} · {len(o['rooms'])} free room(s)"
                         for i, o in enumerate(opts)}
                oi = st.selectbox("New time", list(o_lab), format_func=o_lab.get)
                room = st.selectbox("Room", opts[oi]["rooms"],
                                    help="Rooms of this class's department come first, then smallest that fits.")
                if st.button("Move here", type="primary"):
                    ok, msg = editor.move(engine, sel, opts[oi]["day"], opts[oi]["hour"], room, user["email"])
                    flash(msg, "success" if ok else "error")
    with tab_swap:
        others = {i["key"]: i["text"] for i in items if i["key"] != sel and i["movable"] and not i["locked"]}
        if not item["movable"] or item["locked"] or not others:
            st.info("Nothing to swap with here.")
        else:
            other = st.selectbox("Swap times with", list(others), format_func=others.get)
            if st.button("Swap"):
                ok, msg = editor.swap(engine, sel, other, user["email"])
                flash(msg, "success" if ok else "error")
    with tab_lock:
        st.caption("A locked class keeps its day, time and room when the timetable is generated again.")
        l1, l2, l3 = st.columns(3)
        if item["locked"]:
            if l1.button("Unlock this class"):
                flash(editor.unlock(engine, [sel], user["email"])[1])
        elif item["movable"]:
            if l1.button("Lock this class"):
                ok, msg = editor.lock(engine, [sel], user["email"])
                flash(msg, "success" if ok else "error")
        if l2.button(f"Lock everything for {key}"):
            ok, msg = editor.lock(engine, [i["key"] for i in items], user["email"])
            flash(msg, "success" if ok else "error")
        if l3.button(f"Unlock everything for {key}"):
            flash(editor.unlock(engine, [i["key"] for i in items], user["email"])[1])
        locks = editor.all_locks(engine)
        st.markdown(f"**All locked classes ({len(locks)})**")
        if len(locks):
            locks["Hour"] = locks["Hour"].map(hour_label)
            st.dataframe(locks, width="stretch", hide_index=True)


# ------------------------------------------------------------------ live sheets (admin)
def _ago(t):
    if not t:
        return "never"
    t = pd.Timestamp(t).to_pydatetime()
    mins = int((db.now() - t).total_seconds() // 60)
    return "just now" if mins < 1 else f"{mins} min ago" if mins < 120 else f"{t:%d %b, %H:%M}"


def page_live():
    header("Live sheets", "The college's own online workbooks, linked to this app.")
    st.write("Paste the link of each workbook once. The app then looks for changes by itself and handles only the "
             "cells that changed. It only ever reads these files.")
    linked = {x["kind"]: x for x in livesheets.links(engine)}
    for kind, name in livesheets.KINDS.items():
        x = linked.get(kind)
        with st.container(border=True):
            a, b, c = st.columns([5, 1, 1])
            if not x:
                a.markdown(f"**{name}**  \nNot linked")
                continue
            mark = {"ok": "🟢", "review": "🟠", "error": "🔴"}.get(x["status"], "⚪")
            a.markdown(f"{mark} **{name}** · {x['name']}  \n{x['note'] or ''}  \n"
                       f"Checked {_ago(x['checked_at'])} · last change {_ago(x['changed_at'])}")
            if b.button("Check now", key=f"chk_{kind}"):
                with st.spinner("Reading the workbook..."):
                    r = livesheets.check(engine, kind, user=user["email"])
                flash(f"{name}: {r['note']}", "error" if r["status"] == "error" else
                      "warning" if r["status"] == "review" else "success")
            if kind in ("cr", "lab") and x["status"] == "review" and c.button("Apply anyway", key=f"acc_{kind}"):
                r = livesheets.check(engine, kind, accept=True, user=user["email"])
                flash(f"{name}: {r['note']}")
            if c.button("Unlink", key=f"un_{kind}"):
                livesheets.unlink(engine, kind, user["email"])
                flash(f"{name} is no longer linked.")
    with st.form("link_sheet", clear_on_submit=True):
        url = st.text_input("Google Drive link of a workbook (the app works out which one it is)")
        if st.form_submit_button("Link", type="primary"):
            try:
                with st.spinner("Reading the workbook..."):
                    kind, note = livesheets.link(engine, url, user["email"])
                flash(f"{livesheets.KINDS[kind]}: {note}")
            except livesheets.SheetError as err:
                st.error(str(err))
    who = livesheets.robot_email()
    st.caption(f"Files must be shared with {who} (Viewer)." if who else
               "Files must be shared as 'Anyone with the link: Viewer', or set up a service account (SETUP.md).")

    st.divider()
    st.subheader("Update the timetable from the sheets")
    st.write("When the load sheet changes, this keeps the timetable everyone already has and moves only the classes "
             "that have to move. You see the result first; nothing changes until you apply it.")
    files, missing = livesheets.planning_files(engine)
    if missing:
        ups = st.file_uploader("Or upload the four workbooks (any order)", type=["xlsx"], accept_multiple_files=True,
                               key="upd_files")
        st.caption("Not linked yet: " + ", ".join(missing) + ". Uploaded files are used instead of linked ones.")
        for f in ups or []:
            kind = real_import.identify(f)
            if kind:
                files[kind] = f.getvalue()
            else:
                st.warning(f"{f.name} is not one of the four workbooks.")
    ready = set(files) >= set(livesheets.KINDS)
    if st.button("Preview the update", type="primary", disabled=not ready):
        with st.status("Working on a private copy...", expanded=True) as status:
            bar = st.progress(0.0, "Reading the workbooks...")
            try:
                S.staged = versions.stage_update(
                    engine, files, user["email"], 90,
                    lambda what, h, tot: bar.progress(min(1.0, h / max(1, tot)), f"{what}: {h} of {tot} hours"))
                status.update(label="Preview ready", state="complete", expanded=False)
            except Exception as err:
                status.update(label="The preview failed", state="error")
                st.error(f"The sheets could not be used: {type(err).__name__}: {err}. The live timetable is unchanged.")
    g = S.get("staged")
    if not g:
        return
    m = st.columns(5)
    m[0].metric("Changes in the load", len(g["changes"]))
    m[1].metric("Classes that stay put", g["kept"])
    m[2].metric("Classes that move", len(g["moved"]))
    m[3].metric("Hours placed", f"{g['stats']['placed_hours']} of {g['stats']['total_hours']}")
    m[4].metric("New rooms to borrow", g["stats"]["new_loans"])
    if g["errors"]:
        st.error("The result breaks a rule, so it cannot be applied: " + g["errors"][0])
    for title, rows in (("What changed in the load sheet", g["changes"]), ("Classes that move", g["moved"]),
                        ("Rooms to borrow (applying approves these)", [
                            {"Department": x["department"], "Borrows": x["room"], "Room belongs to": x["owner"],
                             "Hours a week": x["hours"], "Classes": x["classes"]}
                            for x in g["loans"] if not x["approved"]]),
                        ("Still without a place", [{"Class": x} for x in g["waiting"]])):
        if rows:
            with st.expander(f"{title} ({len(rows)})", expanded=len(rows) < 15):
                st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    ok = st.checkbox("I have reviewed these changes" + (" and approve the borrowed rooms" if g["stats"]["new_loans"] else ""))
    a, b = st.columns([1, 5])
    if a.button("Apply", type="primary", disabled=not ok or bool(g["errors"])):
        done, msg = versions.apply_update(engine, g, user["email"])
        S.pop("staged", None)
        S.pop("draft", None)
        if done:
            livesheets.reviewed(engine)
        flash(msg, "success" if done else "error")
    if b.button("Discard"):
        S.pop("staged", None)
        st.rerun()


# ------------------------------------------------------------------ versions (admin)
def page_versions():
    header("Versions", "Every timetable that was live before, and the college's Excel layout.")
    h = versions.history(engine)
    st.subheader("Go back")
    if h.empty:
        st.info("Nothing to go back to yet. The live timetable is kept here each time a new one replaces it.")
    else:
        h = h.rename(columns={"id": "Version", "at": "Kept on", "by_user": "By", "reason": "Why", "cells": "Hours"})
        st.dataframe(h, width="stretch", hide_index=True)
        pick = st.selectbox("Version to put back", h["Version"])
        sure = st.checkbox("Replace the live timetable with this version")
        if st.button("Put it back", type="primary", disabled=not sure):
            ok, msg, out = versions.restore(engine, pick, user["email"])
            if ok and not out:
                flash(msg)
            (st.success if ok else st.error)(msg)
            if out:
                st.dataframe(pd.DataFrame({"Left out": out}), width="stretch", hide_index=True)

    st.divider()
    st.subheader("In the college's Excel layout")
    st.write("The live timetable written into the committee's own workbook layout, with upcoming bookings.")
    got, _ = livesheets.planning_files(engine)
    for kind, name in (("cr", "Classrooms"), ("lab", "Labs")):
        a, b = st.columns([1, 2])
        pattern = got.get(kind)
        if not pattern:
            up = b.file_uploader(f"{name}: the college's workbook, used as the pattern", type=["xlsx"], key=f"pat_{kind}")
            pattern = up.getvalue() if up else None
        if pattern and a.button(f"Make the {name.lower()} workbook", key=f"mk_{kind}"):
            with st.spinner("Filling the workbook..."):
                data, n, missed = mirror.fill(engine, kind, pattern)
            S[f"mirror_{kind}"] = (data, n, len(missed))
        if S.get(f"mirror_{kind}"):
            data, n, missed = S[f"mirror_{kind}"]
            a.download_button(f"Download {name.lower()} ({n} cells)", data, f"{name} LIVE.xlsx", key=f"dl_{kind}")
            if missed:
                b.caption(f"{missed} hour(s) have no cell in this layout (for example Sunday classes).")
    with st.expander("Keep a live copy in Google Drive"):
        st.write("Create two empty Excel files in Drive, share them with the service account as **Editor**, and paste "
                 "their links. The app overwrites them with the current timetable. Never use the college's own "
                 "workbooks here.")
        with st.form("mirrors"):
            v = {k: st.text_input(f"{n} live copy", db.get_setting(engine, f"mirror_{k}", "") or "")
                 for k, n in (("cr", "Classrooms"), ("lab", "Labs"))}
            if st.form_submit_button("Save and update now"):
                for k, x in v.items():
                    db.set_setting(engine, f"mirror_{k}", x.strip())
                for line in mirror.refresh(engine):
                    st.write(line)


# ------------------------------------------------------------------ system check (admin)
def page_system():
    header("System check", "Is everything the live app needs in place?")
    rows = []

    def add(what, ok, detail):
        rows.append({"": {True: "🟢", None: "🟠", False: "🔴"}[ok], "What": what, "Detail": detail})
    pg = engine.dialect.name == "postgresql"
    add("Database", True if pg else None, "Hosted Postgres: data survives restarts." if pg else
        "Local file (college.db). Fine on your own computer. On a hosted app, changes are lost when it restarts: "
        "set DATABASE_URL in the secrets.")
    t0 = time.time()
    for _ in range(3):
        db.q(engine, "select 1")
    ms = (time.time() - t0) / 3 * 1000
    add("Database speed", True if ms < 150 else None, f"{ms:.0f} ms a question."
        + ("" if ms < 150 else " Slow: put the database in a region close to where the app is hosted."))
    add("Assistant", True if os.environ.get("GEMINI_API_KEY") else None, "Gemini key is set, model "
        + chatbot.model_name() if os.environ.get("GEMINI_API_KEY") else "GEMINI_API_KEY is not set.")
    who = livesheets.robot_email()
    add("Google access", True if who or os.environ.get("GOOGLE_API_KEY") else None,
        f"Service account {who}." if who else "API key: works for files shared by link."
        if os.environ.get("GOOGLE_API_KEY") else "None set: works only for files shared as 'Anyone with the link'.")
    linked = livesheets.links(engine)
    add("College sheets", all(x["status"] != "error" for x in linked) if linked else None,
        ", ".join(f"{livesheets.KINDS[x['kind']]}: {x['status']}, checked {_ago(x['checked_at'])}" for x in linked)
        or "None linked yet.")
    add("Exact solver", None if solver.CP_SAT_ERROR else True, solver.CP_SAT_ERROR or
        "OR-Tools loads. (The main engine works without it.)")
    live = versions.live_rows(engine)
    if live:
        p = solver.load_problem(engine)
        bad = validate.audit(p, live)
        total = sum(s["dur"] for s in p.sessions)
        add("Live timetable", not bad, f"{len(live)} of {total} hours placed; "
            + ("every rule checked, no clash." if not bad else f"{len(bad)} problem(s), first: {bad[0]}"))
        tba = sum(s["dur"] for s in p.sessions if p.teachers[s["teacher"]]["name"].startswith("TBA"))
        add("Teachers named", tba == 0 or None, "All courses have a teacher." if not tba else
            f"{tba} hours have no named teacher yet (TBA). Clashes for them can only be checked once they are named.")
    else:
        add("Live timetable", None, "Nothing published yet.")
    n = db.q(engine, "select count(*) as n from unresolved")[0]["n"]
    add("Cells needing a person", n == 0 or None, f"{n} sheet cell(s) could not be read (Data > Needs checking).")
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


# ------------------------------------------------------------------ users (admin)
def page_account():
    header("My account", user["email"])
    if user.get("must_change"):
        st.warning("You signed in with a temporary password. Choose your own to continue.")
    st.write(f"Role: **{role.title()}**" + (f" · Department: **{user['department']}**" if user.get("department") else ""))
    with st.form("my_pw", clear_on_submit=True):
        st.subheader("Change my password")
        cur = st.text_input("Current password", type="password")
        p1 = st.text_input("New password (8 or more characters)", type="password")
        p2 = st.text_input("New password again", type="password")
        if st.form_submit_button("Change password", type="primary"):
            ok, msg = auth.change_own_password(engine, user["email"], cur, p1, p2)
            if ok:
                db.log(engine, user["email"], "change password")
                flash(msg)
            st.error(msg)


def page_users():
    header("Users", "Who can sign in, and what they can do.")
    users = db.df(engine, "select email, role, department, must_change from users order by role, email")
    depts = ["(none)"] + dept_names
    waiting = users[users["role"] == auth.PENDING]
    if len(waiting):
        st.subheader(f"Waiting for approval ({len(waiting)})")
        st.caption("Approve only people you know: anyone with the link can ask. The email is not verified.")
        for _, w in waiting.iterrows():
            c1, c2, c3, c4 = st.columns([4, 2, 1, 1], vertical_alignment="bottom")
            c1.markdown(f"**{w['email']}**  \n{w['department'] or 'No department'}")
            r = c2.selectbox("Role", ["viewer", "coordinator", "admin"], key=f"ap_{w['email']}")
            if c3.button("Approve", key=f"ok_{w['email']}", type="primary"):
                ok, msg = auth.set_role(engine, w["email"], r, w["department"])
                db.log(engine, user["email"], "approve user", f"{w['email']} {r}")
                flash(msg, "success" if ok else "error")
            if c4.button("Refuse", key=f"no_{w['email']}"):
                auth.remove_user(engine, w["email"])
                db.log(engine, user["email"], "refuse user", w["email"])
                flash(f"Refused {w['email']}.")
    active = users[users["role"] != auth.PENDING]
    st.dataframe(pd.DataFrame({"Email": active["email"], "Role": active["role"], "Department": active["department"],
                               "Password": ["temporary" if x else "own" for x in active["must_change"]]}),
                 width="stretch", hide_index=True)
    st.caption("Admin: everything. Coordinator: find and book rooms. Viewer: view only.")
    modes = {"open": "Anyone can create an account and use it at once (view only)",
             "approval": "Anyone can ask; an admin approves first",
             "off": "Only admins add people"}
    mode = auth.sign_up_mode(engine)
    pick = st.selectbox("New accounts", list(modes), index=list(modes).index(mode), format_func=modes.get)
    if pick != mode:
        db.set_setting(engine, "sign_up", pick)
        db.log(engine, user["email"], "sign-up setting", pick)
        st.rerun()
    if mode == "open":
        st.caption("Anyone who has the app's link can see the timetables, including teachers' names.")
    with st.form("add_user", clear_on_submit=True):
        st.subheader("Add a user")
        c1, c2, c3, c4 = st.columns(4)
        email = c1.text_input("Email")
        pw = c2.text_input("Temporary password", type="password")
        r = c3.selectbox("Role", ROLES, index=1)
        dp = c4.selectbox("Department", depts)
        if st.form_submit_button("Add user", type="primary"):
            ok, msg = auth.create_user(engine, email, pw, r, None if dp == "(none)" else dp, temporary=True)
            if ok:
                db.log(engine, user["email"], "add_user", f"{email} {r}")
                flash(msg + " They must choose their own password when they first sign in.")
            st.error(msg)
    others = [u for u in active["email"] if u != user["email"]]
    if not others:
        return
    st.subheader("Change a user")
    who = st.selectbox("User", others)
    row = active[active["email"] == who].iloc[0]
    c1, c2, c3 = st.columns(3)
    with c1.form(f"role_{who}"):
        r = st.selectbox("Role", ROLES, index=ROLES.index(row["role"]))
        dp = st.selectbox("Department", depts, index=depts.index(row["department"]) if row["department"] in depts else 0)
        if st.form_submit_button("Save role"):
            ok, msg = auth.set_role(engine, who, r, None if dp == "(none)" else dp)
            if ok:
                db.log(engine, user["email"], "change role", f"{who} {r}")
            flash(msg, "success" if ok else "error")
    with c2.form(f"reset_{who}", clear_on_submit=True):
        pw = st.text_input("New temporary password", type="password")
        if st.form_submit_button("Reset password"):
            ok, msg = auth.set_password(engine, who, pw, temporary=True)
            if ok:
                db.log(engine, user["email"], "reset password", who)
                flash(f"Password reset for {who}. They must choose their own when they sign in.")
            st.error(msg)
    with c3.form(f"remove_{who}"):
        sure = st.checkbox(f"Remove {who}")
        if st.form_submit_button("Remove"):
            if not sure:
                st.error("Tick the box first.")
            else:
                ok, msg = auth.remove_user(engine, who)
                db.log(engine, user["email"], "remove user", who)
                flash(msg, "success" if ok else "error")


{"Find a room": page_find, "Timetables": page_timetables, "Bookings": page_bookings,
 "My account": page_account, "Assistant": page_assistant, "Live sheets": page_live, "Versions": page_versions,
 "System check": page_system, "Data": page_data, "Generate timetable": page_generate, "Edit timetable": page_edit,
 "Report": page_report, "Users": page_users}[page]()
