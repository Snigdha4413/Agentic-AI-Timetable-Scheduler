"""The live link to the workbooks the college keeps online.

The timetable committee's workbooks are .xlsx files in Google Drive that many
people edit in the browser. Apps Script does not run inside an .xlsx file, so
a script on the sheet (sheet_script.gs) can only be used if the master is ever
converted to a native Google Sheet. This module works with the files as they
are: it downloads each linked workbook, compares it cell by cell with what it
saw last time, and handles only what changed.

  CR and lab workbook   every changed cell goes through sync.process_inbox, the
                        same rules as before: bookings are added or removed,
                        and an edit that clashes is rejected and listed.
  Load and faculty      a change is flagged for review. An admin previews what
                        it would do and applies it (versions.stage_update).

The college's own files are only ever READ. The app's timetable is written to
a separate copy (mirror.py).

Access, first one that is set wins:
  GOOGLE_SERVICE_ACCOUNT_JSON  a robot account the files are shared with
  GOOGLE_API_KEY               for files shared as "anyone with the link"
  nothing                      plain download, same requirement
"""
import hashlib
import io
import json
import os
import re
import threading
from datetime import datetime, timedelta

import requests
from sqlalchemy import delete, insert

import db
import importer
import real_import
import semester
import sync
from constants import DAYS

KINDS = {"cr": "Classrooms (CR)", "lab": "Labs", "load": "Load distribution", "faculty": "Individual faculty"}
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
GSHEET = "application/vnd.google-apps.spreadsheet"
API = "https://www.googleapis.com/drive/v3/files/"
MAX_BYTES = 40 * 1024 * 1024
BIG_CHANGE = 0.25          # more than this share of a workbook's cells emptied at once needs a person
EVERY_MINUTES = 10


class SheetError(Exception):
    """A problem worth showing to the admin as it is."""


def file_id(link):
    """The Drive id in a pasted link (or the id itself)."""
    link = (link or "").strip()
    m = re.search(r"/d/([\w-]{20,})", link) or re.search(r"[?&]id=([\w-]{20,})", link)
    if m:
        return m.group(1)
    if re.fullmatch(r"[\w-]{20,}", link):
        return link
    raise SheetError("That is not a Google Drive or Google Sheets link.")


# ---------------------------------------------------------------- download
def robot_email():
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    try:
        return json.loads(raw).get("client_email") if raw else None
    except ValueError:
        return None


def _session(write=False):
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw:
        return None
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
        scope = "https://www.googleapis.com/auth/drive" + ("" if write else ".readonly")
        return AuthorizedSession(service_account.Credentials.from_service_account_info(
            json.loads(raw), scopes=[scope]))
    except Exception as err:
        raise SheetError(f"GOOGLE_SERVICE_ACCOUNT_JSON could not be used ({type(err).__name__}). "
                         "Paste the whole JSON key file.")


def _explain(r):
    if r.status_code in (401, 403, 404):
        who = robot_email()
        return ("Google refused access to the file. " +
                (f"Ask its owner to share it with {who} as Viewer." if who else
                 "Ask its owner to share it as 'Anyone with the link: Viewer', or set up a service account "
                 "(see SETUP.md)."))
    return f"Google Drive answered with error {r.status_code}. Try again in a few minutes."


def _get(http, url, **kw):
    try:
        r = http.get(url, timeout=60, **kw)
    except requests.RequestException as err:
        raise SheetError(f"Google Drive could not be reached ({type(err).__name__}).")
    if r.status_code != 200:
        raise SheetError(_explain(r))
    return r


def fetch(fid, known_version=None):
    """-> dict(name, version, data); data is None when the file has not changed."""
    http, key = _session(), os.environ.get("GOOGLE_API_KEY")
    if http or key:
        params = {} if http else {"key": key}
        http = http or requests
        meta = _get(http, API + fid, params={**params, "supportsAllDrives": "true",
                                            "fields": "id,name,mimeType,modifiedTime,md5Checksum"}).json()
        version = meta.get("md5Checksum") or meta.get("modifiedTime") or ""
        name = meta.get("name", "").strip()
        if known_version and version == known_version:
            return dict(name=name, version=version, data=None)
        if meta.get("mimeType") == GSHEET:
            r = _get(http, API + fid + "/export", params={**params, "mimeType": XLSX})
        else:
            r = _get(http, API + fid, params={**params, "alt": "media", "supportsAllDrives": "true"})
        data = r.content
    else:
        r = _get(requests, f"https://docs.google.com/spreadsheets/d/{fid}/export", params={"format": "xlsx"})
        data = r.content
        m = re.search(r"filename\*=UTF-8''([^;]+)", r.headers.get("Content-Disposition", ""))
        name = requests.utils.unquote(m.group(1)).strip() if m else ""
        version = hashlib.md5(data).hexdigest()
    if len(data) > MAX_BYTES:
        raise SheetError("The file is larger than 40 MB, so it was not read.")
    if data[:2] != b"PK":                                    # a sign-in page instead of a workbook
        raise SheetError("Google sent a web page instead of the workbook: the file is not shared with the app.")
    return dict(name=name, version=version, data=None if version == known_version else data)


