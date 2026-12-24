"""Reads the committee's four real workbooks and turns them into the app's
inputs, replacing whatever classes, teachers and teaching load were there.

  CR sheet       classrooms; row 1 of each day tab says who the room is for
                 ("B.Tech Comp Sem-4,6 Div-B", "MBA Tech 4th Year", "BTech FY")
  Lab sheet      labs, one block per lab; the block title names the department
  Faculty sheet  one tab per department, one weekly grid per faculty member.
                 Being on this sheet is what makes someone CORE faculty.
                 Two grids on the DATA SCIENCE tab are the BD lab and the AI
                 lab, which only Data Science classes may use.
  Load sheet     one tab per department: every course of every class with its
                 theory, practical and tutorial hours, and who teaches it.
                 The 'OE 3 & 4' tab fixes the open electives' days, hours and rooms.

Rules this file sets up (the solver enforces them):
  * every teacher named in these sheets is full-time: Monday to Friday,
    8 AM to 6 PM (narrower if their faculty-grid title says so, e.g.
    "(9 am to 4 pm)");
  * visiting faculty are NOT in these sheets. They are given separately as
    a list of teacher and course (as in the legend under a printed
    timetable); see `apply_visiting`. They teach only on Saturday (Sunday
    only when needed);
  * a class may use only the classrooms allocated to it, and only its own
    department's labs or the labs of the department that teaches the course;
  * only years 1 and 2 must get a lunch break (setting lunch_years = 2).

Filled class cells in the CR, lab and faculty grids are NOT imported: the
timetable is built fresh from the load sheet.
"""
import difflib
import math
import re
import warnings
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import openpyxl
from sqlalchemy import bindparam, delete, insert, select

import db
import importer
from constants import DAYS, TT_HOURS

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri"]
WEEKEND = ["Sat", "Sun"]
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8,
         "IX": 9, "X": 10, "XI": 11, "XII": 12}
DEFAULT_SIZE = 60
DEFAULT_SPECIAL_LAB_SIZE = 30
# ---------------------------------------------------------- gap filling
# Fixes for gaps in the committee's sheets. Set any of these to False to
# import the sheets exactly as they are.
FIXES = {
    "sizes_from_similar_classes": True,   # no student count -> same programme in another
                                          # semester, else the department's median
    "copy_empty_semesters": True,         # a semester with no courses -> the course list of a
                                          # sister semester, teachers left TBA
    "pool_tba_teachers": True,            # blank faculty -> shared "TBA · <Dept> n" teachers
    "skip_online_courses": True,          # Coursera / NPTEL / SWAYAM / MOOC rows need no room or slot
    "split_doubled_elective_teachers": True,  # one teacher named for two options of one elective
                                          # (they run at the same hour) -> the 2nd option gets TBA
}
ONLINE = re.compile(r"\b(coursera|nptel|swayam|mooc)\b", re.I)
POOL_MAX_HOURS = 18                       # weekly hours per pooled TBA teacher
TEACHER_MAX_DAILY = 6                     # a teacher teaches at most this many hours a day
TEACHER_MAX_RUN = 4                       # ... and at most this many hours back to back
TBA_DAYS = "mon_sat"                      # teachers not yet named: any | mon_sat | weekdays
LAB_BATCH = 35              # an elective's practical is split into batches of at most this many
SEAT_TOLERANCE = 10         # %: the CR sheet itself puts 65 students in a 60-seat room

# load-sheet tab -> department name used in the app
TAB_DEPT = {"ai": "AI", "data science": "Data Science", "civil": "Civil", "computers": "Computer",
            "mca": "MCA", "csbs": "CSBS", "csds+csds 311": "CSDS", "extc": "EXTC",
            "mechanical": "Mechanical", "mechatronics": "Mechatronics", "cscs": "CSCS",
            "information technology": "IT", "diploma": "Diploma",
            "fy b.tech & mba.tech": "First Year"}
SKIP_TABS = {"general instruction", "oe 3 & 4", "sheet7"}

# "Department to which services requested", lab owner labels and faculty tabs -> department.
# Order matters: the first pattern that matches wins.
SERVICE_WORDS = [
    (r"PHYSICS", "Physics"), (r"MATH|\bBSM\b", "Maths"), (r"BIOLOGY", "Biology"),
    (r"CHEMISTRY", "Chemistry"), (r"ENGLISH|\bBSE\b|COMM(?:UNICATION)?\s*SKILL", "Communication Skills"),
    (r"DIPLOMA", "Diploma"),
    (r"CSBS", "CSBS"), (r"CSCS|CYBER", "CSCS"), (r"CSDS|CSEDS", "CSDS"),
    (r"MECHATRONICS|\bMET\b|\bMX", "Mechatronics"), (r"MECH|\bMEC\b", "Mechanical"),
    (r"EXTC|\bEXT\b|ELECTRONICS|\bBEE\b|ELECTRICAL", "EXTC"), (r"CIVIL|\bCIV\b", "Civil"),
    (r"DATA SCIENCE|\bDS\b", "Data Science"), (r"\bAIN?\b|ARTIFICIAL", "AI"),
    (r"\bITS?\b|INFORMATION TECH", "IT"), (r"\bMCA\b", "MCA"),
    (r"TECH(NOLOGY)? ?MGMT|TECHNOLOGY MANAGEMENT|\bTMC?\b|MANAGEMENT", "Technology Management"),
    (r"FIRST YEAR|\bFY\b", "First Year"),
    (r"COMP|\bCSE\b|\bCE\b", "Computer")]

PLACEHOLDER = re.compile(r"^(?:jrf|pending|tba|tbd|vf|na|n/a|-+|x|new faculty|nf|"
                         r"faculty|visiting|visiting faculty)?$|allocated|industry|not opted|"
                         r"not offered|siemens|to be (?:decided|announced)|as per", re.I)
TITLES = re.compile(r"\b(?:dr|prof|professor|mrs|ms|mr|miss|visiting|visting|vf|jrf|research|"
                    r"fellow|faculty)\b\.?", re.I)


def dept_of(text):
    up = re.sub(r"\s+", " ", str(text or "")).upper()
    for pat, name in SERVICE_WORDS:
        if re.search(pat, up):
            return name
    return None


@dataclass
class RealData:
    rooms: list = field(default_factory=list)          # dicts as importer makes them
    room_depts: dict = field(default_factory=dict)     # room name -> {department}
    groups: list = field(default_factory=list)         # code, dept, programme, year, size, parent, ...
    group_rooms: list = field(default_factory=list)    # (group code, room name, level home|allowed)
    teachers: dict = field(default_factory=dict)       # name -> dept, kind, off (set of (day, hour)), note
    load: list = field(default_factory=list)           # group, subject, teacher, hours, kind, block, students, service
    members: list = field(default_factory=list)        # (load index, group code) for blocks
    reserved: list = field(default_factory=list)       # group code, day, hour, label
    fixed: list = field(default_factory=list)          # room, day, hour, teacher, label (open electives)
    notes: dict = field(default_factory=lambda: defaultdict(list))   # topic -> lines

    def note(self, topic, text):
        if text not in self.notes[topic]:
            self.notes[topic].append(text)


