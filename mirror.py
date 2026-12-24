"""The timetable in the college's own Excel layout.

Takes the committee's CR or lab workbook as the pattern (its tabs, colours,
room headings), empties the class grid and fills it from the database: weekly
classes, open electives and upcoming dated bookings. People who are used to
the sheets keep the view they know, but it can no longer disagree with the
app.

`fill` returns the workbook for download. `upload` puts it over a separate
Drive file that the committee created for this ("Timetable LIVE"). It refuses
to touch a workbook the app reads from.
"""
import io
import re
import warnings
from collections import defaultdict
from datetime import date

import openpyxl
from openpyxl.styles import Alignment

import db
import importer
import livesheets


def _text(engine):
    """(room, day, hour) -> what its cell should say."""
    out = {}
    for r in db.q(engine, """select r.name as room, p.day, p.hour, p.label, p.subject, p.source, g.code, t.name as teacher
                             from placements p join rooms r on r.id = p.room_id
                             left join class_groups g on g.id = p.group_id
                             left join teachers t on t.id = p.teacher_id"""):
        out[r["room"], r["day"], r["hour"]] = (
            f"{r['code']}\n{r['subject']}\n{r['teacher'] or ''}".strip() if r["code"] else r["label"] or "")
    dated = defaultdict(list)
    for b in db.q(engine, "select r.name as room, b.date, b.hour, b.purpose, b.department from bookings b "
                          "join rooms r on r.id = b.room_id order by b.date"):
        d = b["date"] if isinstance(b["date"], date) else date.fromisoformat(str(b["date"])[:10])
        if d >= db.today():
            dated[b["room"], importer.DAYS[d.weekday()], b["hour"]].append((d, b))
    for k, bs in dated.items():
        if k not in out:
            d, b = bs[0]
            more = f" (+{len(bs) - 1} more)" if len(bs) > 1 else ""
            out[k] = f"Booked on {d:%d.%m.%Y} for {b['purpose']}{more}"
    return out


def fill(engine, kind, pattern):
    """pattern: bytes of the CR or lab workbook. -> (xlsx bytes, cells written, entries with no cell)."""
    res = (importer.parse_classrooms if kind == "cr" else importer.parse_labs)(io.BytesIO(pattern))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(io.BytesIO(pattern))
    where = {k: v for k, v in res.cells.items() if v}
    by_tab = defaultdict(set)
    for tab, r, c in where.values():
        by_tab[tab].add((r, c))
    for tab, cells in by_tab.items():                        # merged class cells would hide half the entries
        ws = wb[tab]
        for rng in list(ws.merged_cells.ranges):
            if (rng.min_row, rng.min_col) in cells or (rng.max_row, rng.max_col) in cells:
                ws.unmerge_cells(str(rng))
        for r, c in cells:
            cell = ws.cell(r, c)
            cell.value, cell.comment = None, None
    text = _text(engine)
    rooms = {r["name"] for r in res.rooms}
    n, missing = 0, []
    for k, t in text.items():
        if k in where:
            tab, r, c = where[k]
            cell = wb[tab].cell(r, c)
            cell.value = ("'" + t) if re.match(r"[=+@-]", t) else t      # never a formula
            cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
            n += 1
        elif k[0] in rooms:
            missing.append(k)                                # e.g. a Sunday class: the sheet has no Sunday tab
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), n, missing


def upload(engine, link, data):
    """Overwrite the committee's separate 'Timetable LIVE' file."""
    fid = livesheets.file_id(link)
    if fid in {x["file_id"] for x in livesheets.links(engine)}:
        raise livesheets.SheetError("That file is one of the college's own workbooks, which the app never writes "
                                    "to. Create a separate file for the live copy.")
    http = livesheets._session(write=True)
    if http is None:
        raise livesheets.SheetError("Writing to Drive needs the service account (GOOGLE_SERVICE_ACCOUNT_JSON).")
    r = http.patch("https://www.googleapis.com/upload/drive/v3/files/" + fid,
                   params={"uploadType": "media", "supportsAllDrives": "true"}, data=data,
                   headers={"Content-Type": livesheets.XLSX}, timeout=120)
    if r.status_code != 200:
        raise livesheets.SheetError(f"The live copy could not be written (error {r.status_code}). Share it with "
                                    f"{livesheets.robot_email()} as Editor.")


def refresh(engine):
    """Write both live copies, if they are set up. -> list of messages."""
    out = []
    got, _ = livesheets.planning_files(engine)
    for kind in ("cr", "lab"):
        link = db.get_setting(engine, f"mirror_{kind}")
        if not link:
            continue
        try:
            if kind not in got:
                raise livesheets.SheetError("link the college's workbook first; it is used as the pattern.")
            data, n, _missing = fill(engine, kind, got[kind])
            upload(engine, link, data)
            out.append(f"{livesheets.KINDS[kind]}: {n} cells written.")
        except livesheets.SheetError as err:
            out.append(f"{livesheets.KINDS[kind]}: {err}")
    return out