# ---------------------------------------------------------------- links
def links(engine):
    return db.q(engine, "select kind, file_id, name, checked_at, changed_at, status, note from sheet_links order by kind")


def _grid_text(grid):
    return json.dumps({"|".join(map(str, k)): v for k, v in grid.items()})


def _grid_of(text):
    out = {}
    for k, v in json.loads(text or "{}").items():
        room, day, hour = k.rsplit("|", 2)
        out[room, day, int(hour)] = v
    return out


def _parse(kind, data, engine):
    year = semester.calendar_year(semester.get(engine))
    parse = importer.parse_classrooms if kind == "cr" else importer.parse_labs
    res = parse(io.BytesIO(data), year)
    if not res.rooms:
        raise SheetError("No rooms were found in the workbook. Were its tabs renamed?")
    return res


def link(engine, url, user, take_bookings=True):
    """Link a workbook. Which of the four it is comes from its tabs. Its cells become the starting
    point; future dated bookings already in it are brought in. -> (kind, message)."""
    fid = file_id(url)
    got = fetch(fid)
    kind = real_import.identify(io.BytesIO(got["data"]))
    if kind is None:
        raise SheetError("This is not one of the four workbooks (load, faculty, CR or lab).")
    grid, note, n = None, "Linked.", 0
    if kind in ("cr", "lab"):
        res = _parse(kind, got["data"], engine)
        grid = _grid_text(res.grid)
        _update_rooms(engine, res)
        running = db.q(engine, "select count(*) as n from placements where source in ('generated', 'manual')")[0]["n"]
        if not running:                                      # no timetable from the app yet: the sheet IS the timetable
            c = importer.load_into_db(engine, res, user)
            n = c["dated"]
        elif take_bookings:                                  # the app's timetable rules; take only the bookings
            seen = set()
            today = db.today()
            for d in res.dated:
                k = (d["room"], d["hour"], d["text"])
                if d["date"] >= today and k not in seen:
                    seen.add(k)
                    sync.add_edit(engine, KINDS[kind], d["room"], DAYS[d["date"].weekday()], d["hour"], None,
                                  d["text"], "college sheet")
            c = sync.process_inbox(engine)
            n = c["applied"]
        note = f"Linked: {len(res.rooms)} rooms, {len(res.grid)} filled cells, {n} dated booking hour(s) brought in."
    now = db.now()
    with engine.begin() as c:
        c.execute(delete(db.sheet_links).where(db.sheet_links.c.kind == kind))
        c.execute(insert(db.sheet_links).values(kind=kind, file_id=fid, name=got["name"][:200] or KINDS[kind],
                                                version=got["version"], checked_at=now, changed_at=now,
                                                status="ok", note=note, grid=grid, content=got["data"]))
    db.log(engine, user, "link sheet", f"{kind}: {got['name']}")
    return kind, note


def unlink(engine, kind, user):
    db.run(engine, "delete from sheet_links where kind=:k", k=kind)
    db.log(engine, user, "unlink sheet", kind)


def _update_rooms(engine, res):
    """New rooms are added; a changed capacity is taken over. Nothing is ever removed."""
    have = {r["name"]: r for r in db.q(engine, "select id, name, capacity from rooms")}
    notes = []
    with engine.begin() as c:
        for r in res.rooms:
            old = have.get(r["name"])
            if old is None:
                c.execute(insert(db.rooms).values(**r))
                if have:
                    notes.append(f"new room {r['name']}")
            elif r["capacity"] and r["capacity"] != old["capacity"]:
                c.execute(db.rooms.update().where(db.rooms.c.id == old["id"]).values(capacity=r["capacity"]))
                notes.append(f"{r['name']} seats {old['capacity']} to {r['capacity']}")
    return notes


# ---------------------------------------------------------------- what changed
def changes(old, new):
    """Cells that differ: [(room, day, hour, old text, new text)]. Cleared cells come first, so a booking
    that was moved from one cell to another frees its room before it is booked again."""
    out = [(*k, old.get(k), new.get(k)) for k in set(old) | set(new) if old.get(k) != new.get(k)]
    return sorted(out, key=lambda x: (x[4] is not None, x[0], DAYS.index(x[1]), x[2]))


def looks_wrong(old, new, rooms_old=None):
    """A sentence when a change looks like an accident (a tab deleted, a grid cleared), else None."""
    if len(old) < 40:
        return None
    gone = sum(1 for k in old if k not in new)
    if gone > BIG_CHANGE * len(old):
        return f"{gone} of {len(old)} filled cells are now empty"
    lost = {k[0] for k in old} - {k[0] for k in new}
    if len(lost) > 3:
        return f"{len(lost)} rooms have no entries any more ({', '.join(sorted(lost)[:4])}...)"
    return None