def _open(path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return openpyxl.load_workbook(path, data_only=True)


def _s(v):
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def _num(v):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


# ===================================================================== rooms
PROG_PATTERNS = [(r"MBA\s*\.?\s*TECH", "M"), (r"\bM\.?\s*TECH", "MT"), (r"\bBTI\b|INTEGRATED", "BTI"),
                 (r"\bB\.?\s*TECH", "B"), (r"\bMCA\b|MASTER OF COMPUTER", "MCA"), (r"DIPLOMA", "D")]
SPEC_PATTERNS = [(r"CSE?DS|CSEDS", "CSDS"), (r"CSBS", "CSBS"), (r"CSCS|CYBER", "CSCS"), (r"CIVIL|\bCI\b", "CI"),
                 (r"EXTC", "EXTC"), (r"MXTC|MECHATRONICS|\bMX\b", "MX"), (r"\bME\b|MECHANICAL", "ME"),
                 (r"\bIT\b|INFORMATION TECH", "IT"), (r"\bDS\b|DATA SCIENCE", "DS"),
                 (r"\bAI\b|ARTIFICIAL", "AI"), (r"\bCOMP|\bCE\b|COMPUTER", "CS")]


def _progs(text):
    up, out = text.upper(), set()
    for pat, code in PROG_PATTERNS:
        if re.search(pat, up):
            out.add(code)
            up = re.sub(pat, " ", up)
    return out


def _specs(text):
    up = text.upper()
    for pat, _ in PROG_PATTERNS:
        up = re.sub(pat, " ", up)
    out = set()
    for pat, code in SPEC_PATTERNS:
        if re.search(pat, up):
            out.add(code)
            up = re.sub(pat, " ", up)
    return out


def _years(text):
    up = text.upper()
    if re.search(r"\bFY\b|FIRST YEAR", up):
        return {1}
    m = re.search(r"SEM[\s\-]*([\d,\s]+)", up)
    if m:
        return {(int(x) + 1) // 2 for x in re.findall(r"\d+", m.group(1))}
    ys = {int(x) for x in re.findall(r"(\d)\s*(?:ST|ND|RD|TH)\b", up)}
    return ys or None


def room_clauses(label):
    """'MCA , MBA Tech 2nd year &3rd year CE Sem-4,6, Div-E' ->
    [{progs:{MCA}}, {progs:{M}, specs:{CS}, years:{2,3}, divs:{E}}]"""
    label = _s(label).strip('"')
    if not label:
        return []
    parts = re.split(r",\s*(?=(?:MBA|MCA|BTI|B\.?\s*TECH|M\.?\s*TECH|DIPLOMA))", label, flags=re.I)
    out = []
    for part in parts:
        c = dict(progs=_progs(part) or None, specs=_specs(part) or None, years=_years(part),
                 divs={x.upper() for x in re.findall(r"DIV[\s\-]*([A-Z])\b", part, re.I)} or None)
        if c["progs"] == {"MCA"}:
            c["specs"] = None
        out.append(c)
    return out


def _clause_match(c, g, use_years=True, use_prog=True):
    if use_prog and c["progs"] and g["prog"] not in c["progs"]:
        return False
    if c["specs"] and g["spec"] not in c["specs"]:
        return False
    if use_years and c["years"] and g["year"] not in c["years"]:
        return False
    return True


def match_rooms(g, clauses_by_room):
    """-> (allowed room names, home room names) for a division.
    Rooms labelled for this programme, specialisation and year; when the
    label names years, a year-specific room beats a general one (so first
    years sit in the FY rooms). Division-labelled rooms are the 'home'."""
    tiers = []
    for use_years, use_prog in ((True, True), (False, True), (False, False)):
        hits = {}
        for room, clauses in clauses_by_room.items():
            for c in clauses:
                if _clause_match(c, g, use_years, use_prog):
                    hits.setdefault(room, []).append(c)
        if hits:
            tiers.append(hits)
            break
    if not tiers:
        return set(), set()
    hits = tiers[0]
    specific = {r for r, cs in hits.items() if any(c["years"] for c in cs)}
    allowed = specific or set(hits)
    home = {r for r in allowed if any(c["divs"] and g["div"] and g["div"].upper() in c["divs"]
                                      for c in hits[r])}
    return allowed, home


def read_rooms(cr_path, lab_path, data, lab_again=None):
    cr = importer.parse_classrooms(cr_path)
    labs = importer.parse_labs(lab_path)
    for n in cr.notes + labs.notes:
        if "SUNDAY" not in n:
            data.note("Rooms", n)
    data.rooms = [dict(r) for r in cr.rooms] + [dict(r) for r in labs.rooms]
    summary = _lab_summary(lab_again if lab_again is not None else lab_path)
    for r in labs.rooms:
        label = r["owner_label"] or ""
        depts = set()
        for piece in re.split(r"/|,|\band\b", label):
            d = dept_of(piece)
            if d:
                depts.add(d)
        if re.search(r"FIRST YEAR", label, re.I):
            depts.add("First Year")
        name_dept = dept_of(r["lab_type"]) if r["lab_type"] not in ("COMPUTER", "GENERAL") else None
        if name_dept and not depts:
            depts.add(name_dept)
        for piece in re.split(r"/|,", summary.get(r["name"], "")):  # the summary tab lists owners too
            d = dept_of(piece)
            if d:
                depts.add(d)
        if re.search(r"RESERVED FOR PLACEMENT", label, re.I):
            depts = set()
        data.room_depts[r["name"]] = depts
        if not depts:
            data.note("Rooms", f"Lab {r['name']} has no department on the sheet, so classes use it "
                               "only when you approve it as a borrowed room.")
    for name, cap in (("BD Lab", DEFAULT_SPECIAL_LAB_SIZE), ("AI Lab (DS)", DEFAULT_SPECIAL_LAB_SIZE)):
        data.rooms.append(dict(name=name, kind="lab", room_type="LAB", capacity=cap, floor=None,
                               owner_label="Data Science only (from the Individual Faculty sheet)",
                               lab_type="COMPUTER"))
        data.room_depts[name] = {"Data Science"}
    data.note("Rooms", f"BD Lab and AI Lab (DS) were added as Data Science labs with a capacity of "
                       f"{DEFAULT_SPECIAL_LAB_SIZE}; no capacity is written for them. Change it under "
                       "Data if it is different.")
    data._cr_clauses = {r["name"]: room_clauses(r["owner_label"]) for r in cr.rooms}
    for r in cr.rooms:
        depts = set()
        for c in data._cr_clauses[r["name"]]:
            for sp in c["specs"] or ():
                depts.add({"CS": "Computer", "CSDS": "CSDS", "CSBS": "CSBS", "CSCS": "CSCS", "CI": "Civil",
                           "EXTC": "EXTC", "MX": "Mechatronics", "ME": "Mechanical", "IT": "IT",
                           "DS": "Data Science", "AI": "AI"}[sp])
            if c["progs"] == {"MCA"}:
                depts.add("MCA")
            if c["progs"] and "D" in c["progs"]:
                depts.add("Diploma")
            if c["years"] == {1} and c["progs"] and c["progs"] & {"B", "M"}:
                depts.add("First Year")
            if not c["specs"] and c["progs"] == {"M"}:
                depts.add("Technology Management")
        data.room_depts[r["name"]] = depts


def _lab_summary(path):
    """'Labs summary' tab: lab name / new name -> department column."""
    out = {}
    try:
        wb = _open(path)
    except Exception:
        return out
    if "Labs summary" not in wb.sheetnames:
        return out
    ws = wb["Labs summary"]
    for row in ws.iter_rows(values_only=True):
        cells = [_s(v) for v in row]
        for i, v in enumerate(cells):
            if re.match(r"E\.?\s*C[LC]\s*\d{3}", v, re.I) and i >= 1:
                m = re.search(r"(C[LC])\s*\.?\s*(\d{3})", v, re.I)
                out[f"E.{m.group(1).upper()}.{m.group(2)}"] = cells[i - 1]
    return out


# ================================================================== faculty
def clean_name(raw):
    """'APH- Dr. Ajay Phirke' -> 'Ajay Phirke'; 'Prof. Mahesh Naik (MNA) (9 am to 6pm)' -> 'Mahesh Naik'."""
    s = _s(raw)
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\(.*$", " ", s)
    s = re.sub(r"^\s*[A-Z]{2,5}\s*[:\-]\s*", " ", s)            # "APH- ", "VSN: "
    s = re.sub(r"\s*[-:]\s*[A-Z]{2,5}\s*$", " ", s)              # " - VGO"
    s = re.sub(r"\d.*$", " ", s)                                  # times written after the name
    s = re.sub(r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b.*$", " ", s, flags=re.I)
    s = TITLES.sub(" ", s)
    s = re.sub(r"[^A-Za-z.' ]", " ", s)
    s = re.sub(r"\s*\.\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-'")
    return " ".join(w if not w.isupper() or len(w) <= 2 else w.title() for w in s.split())


def faculty_name(title):
    """Name in a faculty grid title. Handles a code outside and the name in
    brackets ('MST (Dr. Manish Tiwari)', 'SNG [Dr. Saraswathy Nagendran]'),
    a code before a colon ('MSA: MANOJ SANKHE'), a note after one
    ('KDU- Dr. Ketakee Durve : any day to be kept free ...') and a bare
    leading code ('UCH  Dr. Udayan Chakraborty')."""
    t = _s(title)
    outside = re.sub(r"\(.*?\)|\[.*?\]", " ", t)
    inside = re.findall(r"[\(\[]([^\)\]]*)[\)\]]", t)
    if re.fullmatch(r"\s*[A-Z]{2,5}\s*[-:]?\s*", outside) and inside:
        t = max(inside, key=len)
    parts = [x for x in re.split(r"\s:\s|:\s+|\s+:", t) if x.strip()]
    if len(parts) > 1:                                 # keep the part that reads like a name
        t = max(parts, key=lambda x: (bool(re.search(r"\b(?:dr|prof)\b", x, re.I)),
                                      len(re.findall(r"\b[A-Z][A-Za-z]+", clean_name(x)))))
    t = re.sub(r"^\s*[A-Z]{2,4}\s+(?=(?:Dr|Prof)\b)", " ", t)
    return clean_name(t)


def _tokens(name):
    return [t for t in re.sub(r"[^a-z ]", " ", name.lower()).split() if len(t) > 1]


def _sim(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def _parse_window(title):
    """Hours and days written in a faculty grid title, e.g. '(9 am to 4 pm)',
    'Tuesday, Thursday, Saturday 8 am to 1 pm', 'Thursday 2-6pm, Saturday 12-5 pm',
    '(MON-FRI 10-3)'. -> {day: set(hours)} or None when nothing usable is written."""
    t = title.lower()
    t = re.sub(r"(\d{1,2}):\s*(\d{2})?", r"\1", t)
    day_names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    tokens = re.findall(r"(mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*-\s*(mon|tue|wed|thu|fri|sat|sun)[a-z]*|"
                        r"(mon|tue|wed|thu|fri|sat|sun)[a-z]*|"
                        r"(\d{1,2})\s*(am|pm)?\s*(?:to|-)\s*(\d{1,2})\s*(am|pm)?", t)
    out, pending, found = {}, [], False
    any_days = any(d1 or d for d1, _, d, *_ in tokens)
    if not any_days and " and " not in t:              # '8 am to 3 pm (9 am to 4 pm)': the first range
        first = next((x for x in tokens if x[3]), None)
        tokens = [first] if first else []
    for d1, d2, d, h1, a1, h2, a2 in tokens:
        if d1:
            i, j = day_names.index(d1), day_names.index(d2)
            pending += day_names[i:j + 1]
        elif d:
            pending.append(d)
        elif h1:
            s, e = int(h1), int(h2)
            if a1 == "pm" and s < 12:
                s += 12
            elif not a1 and s < 7:
                s += 12
            if a2 == "pm" and e < 12:
                e += 12
            elif not a2 and e <= s % 12 and e < 12:
                e += 12
            elif not a2 and e < 7:
                e += 12
            if not (7 <= s < e <= 19):
                continue
            found = True
            days = [DAYS[day_names.index(x)] for x in (pending or day_names)]
            for day in days:
                out.setdefault(day, set()).update(range(s, e))
            pending = []
    if not found:
        return None
    return out


def read_faculty(path, data):
    """-> list of faculty dicts: name, dept, code, window, title, sheet."""
    wb = _open(path)
    out = []
    for ws in wb.worksheets:
        if ws.title.strip().lower() == "codes":
            continue
        for row in ws.iter_rows():
            for cell in row:
                if not (isinstance(cell.value, str) and cell.value.strip().lower() == "time"):
                    continue
                below = str(ws.cell(cell.row + 1, cell.column).value or "").lower()
                days_hdr = any(str(ws.cell(cell.row, cell.column + k).value or "").strip().lower()
                               .startswith(("mon", "tue")) for k in range(1, 4))
                if not days_hdr and not re.match(r"\s*\d", below):
                    continue
                title = ws.cell(cell.row - 1, cell.column).value if cell.row > 1 else None
                title = _s(title)
                if not title:
                    continue
                if ws.title.strip().upper() == "DATA SCIENCE" and re.search(r"\b(bd|ai)\s*$", title, re.I) \
                        and re.search(r"\bvf\b", title, re.I):
                    continue                                   # the BD lab and AI lab grids
                name = faculty_name(title)
                if len(_tokens(name)) == 0 or re.fullmatch(r"\s*[A-Z]{2,5}\s*", title):
                    data.note("Faculty sheet", f"Grid title '{title}' ({ws.title}) is not a name; skipped.")
                    continue
                code = re.search(r"\(([A-Za-z]{2,5})\)|^\s*([A-Z]{2,5})\s*[-:]|[-:]\s*([A-Z]{2,5})\s*$", title)
                out.append(dict(name=name, dept=dept_of(ws.title) or ws.title.title(), title=title,
                                sheet=ws.title, window=_parse_window(title),
                                code=next((g for g in (code.groups() if code else ()) if g), None)))
    return out


def match_faculty(raw, faculty, cache):
    """Load-sheet name -> faculty dict from the faculty sheet, or None."""
    key = clean_name(raw).lower()
    if key in cache:
        return cache[key]
    lt = _tokens(key)
    best, best_score = None, 0.0
    for f in faculty:
        ft = _tokens(f["name"])
        if not ft or not lt:
            continue
        if len(lt) == 1:                                       # "Dr. Ketakee", "Rizwana (JRF)"
            score = max(_sim(lt[0], t) for t in ft)
            score = score if score >= 0.85 else 0
        elif len(ft) == 1:                                     # sheet has only 'Diksha', 'Deepti'
            score = 0.85 if _sim(lt[0], ft[0]) >= 0.9 else 0
        else:
            last = max(_sim(lt[-1], t) for t in ft)
            first = max(_sim(lt[0], t) for t in ft)
            if lt[0][:1] and any(t.startswith(lt[0]) or lt[0].startswith(t) for t in ft):
                first = max(first, 0.95)
            if len(lt[0]) == 1:                                # an initial
                first = 1.0 if any(t[0] == lt[0] for t in ft) else 0
            score = (last + first) / 2 if last >= 0.8 and first >= 0.75 else 0
            if not score:                                      # "Snigdha Subhrasmita" vs reversed order
                pairs = sum(1 for a in lt if any(_sim(a, b) >= 0.85 for b in ft))
                score = 0.8 if pairs >= 2 else 0
        if score > best_score:
            best, best_score = f, score
    cache[key] = best
    return best


# ===================================================================== load
def _header(rows):
    for i, r in enumerate(rows[:15]):
        if any(_s(v).lower() == "name of course" for v in r):
            return i, [_s(v).lower() for v in r]
    return None, None


def _col(hdr, *starts, after=None):
    for i, h in enumerate(hdr):
        if after is not None and i <= after:
            continue
        if any(h.startswith(s) for s in starts):
            return i
    return None


def _prog_spec(programme):
    up = programme.upper()
    prog = next((c for pat, c in PROG_PATTERNS if re.search(pat, up)), "B")
    if prog == "D":
        spec = "CSE" if re.search(r"COMPUTER SCIENCE", up) else \
               "CE" if "COMPUTER" in up else "ME" if "MECH" in up else "IT" if "INFORMATION" in up else ""
        return prog, spec
    if prog == "MCA":
        return prog, ""
    specs = _specs(re.sub(r"\(.*?\)", " ", programme))
    order = ["CSDS", "CSBS", "CSCS", "AI", "DS", "IT", "EXTC", "MX", "ME", "CI", "CS"]
    spec = next((x for x in order if x in specs), "")
    return prog, spec


def _code(sem, prog, spec, div):
    base = f"{sem}{prog}" + (f" {spec}" if spec else "")
    return base + (f"-{div}" if div else "")


def read_load(path, data, faculty):
    wb = _open(path)
    cache = {}
    used_codes = set()
    oe_rows = defaultdict(set)                                 # "III" -> {group codes}
    for ws in wb.worksheets:
        tab = ws.title.strip().lower()
        if tab in SKIP_TABS:
            continue
        dept = TAB_DEPT.get(tab) or dept_of(ws.title) or ws.title.strip()
        rows = list(ws.iter_rows(values_only=True))
        hi, hdr = _header(rows)
        if hi is None:
            data.note("Load sheet", f"Tab '{ws.title}' has no 'Name of Course' header; skipped.")
            continue
        C = dict(sr=_col(hdr, "sr"), prog=_col(hdr, "program"), sem=_col(hdr, "semester"),
                 div=_col(hdr, "division"), size=_col(hdr, "no of students"),
                 course=_col(hdr, "name of course"), th=_col(hdr, "theory"), pra=_col(hdr, "pra"),
                 tut=_col(hdr, "tutorial"), service=_col(hdr, "department to which"),
                 fac=_col(hdr, "name of faculty theory", "name of faculty \ntheory"))
        C["batches"] = _col(hdr, "lab/tut batches", "no. of batches")
        bcols = [i for i, h in enumerate(hdr) if re.match(r"name of faculty batch \d", h)]
        blocks = _split_blocks(rows[hi + 1:], C)
        n_per_ps = defaultdict(int)
        for blk in blocks:
            n_per_ps[blk["prog"], blk["sem"]] += 1
        seq = defaultdict(int)
        for blk in blocks:
            prog, spec = _prog_spec(blk["prog"])
            sem = blk["sem"]
            div = blk["div"]
            seq[blk["prog"], sem] += 1
            if not div and n_per_ps[blk["prog"], sem] > 1:
                div = str(seq[blk["prog"], sem])
                data.note("Divisions", f"{blk['prog']} sem {sem}: a block on tab '{ws.title}' has no "
                                       f"division letter; it was called division {div}.")
            code = _code(sem, prog, spec, div)
            while code in used_codes:
                code += "'"
            used_codes.add(code)
            size = blk["size"]
            if not size:
                size = DEFAULT_SIZE
                data.note("Class sizes", f"{code} ({ws.title}): no student count on the sheet; "
                                         f"{DEFAULT_SIZE} was used.")
            year = (sem + 1) // 2
            g = dict(code=code, dept=dept, programme=blk["prog"], prog=prog, spec=spec, sem=sem,
                     year=year, div=div, size=size, parent=None, tab=ws.title,
                     size_known=bool(blk["size"]), raw=blk.get("raw", ""))
            data.groups.append(g)
            _add_courses(data, g, blk, C, bcols, faculty, cache, oe_rows)
    data._oe_rows = oe_rows


def _prog_name(prog):
    """'Master of Computer Applications (MCA)' -> 'Master of Computer Applications';
    'B. Tech CSDS 311' -> 'B. Tech CSDS'; 'B. Tech Computer Engineering(2 Div)' -> '... Engineering'."""
    return re.sub(r"\s+", " ", re.sub(r"\(.*?\)|\s+\d+\s*$", " ", prog)).strip()


def _split_blocks(rows, C):
    """Consecutive rows of one class (programme + semester + division)."""
    blocks, cur = [], None
    for r in rows:
        get = lambda k: r[C[k]] if C.get(k) is not None and C[k] < len(r) else None
        prog, sem_raw = _s(get("prog")), _s(get("sem")).upper()
        course = _s(get("course"))
        if not any(v not in (None, "") for v in r):
            continue
        sem = ROMAN.get(sem_raw) or (int(_num(sem_raw)) if _num(sem_raw) else None)
        prog = _prog_name(prog)
        sr = _num(get("sr"))
        div = _s(get("div"))
        div = "" if div in ("1.0", "1", "-") else div.replace(".0", "")
        new = prog and sem and (cur is None or (prog, sem) != (cur["prog"], cur["sem"])
                                or sr == 1 or (div and cur["div"] and div != cur["div"]))
        if new:
            if not course and not _num(get("th")) and not _num(get("pra")):
                cur = None                                     # a note row such as "Project" heading
                if course or prog:
                    pass
            cur = dict(prog=prog, sem=sem, div=div, raw=_s(get("prog")),
                       size=int(_num(get("size")) or 0), rows=[])
            blocks.append(cur)
        if cur is None:
            continue
        if div and not cur["div"]:
            cur["div"] = div
        if not cur["size"] and _num(get("size")) and sr is not None and course \
                and "elective" not in course.lower():
            cur["size"] = int(_num(get("size")))
        cur["rows"].append(r)
    return [b for b in blocks if b["sem"]]


def _teacher(data, raw, faculty, cache, fallback_dept, placeholder_label):
    """-> teacher name in the app (creating the teacher if new)."""
    name = _s(raw)
    name = re.sub(r"\((?:lab|tut|theory|\d+\s*hrs?)\)|\(\d+\s*h.*?\)", " ", name, flags=re.I).strip()
    if not name or PLACEHOLDER.match(clean_name(name) or "") or not _tokens(clean_name(name)):
        t = f"TBA · {placeholder_label}"
        data.teachers.setdefault(t, dict(dept=fallback_dept, kind="tba", off=set(), note=""))
        return t
    f = match_faculty(name, faculty, cache)
    if f:
        t = f["name"]
        if t not in data.teachers:
            off, note = _core_off(f)
            data.teachers[t] = dict(dept=f["dept"], kind="core", off=off, note=note, title=f["title"])
        return t
    t = clean_name(name)
    if t not in data.teachers:                         # named in the load sheet: full-time too
        data.teachers[t] = dict(dept=fallback_dept, kind="core",
                                off={(d, h) for d in WEEKEND for h in TT_HOURS},
                                note="named in the load sheet (no faculty grid): Monday to Friday")
    return t


def _core_off(f):
    off = {(d, h) for d in WEEKEND for h in TT_HOURS}
    note = "Monday to Friday"
    w = f["window"]
    if w:
        days = [d for d in WEEKDAYS if d in w]
        explicit = len(w) < len(DAYS)
        dropped = [d for d in w if d in WEEKEND] if explicit else []
        for d in WEEKDAYS:
            for h in TT_HOURS:
                if d not in w or h not in w[d]:
                    off.add((d, h))
        hrs = sorted({h for d in days for h in w[d]})
        note = (f"{', '.join(days) if len(days) < 5 else 'Monday to Friday'}"
                + (f", {hrs[0]}:00 to {hrs[-1] + 1}:00" if hrs else "")
                + (f" (from the sheet: '{f['title']}')")
                + (f"; {', '.join(dropped)} dropped because core faculty do not work weekends" if dropped else ""))
        if not days:
            note = f"no weekday time could be read from '{f['title']}'; Monday to Friday used"
            off = {(d, h) for d in WEEKEND for h in TT_HOURS}
    return off, note


def _hours(v):
    n = _num(v)
    return int(round(n)) if n and n > 0 else 0


def _add_courses(data, g, blk, C, bcols, faculty, cache, oe_rows):
    get = lambda r, k: r[C[k]] if C.get(k) is not None and C[k] < len(r) else None
    elective = None                       # current elective heading and its options
    options = []

    def flush():
        nonlocal elective, options
        if elective and options:
            _add_elective(data, g, elective, options, C, bcols, faculty, cache)
        elif elective and not options:
            data.note("Electives", f"{g['code']}: '{elective}' lists no options with hours; not scheduled.")
        elective, options = None, []

    for r in blk["rows"]:
        course = _s(get(r, "course"))
        course = re.sub(r"^\d(?=[A-Z])", "", course)           # "1Department Elective I"
        th, pra, tut = _hours(get(r, "th")), _hours(get(r, "pra")), _hours(get(r, "tut"))
        sr = _num(get(r, "sr"))
        m = re.match(r"open elective\s*[-–]?\s*([ivx]+)", course, re.I)
        if m:
            flush()
            oe_rows[m.group(1).upper()].add(g["code"])
            continue
        if re.search(r"elective", course, re.I) and not (th or pra or tut):
            flush()
            elective = re.sub(r"\s*\(.*", "", course).strip() or "Elective"
            continue
        if elective and (th or pra or tut) and (
                not options or sr is None or not course
                or (th, pra) == (_hours(get(options[0], "th")), _hours(get(options[0], "pra")))):
            options.append(r)
            continue
        flush()
        if not (th or pra or tut):
            if course and not re.search(r"^project$", course, re.I):
                data.note("Not scheduled", f"{g['code']}: '{course}' has no theory, practical or "
                                           "tutorial hours.")
            continue
        if not course:
            course = "Unnamed course"
        _add_course(data, g, course, r, C, bcols, th, pra, tut, faculty, cache)
    flush()


def _batches(data, g, r, C, bcols):
    n = _num(r[C["batches"]]) if C.get("batches") is not None and C["batches"] < len(r) else None
    named = [i for i in bcols if i < len(r) and _s(r[i])]
    if n and 1 <= n <= 4:
        return int(n)
    return max(2, len(named)) if named else 2


def _batch_groups(data, g, n):
    """Lab batches of a division, created once: 4B DS-B1, 4B DS-B2."""
    kids = [x for x in data.groups if x["parent"] == g["code"]]
    if len(kids) >= n:
        return kids[:n]
    for k in range(len(kids) + 1, n + 1):
        kid = dict(g, code=f"{g['code']} B{k}", parent=g["code"], size=math.ceil(g["size"] / n))
        data.groups.append(kid)
        kids.append(kid)
    return kids


def _add_course(data, g, course, r, C, bcols, th, pra, tut, faculty, cache):
    if FIXES.get("skip_online_courses") and ONLINE.search(course):
        data.note("Online courses", f"{g['code']}: '{course}' is an online course; no room or "
                                    "timetable slot is given to it.")
        return
    service = dept_of(r[C["service"]]) if C.get("service") is not None and C["service"] < len(r) else None
    th_name = r[C["fac"]] if C.get("fac") is not None and C["fac"] < len(r) else None
    label = f"{g['code']} {course}"[:60]
    if th:
        t = _teacher(data, th_name, faculty, cache, service or g["dept"], label)
        data.load.append(dict(group=g["code"], subject=course, teacher=t, hours=th, kind="lecture",
                              service=service))
    if pra or tut:
        n = _batches(data, g, r, C, bcols)
        kids = _batch_groups(data, g, n)
        for k, kid in enumerate(kids):
            raw = r[bcols[k]] if k < len(bcols) and bcols[k] < len(r) and _s(r[bcols[k]]) else th_name
            t = _teacher(data, raw, faculty, cache, service or g["dept"], f"{label} batch {k + 1}")
            if pra:
                labs, rest = divmod(pra, 2)
                if labs:
                    data.load.append(dict(group=kid["code"], subject=course, teacher=t, hours=2 * labs,
                                          kind="lab", service=service))
                if rest:
                    data.load.append(dict(group=kid["code"], subject=course + " (practical)", teacher=t,
                                          hours=1, kind="lecture", service=service))
                    data.note("Odd practical hours", f"{g['code']} {course}: {pra} practical hours a week; "
                                                     "the odd hour is a 1-hour session in a classroom.")
            if tut:
                data.load.append(dict(group=kid["code"], subject=course + " (tutorial)", teacher=t,
                                      hours=tut, kind="lecture", service=service))


def _add_elective(data, g, heading, options, C, bcols, faculty, cache):
    """Options of one elective run at the same time, each with its own teacher
    and room. Theory and practical are separate blocks."""
    block = f"{g['code']} {heading}"
    n = len(options)
    rounds = [("lecture", 1)]
    for r in options:                                  # practical rounds: batch 1 of every option, then batch 2...
        size = _num(r[C["size"]]) if C.get("size") is not None and C["size"] < len(r) else None
        st = int(size) if size and size < g["size"] else math.ceil(g["size"] / n)
        if _hours(r[C["pra"]]) >= 2:
            for k in range(1, math.ceil(st / LAB_BATCH) + 1):
                if ("lab", k) not in rounds:
                    rounds.append(("lab", k))
    for kind, rnd in rounds:
        idx = []
        used = set()                                       # teachers already on an option of this hour
        for i, r in enumerate(options, 1):
            course = re.sub(r"^\d(?=[A-Z])", "", _s(r[C["course"]])) or f"{heading} option {i}"
            course = re.sub(r"\s*\(.*$", "", course).strip() or f"{heading} option {i}"
            th, pra = _hours(r[C["th"]]), _hours(r[C["pra"]])
            hours = th if kind == "lecture" else 2 * (pra // 2)
            if not hours:
                continue
            size = _num(r[C["size"]]) if C.get("size") is not None and C["size"] < len(r) else None
            students = int(size) if size and size < g["size"] else math.ceil(g["size"] / n)
            if kind == "lab":
                nb = math.ceil(students / LAB_BATCH)
                if rnd > nb:
                    continue
                students = math.ceil(students / nb)
            service = dept_of(r[C["service"]]) if C.get("service") is not None else None
            raw = r[C["fac"]] if C.get("fac") is not None and C["fac"] < len(r) else None
            if kind == "lab" and bcols:
                k = min(rnd, len(bcols)) - 1
                if bcols[k] < len(r) and _s(r[bcols[k]]):
                    raw = r[bcols[k]]
            t = _teacher(data, raw, faculty, cache, service or g["dept"],
                         f"{block} option {i}" + (f" lab {rnd}" if kind == "lab" else ""))
            if t in used and not t.startswith("TBA") and FIXES.get("split_doubled_elective_teachers"):
                data.note("Elective teacher clashes",
                          f"{g['code']} {heading}: {t} is named for two options ({course} too), but the "
                          "options run at the same hour. This option was given a TBA teacher; the HoD "
                          "should name a second teacher.")
                t = _teacher(data, None, faculty, cache, service or g["dept"],
                             f"{block} option {i}" + (f" lab {rnd}" if kind == "lab" else "") + " (2nd teacher)")
            used.add(t)
            data.load.append(dict(group=g["code"], subject=course + (f" (batch {rnd})" if kind == "lab" and rnd > 1 else ""),
                                  teacher=t, hours=hours, kind=kind,
                                  block=block + ((" lab" + (f" {rnd}" if rnd > 1 else "")) if kind == "lab" else ""),
                                  students=students, service=service))
            idx.append(len(data.load) - 1)
        hrs = {data.load[i]["hours"] for i in idx}
        if len(hrs) > 1:                                        # a block's options must share hours
            top = max(hrs)
            for i in idx:
                data.load[i]["hours"] = top
            data.note("Electives", f"{block}: options had different hours; all were set to {top}.")
        for i in idx:
            data.members.append((i, g["code"]))


# ========================================================= open electives
def read_open_electives(path, data):
    """'OE 3 & 4' tab: each OE group has fixed day columns ('MON (4-6)') and a
    room per course per day. Classes taking that OE are kept free then."""
    wb = _open(path)
    tab = next((n for n in wb.sheetnames if n.strip().lower().startswith("oe")), None)
    if not tab:
        return
    ws = wb[tab]
    rows = list(ws.iter_rows(values_only=True))
    room_names = {r["name"] for r in data.rooms}
    current, cols = None, {}
    for r in rows:
        cells = [_s(v) for v in r]
        joined = " ".join(cells)
        m = re.search(r"\bOE\s*[-–]?\s*(\d)\b", joined)
        if m and not any(c.lower() == "name of the module" for c in cells) and len([c for c in cells if c]) <= 3:
            current = {"3": "III", "4": "IV", "2": "II", "5": "V"}.get(m.group(1), m.group(1))
            continue
        if any(c.lower() == "name of the module" for c in cells):
            hdr = [c.lower() for c in cells]
            cols = dict(name=hdr.index("name of the module"), th=_col(hdr, "th"), pra=_col(hdr, "pra"),
                        fac=_col(hdr, "name of faculty"),
                        b1=_col(hdr, "name of faculty, lab- batch 1"), b2=_col(hdr, "name of faculty, lab- batch 2"))
            cols["days"] = []
            for i, h in enumerate(cells):
                dm = re.match(r"(MON|TUE|WED|THU|FRI|SAT)\w*\s*(.*)", h, re.I)
                if dm:
                    ranges = re.findall(r"(\d{1,2})\s*-\s*(\d{1,2})", dm.group(2))
                    ranges = [(int(a) + (12 if int(a) < 7 else 0), int(b) + (12 if int(b) < 8 else 0))
                              for a, b in ranges]
                    if ranges:
                        cols["days"].append((i, dm.group(1).title()[:3], ranges))
            for _, day, ranges in cols["days"]:
                lo, hi = min(a for a, _ in ranges), max(b for _, b in ranges)
                data._oe_windows = getattr(data, "_oe_windows", {})
                data._oe_windows.setdefault(current, set()).update((day, h) for h in range(lo, hi))
            continue
        if not cols or not current or not cells[cols["name"]]:
            continue
        name = cells[cols["name"]]
        pra = _hours(r[cols["pra"]]) if cols.get("pra") is not None else 0
        fac = cells[cols["fac"]] if cols.get("fac") is not None else ""
        lab_day = 0
        for i, day, ranges in cols["days"]:
            text = cells[i] if i < len(cells) else ""
            if not text:
                continue
            rooms = _oe_rooms(text, room_names)
            is_lab = any(n for n in rooms if n in room_names and not n.startswith("E.CR") and not n.startswith("E.TR"))
            lo, hi = (ranges[-1] if (is_lab and pra) else ranges[0])
            if is_lab and pra:
                lab_day += 1
                col = cols.get("b1" if lab_day == 1 else "b2")
                who = cells[col] if col is not None and col < len(cells) else ""
                teachers = [who or fac]
            else:                                              # "1. Abhishek Priyam\n2. Nilesh Balki"
                raw = str(r[cols["fac"]] or "") if cols.get("fac") is not None else ""
                teachers = [x.strip() for x in re.split(r"\s*\d\.\s*|,|\n", raw) if x.strip()]
            if not rooms:
                data.note("Open electives", f"OE-{current} {name} on {day}: room '{text}' was not "
                                            "recognised; the room is not reserved.")
            for k, room in enumerate(rooms or [None]):
                t = teachers[min(k, len(teachers) - 1)] if teachers else ""
                for h in range(lo, hi):
                    data.fixed.append(dict(room=room, day=day, hour=h, teacher=t,
                                           label=f"OE-{current}: {name}" + (f" · {clean_name(t)}" if t else "")))


def _oe_rooms(text, room_names):
    out = []
    for kind, num in re.findall(r"\b(CR|TR|CC|CL)\s*[-.]?\s*(\d{3})\b", text, re.I):
        name = f"E.{kind.upper()}.{num}"
        if name in room_names:
            out.append(name)
    if out:
        return out
    words = [w for w in re.findall(r"[a-z]+", text.lower())
             if w not in {"lab", "labs", "floor", "th", "and", "the", "to", "be"}]
    if not words:
        return []
    best = []
    for piece in re.split(r",", text):
        pw = set(re.findall(r"[a-z]+", piece.lower())) - {"lab", "labs", "floor", "th"}
        pw = {{"adv": "advanced", "comm": "communication", "ivar": "vr", "iot": "iot"}.get(w, w) for w in pw}
        scored = []
        for n in room_names:
            nw = set(re.findall(r"[a-z]+", n.lower())) - {"lab", "hardware", "comp", "e"}
            hit = len(pw & nw) + sum(1 for a in pw for b in nw if a != b and len(a) > 3 and (
                a.startswith(b[:5]) or b.startswith(a[:5])))
            if hit:
                scored.append((hit, n))
        if scored:
            best.append(max(scored)[1])
    return best


def apply_open_electives(data):
    windows = getattr(data, "_oe_windows", {})
    for oe, codes in data._oe_rows.items():
        win = windows.get(oe)
        if not win:
            data.note("Open electives", f"Open Elective {oe}: no day and time on the OE tab; "
                                        f"{len(codes)} class(es) list it, so it was not scheduled.")
            continue
        for code in sorted(codes):
            for d, h in sorted(win):
                data.reserved.append(dict(group=code, day=d, hour=h, label=f"Open Elective {oe}"))


# ==================================================================== main
def _bytes(src):
    if hasattr(src, "getvalue"):
        return src.getvalue()
    if hasattr(src, "read"):
        src.seek(0)
        return src.read()
    with open(src, "rb") as f:
        return f.read()


def identify(src):
    """Which of the four workbooks this is, from its tabs: load | faculty | cr | lab | None."""
    import io
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(io.BytesIO(_bytes(src)), read_only=True)
    names = [n.strip().lower() for n in wb.sheetnames]
    wb.close()
    if {"monday", "tuesday"} <= set(names):
        return "cr"
    if sum("floor" in n for n in names) >= 2:
        return "lab"
    if any(n.startswith("oe") for n in names) or "general instruction" in names or \
            any(n.startswith("fy b.tech") for n in names):
        return "load"
    if "codes" in names and sum(n in {"physics", "maths", "extc", "computer", "data science"} for n in names) >= 2:
        return "faculty"
    return None


def sort_uploads(files):
    """Uploaded files in any order -> (dict kind -> file, problems)."""
    found, problems = {}, []
    for f in files:
        kind = identify(f)
        name = getattr(f, "name", str(f))
        if kind is None:
            problems.append(f"'{name}' is not one of the four workbooks (load, faculty, CR, lab).")
        elif kind in found:
            problems.append(f"'{name}' and '{getattr(found[kind], 'name', '')}' are both the {kind} workbook.")
        else:
            found[kind] = f
    labels = {"load": "load distribution sheet", "faculty": "individual faculty sheet",
              "cr": "CR sheet", "lab": "lab sheet"}
    for k in labels:
        if k not in found:
            problems.append(f"The {labels[k]} is missing.")
    return found, problems


def read_all(load_path, faculty_path, cr_path, lab_path):
    """Paths or uploaded files. Each workbook is read from its own fresh copy."""
    import io
    raw = {k: _bytes(v) for k, v in dict(load=load_path, faculty=faculty_path, cr=cr_path, lab=lab_path).items()}
    fresh = lambda k: io.BytesIO(raw[k])
    data = RealData()
    read_rooms(fresh("cr"), fresh("lab"), data, lab_again=fresh("lab"))
    faculty = read_faculty(fresh("faculty"), data)
    data._faculty = faculty
    read_load(fresh("load"), data, faculty)
    if FIXES.get("copy_empty_semesters"):
        copy_empty_semesters(data)
    if FIXES.get("sizes_from_similar_classes"):
        sizes_from_similar_classes(data)
    read_open_electives(fresh("load"), data)
    apply_open_electives(data)
    # a class with no hours on the sheet (e.g. only "Project", or empty rows) is left out
    busy = {l["group"] for l in data.load} | {r["group"] for r in data.reserved}
    busy |= {g["parent"] for g in data.groups if g["code"] in busy and g["parent"]}
    for g in data.groups:
        if g["code"] not in busy and not g["parent"]:
            data.note("Not scheduled", f"{g['code']} ({g['tab']}): no course on the sheet has hours, "
                                       "so the class was left out.")
    data.groups = [g for g in data.groups if g["code"] in busy or (g["parent"] in busy and any(
        l["group"] == g["code"] for l in data.load))]
    # rooms for each division
    for g in data.groups:
        if g["parent"]:
            continue
        allowed, home = match_rooms(g, data._cr_clauses)
        if not allowed:
            data.note("Classrooms", f"{g['code']} ({g['programme']}) matches no classroom label on the CR "
                                    "sheet; it needs a borrowed room for every lecture.")
        for r in sorted(allowed):
            data.group_rooms.append((g["code"], r, "home" if r in home else "allowed"))
    data.note("Teachers", f"{sum(1 for t in data.teachers.values() if t['kind'] == 'core')} teachers named in "
                          "the sheets are full-time (Monday to Friday). Add visiting faculty on Data > Teachers.")
    # teachers who teach open electives are busy then
    for f in data.fixed:
        if f["teacher"]:
            m = match_faculty(f["teacher"], faculty, {})
            f["teacher"] = m["name"] if m else clean_name(f["teacher"])
    if FIXES.get("pool_tba_teachers"):
        pool_tba_teachers(data)
    check_open_elective_clashes(data)
    return data


def check_open_elective_clashes(data):
    """The OE tab's bookings are fixed as they are, so a teacher booked in two
    places at once there is a clash in the sheet itself. Say so at import."""
    at = defaultdict(list)
    for f in data.fixed:
        if f["teacher"]:
            at[f["teacher"], f["day"], f["hour"]].append(f"{f['label'].split(' · ')[0]} in {f['room'] or '?'}")
    seen = set()
    for (t, d, h), what in sorted(at.items(), key=lambda kv: (kv[0][0], DAYS.index(kv[0][1]), kv[0][2])):
        if len(what) > 1 and (t, d) not in seen:
            seen.add((t, d))
            data.note("OE tab clashes", f"{t} is booked in {len(what)} places at once on {d} {h}:00 "
                                        f"({'; '.join(sorted(set(what)))}). Fix it in the OE tab.")


# ==================================================================== gap filling
def _has_load(data, code):
    kids = {g["code"] for g in data.groups if g["parent"] == code}
    return any(l["group"] == code or l["group"] in kids for l in data.load) or \
        any(code in c for c in getattr(data, "_oe_rows", {}).values())


def copy_empty_semesters(data):
    """A semester with no courses on the sheet (often 'B.Tech ... (2 Div)' rows
    with nothing under them) gets the course list of the most similar filled
    semester: same semester and specialisation, else same semester and
    department, else same specialisation nearest semester. Teachers are TBA."""
    tops = [g for g in data.groups if not g["parent"]]
    filled = [g for g in tops if _has_load(data, g["code"])]
    empty = [g for g in tops if g not in filled]
    member_of = defaultdict(set)
    for i, code in data.members:
        member_of[i].add(code)
    for g in empty:
        donor = (next((d for d in filled if d["sem"] == g["sem"] and d["spec"] == g["spec"]
                       and d["prog"] == g["prog"]), None)
                 or next((d for d in filled if d["sem"] == g["sem"] and d["spec"] == g["spec"]), None)
                 or next((d for d in filled if d["sem"] == g["sem"] and d["dept"] == g["dept"]), None)
                 or min((d for d in filled if d["spec"] == g["spec"] and d["prog"] == g["prog"]),
                        key=lambda d: abs(d["sem"] - g["sem"]), default=None))
        if not donor:
            data.note("Copied semesters", f"{g['code']} ({g['tab']}): no courses on the sheet and no "
                                          "similar semester to copy; left out.")
            continue
        raw = g.get("raw", "")
        n = re.search(r"(\d+)\s*Div", raw, re.I)
        letters = re.search(r"Div\s*([A-Z](?:\s*[,&]\s*[A-Z])+)", raw)
        divs = (re.findall(r"[A-Z]", letters.group(1)) if letters
                else [chr(65 + i) for i in range(int(n.group(1)))] if n else [g["div"]])
        news = []
        if len(divs) > 1 and not g["div"]:
            data.groups.remove(g)
            for topic in ("Class sizes", "Not scheduled"):
                data.notes[topic] = [x for x in data.notes.get(topic, []) if not x.startswith(g["code"] + " (")]
            for dv in divs:
                code = _code(g["sem"], g["prog"], g["spec"], dv)
                if any(x["code"] == code for x in data.groups):
                    code += "'"
                news.append(dict(g, code=code, div=dv))
            data.groups.extend(news)
        else:
            news = [g]
        dkids = [k for k in data.groups if k["parent"] == donor["code"]]
        dmap = {donor["code"]: None}
        rows = [(i, l) for i, l in enumerate(list(data.load))
                if l["group"] == donor["code"] or l["group"] in {k["code"] for k in dkids}]
        for ng in news:
            kidmap = {}
            for k in dkids:
                suffix = k["code"][len(donor["code"]):]
                kid = dict(k, code=ng["code"] + suffix, parent=ng["code"], dept=ng["dept"],
                           programme=ng["programme"], prog=ng["prog"], spec=ng["spec"], sem=ng["sem"],
                           year=ng["year"], div=ng["div"], size_known=False)
                data.groups.append(kid)
                kidmap[k["code"]] = kid["code"]
            dmap = {donor["code"]: ng["code"], **kidmap}
            for i, l in rows:
                nl = dict(l, group=dmap[l["group"]])
                label = f"{ng['code']} {l['subject']}"[:60]
                nl["teacher"] = f"TBA · {label}"
                data.teachers.setdefault(nl["teacher"], dict(dept=data.teachers.get(l["teacher"], {}).get(
                    "dept", ng["dept"]), kind="tba", off=set(), note=""))
                if l.get("block"):
                    nl["block"] = l["block"].replace(donor["code"], ng["code"], 1)
                data.load.append(nl)
                if i in member_of:
                    data.members.append((len(data.load) - 1, ng["code"]))
            for oe, codes in getattr(data, "_oe_rows", {}).items():
                if donor["code"] in codes:
                    codes.add(ng["code"])
        data.note("Copied semesters", f"{g['programme']} sem {g['sem']} ({g['tab']}): no courses on the "
                                      f"sheet; copied the course list of {donor['code']} for "
                                      f"{', '.join(x['code'] for x in news)}. Teachers are TBA.")
        filled.extend(news)


def sizes_from_similar_classes(data):
    """Replace the default student count of a division with the median of
    similar divisions whose count is on the sheet."""
    tops = [g for g in data.groups if not g["parent"]]
    known = [g for g in tops if g.get("size_known")]
    for g in tops:
        if g.get("size_known"):
            continue
        cand = ([k["size"] for k in known if k["prog"] == g["prog"] and k["spec"] == g["spec"] and k["sem"] > 2]
                or [k["size"] for k in known if k["dept"] == g["dept"] and k["sem"] > 2]
                or ([k["size"] for k in known if k["prog"] == g["prog"] and k["sem"] > 2] if g["sem"] > 2 else [])
                or [k["size"] for k in known if k["prog"] == g["prog"] and k["spec"] == g["spec"]]
                or [k["size"] for k in known if k["dept"] == g["dept"]])
        if not cand:
            continue
        old, new = g["size"], int(sorted(cand)[len(cand) // 2])
        g["size"] = new
        kids = [k for k in data.groups if k["parent"] == g["code"]]
        for k in kids:
            k["size"] = math.ceil(new / len(kids))
        mine = {i for i, code in data.members if code == g["code"]}
        for i in mine:
            if data.load[i].get("students"):
                data.load[i]["students"] = max(1, math.ceil(data.load[i]["students"] * new / old))
        data.notes["Class sizes"] = [x for x in data.notes.get("Class sizes", [])
                                     if not x.startswith(g["code"] + " (")]
        data.note("Class sizes", f"{g['code']} ({g['tab']}): no student count on the sheet; used {new}, "
                                 "the median of similar classes.")


def pool_tba_teachers(data):
    """Courses with no named teacher share realistic TBA teachers (about
    POOL_MAX_HOURS a week each, per department), so teacher clashes are
    still tested. Two options of one elective block never share a teacher."""
    tba = {t for t, v in data.teachers.items() if v["kind"] == "tba"}
    hrs, blocks = defaultdict(int), defaultdict(set)
    for l in data.load:
        if l["teacher"] in tba:
            hrs[l["teacher"]] += l["hours"]
            if l.get("block"):
                blocks[l["teacher"]].add(l["block"])
    pools, mapping = defaultdict(list), {}
    for name in sorted((t for t in tba if hrs[t]), key=lambda x: (data.teachers[x]["dept"], -hrs[x], x)):
        d = data.teachers[name]["dept"]
        home = next((p for p in pools[d] if p["h"] + hrs[name] <= POOL_MAX_HOURS
                     and not (p["b"] & blocks[name])), None)
        if home is None:
            home = dict(name=f"TBA · {d} {len(pools[d]) + 1}", h=0, b=set(), n=0)
            pools[d].append(home)
        home["h"] += hrs[name]
        home["b"] |= blocks[name]
        home["n"] += 1
        mapping[name] = home["name"]
    for l in data.load:
        l["teacher"] = mapping.get(l["teacher"], l["teacher"])
    for t in tba:
        data.teachers.pop(t, None)
    for d, ps in pools.items():
        for p in ps:
            data.teachers[p["name"]] = dict(dept=d, kind="tba", off=set(),
                                            note=f"shared TBA teacher: {p['n']} courses with no named "
                                                 f"teacher, {p['h']} h a week")
    data.note("Teachers", f"{len(tba)} courses with no named teacher share {sum(len(p) for p in pools.values())} "
                          f"TBA teachers (up to {POOL_MAX_HOURS} h a week each).")


def summary(data):
    kinds = defaultdict(int)
    for v in data.teachers.values():
        kinds[v["kind"]] += 1
    hours = sum(l["hours"] for l in data.load)
    return {"classrooms": sum(r["kind"] == "classroom" for r in data.rooms),
            "labs": sum(r["kind"] == "lab" for r in data.rooms),
            "divisions": sum(1 for g in data.groups if not g["parent"]),
            "batches": sum(1 for g in data.groups if g["parent"]),
            "core teachers": kinds["core"], "visiting teachers": kinds["visiting"],
            "not yet named (TBA)": kinds["tba"], "teaching rows": len(data.load), "class hours": hours}


def save(engine, data, user="import"):
    """Replace classes, teachers, teaching load, preferences and room
    allocation with what the sheets say. Rooms are added or updated; their
    filled class cells are not imported (the timetable is built fresh)."""
    db.init_db(engine)
    with engine.begin() as c:
        for t in (db.elective_members, db.teaching_load, db.group_prefs, db.teacher_prefs, db.group_rooms,
                  db.reserved, db.room_loans, db.locks):
            c.execute(delete(t))
        c.execute(delete(db.placements).where(db.placements.c.source.in_(
            ["generated", "sheet", "unresolved", "manual", "fixed"])))
        c.execute(delete(db.unresolved))
        c.execute(db.class_groups.update().values(parent_id=None))
        c.execute(delete(db.class_groups))
        c.execute(delete(db.teachers))
        c.execute(delete(db.department_rooms))
        # rooms
        have = {r.name: r.id for r in c.execute(select(db.rooms.c.id, db.rooms.c.name))}
        old = [dict(r, _id=have[r["name"]]) for r in data.rooms if r["name"] in have]
        if old:
            c.execute(db.rooms.update().where(db.rooms.c.id == bindparam("_id")), old)
        new = [r for r in data.rooms if r["name"] not in have]
        have.update(zip((r["name"] for r in new), db.insert_ids(c, db.rooms, new)))
        # departments
        dept_ids = {d.name: d.id for d in c.execute(select(db.departments.c.id, db.departments.c.name))}

        def dept(name):
            if not name:
                return None
            if name not in dept_ids:
                dept_ids[name] = c.execute(insert(db.departments).values(name=name)).inserted_primary_key[0]
            return dept_ids[name]

        db.insert_rows(c, db.department_rooms, [dict(department_id=dept(dname), room_id=have[room])
                                         for room, depts in data.room_depts.items() for dname in sorted(depts)])
        # classes
        gid = {}
        for batch in (False, True):                                # divisions first, then their batches
            gs = [g for g in data.groups if (g["parent"] is not None) == batch]
            gid.update(zip((g["code"] for g in gs), db.insert_ids(c, db.class_groups, [dict(
                code=g["code"], department_id=dept(g["dept"]), programme=g["programme"], year=g["year"],
                size=g["size"], parent_id=gid.get(g["parent"])) for g in gs])))
        days = ",".join(DAYS)                                      # weekends only matter for visiting faculty
        db.insert_rows(c, db.group_prefs, [dict(group_id=gid[g["code"]], days_on_campus=days, saturday_ok=None,
                                         hard=False) for g in data.groups if not g["parent"]])
        db.insert_rows(c, db.group_rooms, [dict(group_id=gid[code], room_id=have[room], level=level)
                                    for code, room, level in data.group_rooms])
        # teachers
        tid = {}
        fixed_teachers = {f["teacher"] for f in data.fixed if f["teacher"]}
        for name in fixed_teachers - set(data.teachers):
            data.teachers[name] = dict(dept=None, kind="open elective", off=set(), note="open elective only")
        tid.update(zip(data.teachers, db.insert_ids(c, db.teachers, [
            dict(name=name[:100], department_id=dept(t["dept"])) for name, t in data.teachers.items()])))
        prefs = []
        for name, t in data.teachers.items():
            off_days = [d for d in DAYS if all((d, h) in t["off"] for h in TT_HOURS)]
            hours = sorted(f"{d}-{h}" for d, h in t["off"] if d not in off_days)
            prefs.append(dict(teacher_id=tid[name], unavailable_days=",".join(off_days),
                              unavailable_hours=",".join(hours), kind=t["kind"], note=t.get("note", "")[:300]))
        db.insert_rows(c, db.teacher_prefs, prefs)
        # teaching load
        lid = db.insert_ids(c, db.teaching_load, [dict(
            group_id=gid[l["group"]], subject=l["subject"][:100], teacher_id=tid[l["teacher"]],
            hours=l["hours"], kind=l["kind"], lab_type=None, block=l.get("block"),
            students=l.get("students"), service_dept_id=dept(l.get("service"))) for l in data.load])
        db.insert_rows(c, db.elective_members, [dict(load_id=lid[i], group_id=gid[code]) for i, code in data.members])
        # open electives: classes kept free, rooms and teachers taken
        free = {}
        for r in data.reserved:
            free.setdefault((r["group"], r["day"], r["hour"]), r["label"])
        db.insert_rows(c, db.reserved, [dict(group_id=gid[g], day=d, hour=h, label=(label or "")[:120])
                                 for (g, d, h), label in free.items()])
        taken, fixed = set(), []
        for f in data.fixed:
            if not f["room"] or (f["room"], f["day"], f["hour"]) in taken:
                continue
            taken.add((f["room"], f["day"], f["hour"]))
            fixed.append(dict(
                room_id=have[f["room"]], day=f["day"], hour=f["hour"], teacher_id=tid.get(f["teacher"]),
                subject=f["label"].split(": ", 1)[-1].split(" · ")[0][:100], label=f["label"][:200],
                kind="lecture", source="fixed"))
        db.insert_rows(c, db.placements, fixed)
    for k, v in (("lunch_years", 2), ("room_rule", "own"), ("sunday_mode", "only_when_needed"),
                 ("seat_tolerance", SEAT_TOLERANCE), ("teacher_max_daily", TEACHER_MAX_DAILY),
                 ("teacher_max_run", TEACHER_MAX_RUN), ("tba_days", TBA_DAYS)):
        db.set_setting(engine, k, v)
    db.log(engine, user, "import real sheets", summary(data))
    apply_visiting(engine, user)                       # the visiting list survives a re-import
    return summary(data)


def set_teacher_kind(engine, teacher_id, kind, user="admin"):
    """Switch a teacher between core (Monday-Friday) and visiting (weekend)."""
    days = "Sat,Sun" if kind == "core" else "Mon,Tue,Wed,Thu,Fri"
    note = "set to core by hand: Monday to Friday" if kind == "core" else "set to visiting by hand: weekend only"
    db.run(engine, "update teacher_prefs set kind=:k, unavailable_days=:d, unavailable_hours='', note=:n "
                   "where teacher_id=:t", k=kind, d=days, n=note, t=int(teacher_id))
    db.log(engine, user, "teacher kind", f"{teacher_id} -> {kind}")


def teachers_table(engine):
    return db.df(engine, """select t.id, t.name as teacher, d.name as department, p.kind, p.note,
                                   coalesce(sum(case when l.kind='lab' then l.hours else l.hours end), 0) as hours
                            from teachers t left join departments d on d.id = t.department_id
                            left join teacher_prefs p on p.teacher_id = t.id
                            left join teaching_load l on l.teacher_id = t.id
                            group by t.id, t.name, d.name, p.kind, p.note order by p.kind, t.name""")


# ================================================================ visiting faculty
def _course_key(subject):
    s = re.sub(r"\((?:tutorial|practical|batch \d+)\)", " ", subject, flags=re.I)
    return re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()


def _course_matches(course, subject):
    """'ATSA', 'Applied Time Series Analysis' or a near spelling -> True."""
    import pdfs
    want = " ".join(_course_key(course))
    have = " ".join(_course_key(subject))
    if not want or not have:
        return False
    if want == have or (len(want) > 6 and (want in have or have in want)):
        return True
    if re.fullmatch(r"[A-Za-z]{2,6}", course.strip()):
        return pdfs.subject_initial(re.sub(r"\s*\(.*", "", subject)).upper() == course.strip().upper()
    return _sim(want, have) >= 0.85


def _class_codes(text):
    return [re.sub(r"\s+", " ", c).strip().upper() for c in re.split(r"[,;\n]", text or "") if c.strip()]


def save_visiting(engine, rows, user="admin"):
    """rows: [{teacher, course, classes}] -> replaces the list, applies it, returns the report."""
    rows = [dict(teacher=clean_name(r.get("teacher") or "") or _s(r.get("teacher")),
                 course=_s(r.get("course")), classes=_s(r.get("classes")))
            for r in rows if _s(r.get("teacher")) and _s(r.get("course"))]
    with engine.begin() as c:
        c.execute(delete(db.visiting))
        if rows:
            c.execute(insert(db.visiting), [dict(r, added_by=user, at=db.now()) for r in rows])
    return apply_visiting(engine, user)


def read_visiting_file(src):
    """An Excel or CSV list with columns Teacher, Course and (optional) Classes."""
    import io
    import pandas as pd
    raw = _bytes(src)
    name = getattr(src, "name", str(src)).lower()
    df = pd.read_csv(io.BytesIO(raw)) if name.endswith(".csv") else pd.read_excel(io.BytesIO(raw))
    cols = {c: str(c).strip().lower() for c in df.columns}
    pick = lambda *keys: next((c for c, l in cols.items() if any(l.startswith(k) for k in keys)), None)
    t, co, cl = pick("teacher", "faculty", "name of faculty"), pick("course", "subject"), pick("class", "division")
    if not t or not co:
        raise ValueError("The list needs a Teacher (or Faculty) column and a Course (or Subject) column.")
    return [dict(teacher=r[t], course=r[co], classes=r[cl] if cl else "")
            for _, r in df.iterrows() if str(r[t]).strip() not in ("", "nan") and str(r[co]).strip() not in ("", "nan")]


def apply_visiting(engine, user="admin"):
    """Give each listed course to its visiting teacher. A course row that has
    no faculty named (TBA) is taken over; a row that names someone else is
    left alone unless the list names that class. -> report lines."""
    report = []
    items = db.q(engine, "select teacher, course, classes from visiting order by id")
    if not items:
        return report
    load = db.q(engine, """select l.id, l.subject, g.code, pg.code as parent, t.name as teacher
                           from teaching_load l join class_groups g on g.id = l.group_id
                           left join class_groups pg on pg.id = g.parent_id
                           join teachers t on t.id = l.teacher_id""")
    with engine.begin() as c:
        tid = {r.name: r.id for r in c.execute(select(db.teachers.c.id, db.teachers.c.name))}
        for it in items:
            name = it["teacher"]
            if name not in tid:
                tid[name] = c.execute(insert(db.teachers).values(name=name[:100])).inserted_primary_key[0]
                c.execute(insert(db.teacher_prefs).values(teacher_id=tid[name]))
            c.execute(db.teacher_prefs.update().where(db.teacher_prefs.c.teacher_id == tid[name]).values(
                kind="visiting", unavailable_days="Mon,Tue,Wed,Thu,Fri", unavailable_hours="",
                note="visiting (from the visiting faculty list): Saturday, Sunday only if needed"))
            want = set(_class_codes(it["classes"]))
            rows = [r for r in load if _course_matches(it["course"], r["subject"])
                    and (not want or r["code"].upper() in want or (r["parent"] or "").upper() in want)]
            take = [r for r in rows if r["teacher"].startswith("TBA") or (want and r["teacher"] != name)]
            kept = sorted({f"{r['parent'] or r['code']} ({r['teacher']})" for r in rows if r not in take
                           and r["teacher"] != name})
            for r in take:
                c.execute(db.teaching_load.update().where(db.teaching_load.c.id == r["id"])
                          .values(teacher_id=tid[name]))
                r["teacher"] = name
            classes = sorted({r["parent"] or r["code"] for r in take} |
                             {r["parent"] or r["code"] for r in rows if r["teacher"] == name})
            if not rows:
                report.append(f"{name} · {it['course']}: no course of that name"
                              + (f" in {', '.join(sorted(want))}" if want else "") + " in the load sheet.")
            else:
                report.append(f"{name} · {it['course']}: teaches it for {', '.join(classes) or 'no class yet'}"
                              + (f". Left with the teacher already named for {', '.join(kept)}: list the class "
                                 "to give it to the visiting teacher instead." if kept else "."))
    db.log(engine, user, "visiting faculty", f"{len(items)} rows")
    return report