def check(engine, kind, force=False, accept=False, user="sync"):
    """Look at one linked workbook now. `accept`: apply a change that was held back as suspicious.
    -> dict(kind, status, note, applied, rejected)."""
    row = db.q(engine, "select * from sheet_links where kind=:k", k=kind)
    if not row:
        raise SheetError("That workbook is not linked.")
    row = row[0]
    out = dict(kind=kind, status="ok", note="No change.", applied=0, rejected=0)
    upd = dict(checked_at=db.now())
    try:
        got = fetch(row["file_id"], None if (accept or force) else row["version"])
        if got["data"] is None:
            if row["status"] == "review":
                return dict(out, status="review", note=row["note"])
        elif kind in ("cr", "lab"):
            res = _parse(kind, got["data"], engine)
            old, new = _grid_of(row["grid"]), res.grid
            odd = None if accept else looks_wrong(old, new)
            if odd:
                out.update(status="review", note=f"Held back: {odd}. If that is right, press 'Apply anyway'. "
                                                 "If not, undo it in the sheet (File > Version history).")
            else:
                notes = _update_rooms(engine, res)
                diff = changes(old, new)
                year = semester.calendar_year(semester.get(engine))
                for room, day, hour, a, b in diff:
                    if a and b and _replaces(engine, room, day, hour, a, b, year):
                        sync.add_edit(engine, KINDS[kind], room, day, hour, a, None, "college sheet")   # free it first
                        a = None
                    sync.add_edit(engine, KINDS[kind], room, day, hour, a, b, "college sheet")
                done = sync.process_inbox(engine)
                out.update(applied=done["applied"], rejected=done["rejected"])
                if diff or notes:
                    out["note"] = (f"{len(diff)} cell(s) changed: {done['applied']} applied, {done['rejected']} "
                                   "rejected." + (" " + "; ".join(notes[:5]) + "." if notes else ""))
                    upd["changed_at"] = db.now()
                upd["grid"] = _grid_text(new)
        else:
            if real_import.identify(io.BytesIO(got["data"])) != kind:
                raise SheetError("The file is no longer the workbook it was. Were its tabs renamed?")
            if got["version"] != row["version"]:
                out.update(status="review", note="The workbook changed. Preview the update to see what it does.")
                upd["changed_at"] = db.now()
            elif row["status"] == "review":
                out.update(status="review", note=row["note"])
        if got["data"] is not None and out["status"] == "ok" or kind in ("load", "faculty") and got["data"]:
            upd.update(version=got["version"], content=got["data"], name=got["name"][:200] or row["name"])
        if got["data"] is None and row["status"] == "error":
            out["note"] = "Reachable again. No change."
    except SheetError as err:
        out.update(status="error", note=str(err))
    except Exception as err:                                 # an unreadable workbook must not stop the others
        out.update(status="error", note=f"The workbook could not be read ({type(err).__name__}: {err}).")
    upd.update(status=out["status"], note=out["note"])
    with engine.begin() as c:
        c.execute(db.sheet_links.update().where(db.sheet_links.c.kind == kind).values(**upd))
    if out["applied"] or out["rejected"] or out["status"] == "error":
        db.log(engine, user, "check sheet", f"{kind}: {out['note']}")
    return out


def _replaces(engine, room, day, hour, a, b, year):
    """Must the old entry be taken out before the new one goes in? Yes when a booking is involved."""
    if importer.classify_cell(a, year, day)[0] == "dated":
        return True
    if importer.classify_cell(b, year, day)[0] != "dated":
        return False
    here = db.q(engine, "select p.source from placements p join rooms r on r.id = p.room_id "
                        "where r.name=:r and p.day=:d and p.hour=:h", r=room, d=day, h=hour)
    return bool(here) and here[0]["source"] in ("sheet", "unresolved")


def claim(engine, kind, minutes=EVERY_MINUTES):
    """True for exactly one caller per interval, however many people have the app open."""
    now = db.now()
    with engine.begin() as c:
        t = db.sheet_links
        return c.execute(t.update().where(t.c.kind == kind, (t.c.checked_at.is_(None))
                                          | (t.c.checked_at < now - timedelta(minutes=minutes)))
                         .values(checked_at=now)).rowcount == 1


def check_all(engine, minutes=0, user="sync"):
    """Check every linked workbook that was not checked in the last `minutes`."""
    return [check(engine, x["kind"], user=user) for x in links(engine) if claim(engine, x["kind"], minutes)]


def check_in_background(engine):
    """Called when someone opens the app: refresh the links without making the page wait."""
    def work():
        try:
            check_all(engine, EVERY_MINUTES, "app")
        except Exception:
            pass
    if links(engine):
        threading.Thread(target=work, daemon=True).start()


def planning_files(engine):
    """The latest contents of the four workbooks, and which are missing."""
    got = {r["kind"]: r["content"] for r in db.q(engine, "select kind, content from sheet_links")}
    return {k: bytes(v) for k, v in got.items() if v}, [KINDS[k] for k in KINDS if not got.get(k)]


def reviewed(engine):
    """The admin applied an update: the load and faculty workbooks are now up to date."""
    db.run(engine, "update sheet_links set status='ok', note='Up to date with the timetable.' "
                   "where kind in ('load', 'faculty')")
