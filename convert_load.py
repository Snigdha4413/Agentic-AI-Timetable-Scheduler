"""Turn the MPSTME Load Distribution workbook into the scheduler's 8-tab input workbook.

Usage: python convert_load.py LOAD.xlsx OUT.xlsx REPORT.txt [FACULTY_SHEET.xlsx]
(faculty_busy.py must sit next to this file; switch fixes on/off in FIX below.)

What it does, and the assumptions it makes (all also written to the report):
  * One ClassGroup per division, plus one per lab batch (code-B1, code-B2, ...).
  * Theory hours  -> lecture for the whole division.
  * PRA hours     -> a 2-hour-block lab for EACH batch (odd hours rounded up).
                     Non-lab practicals (Interpersonal Skills, English, Design
                     Experience, ...) become classroom sessions per batch instead.
  * Tutorial      -> classroom session per batch.
  * Coursera rows are skipped (online, no room needed).
  * Department / Program electives -> an elective block per division (theory),
    plus a lab block when the elective has PRA hours.
  * Open Elective III / IV -> one shared block each across every division that
    lists it, options taken from the 'OE 3 & 4' tab (3 lecture hours each).
    Open Elective II (options not in the sheet) -> placeholder options.
  * Missing faculty -> a placeholder teacher "TBA <class> <subject>", so the load
    can still be scheduled. Every placeholder is listed in the report.
"""
import math
import os
import re
import statistics
import sys
from collections import Counter, OrderedDict, defaultdict

import openpyxl
import pandas as pd

ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8,
         "IX": 9, "X": 10, "XI": 11, "XII": 12}
TAB_DEPT = {"AI": "AI", "Data Science": "Data Science", "CIVIL": "Civil", "Computers": "Computer",
            "MCA": "MCA", "CSBS": "Computer", "CSDS+CSDS 311": "Computer", "EXTC": "EXTC",
            "Mechanical": "Mechanical", "Mechatronics": "Mechatronics", "CSCS": "Computer",
            "Information Technology": "IT", "Diploma": "Diploma", "FY B.Tech & MBA.Tech": "First Year"}
SERVICE_DEPT = [(r"BSM|MATH", "BSH"), (r"BSH|PHYSICS|BIOLOGY|CHEM|ENGLISH|BSE", "BSH"),
                (r"TMC|TECHNOLOGY MANAGEMENT|\bTM\b", "Technology Management"),
                (r"EXTC|ELECTRONICS", "EXTC"), (r"\bIT\b|ITS|INFORMATION", "IT"),
                (r"CSE|COMPUTER|AIN", "Computer"), (r"DATA SCIENCE", "Data Science"),
                (r"MECHATRONICS", "Mechatronics"), (r"MECH", "Mechanical"), (r"CIVIL", "Civil"),
                (r"\bAI\b|ARTIFICIAL", "AI"), (r"MCA", "MCA")]
SPEC = [(r"MCA|MASTER OF COMPUTER", ""), (r"CSBS", "CSBS"), (r"CSCS|CYBER", "CSCS"), (r"CSEDS|CSDS", "CSDS"),
        (r"ARTIFICIAL|\bAI\b", "AI"), (r"DATA SCIENCE", "DS"), (r"MECHATRONICS", "MX"),
        (r"MECHANICAL", "ME"), (r"CIVIL", "CI"), (r"EXTC|ELECTRONICS", "EXTC"),
        (r"INFORMATION TECHNOLOGY", "IT"), (r"COMPUTER SCIENCE AND ENG", "CSE"),
        (r"COMPUTER", "CS"), (r"CHEMICAL", "CH"), (r"MCA", "")]
NON_LAB = r"INTERPERSONAL|ENGLISH|COMMUNICATION|DESIGN EXPERIENCE|CONSTITUTION|SEMINAR|PROJECT|LIFE SKILL"
DEFAULT_SIZE = 60

# ---------------------------------------------------------------- your fixes
# Change True/False here to switch a fix on or off, then rerun.
FIX = {
    "sizes_from_similar_classes": True,   # missing student counts -> same programme, else dept median
    "copy_empty_semesters": True,         # empty semesters -> copy course list of a sister semester
    "pool_placeholder_teachers": True,    # blank faculty -> shared "TBA <Dept> n" teachers
    "pool_max_hours": 18,                 # weekly teaching hours per pooled TBA teacher
    "faculty_sheet_busy_hours": True,     # filled cells in the Individual Faculty Sheet = teacher busy
}

notes = []
placeholders = []


def s(v):
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()


def num(v):
    try:
        x = float(str(v).strip())
        return x if x == x else 0.0
    except (TypeError, ValueError):
        return 0.0


def clean_name(v):
    t = s(v)
    t = re.sub(r"\(\s*\d+\s*hrs?\s*\)", "", t, flags=re.I).strip(" ,-")
    if not t or re.fullmatch(r"(JRF|PENDING|TBA|TBD|-|NA|N/A|X|VF)", t, re.I) or \
            re.search(r"allocated|not opted|pending", t, re.I):
        return ""
    return t


def service_dept(v, fallback):
    up = s(v).upper()
    for pat, d in SERVICE_DEPT:
        if re.search(pat, up):
            return d
    return fallback


def prog_code(prog):
    up = prog.upper()
    if "MBA" in up:
        return "M"
    if re.search(r"\bBTI\b|INTEGRATED", up):
        return "BTI"
    if "DIPLOMA" in up:
        return "D"
    if "MCA" in up or "MASTER OF COMPUTER" in up:
        return "MCA"
    if "M. TECH" in up or "M.TECH" in up:
        return "MTECH"
    return "B"


def programme(prog):
    c = prog_code(prog)
    return {"M": "MBA Tech", "BTI": "BTI", "D": "Diploma", "MCA": "MCA", "MTECH": "M.Tech"}.get(c, "B.Tech")


def spec_code(prog):
    up = prog.upper()
    for pat, c in SPEC:
        if re.search(pat, up):
            return c
    return re.sub(r"[^A-Z]", "", up)[:4]


def header_map(row):
    m = {}
    for j, v in enumerate(row):
        h = s(v).lower()
        if not h:
            continue
        if h.startswith("program") and "program" not in m:
            m["program"] = j
        elif h == "semester":
            m["sem"] = j
        elif h == "division":
            m["div"] = j
        elif "no of students" in h:
            m["size"] = j
        elif "name of course" in h:
            m["course"] = j
        elif h == "theory":
            m["theory"] = j
        elif h == "pra":
            m["pra"] = j
        elif h == "hours":
            m["hours"] = j
        elif h.startswith("tutorial"):
            m["tut"] = j
        elif "batches" in h and "batches" not in m:
            m["batches"] = j
        elif "department to which" in h:
            m["svc"] = j
        elif "name of faculty" in h and "theory" in h:
            m["fac_th"] = j
        elif "name of faculty" in h and "batch" in h:
            m.setdefault("fac_b", []).append(j)
        elif h.startswith("sr"):
            m["sr"] = j
    if "pra" in m and "hours" not in m:      # an unlabelled 'Hours' column after PRA
        m["hours"] = m["pra"] + 1
    return m


class Class:
    def __init__(self, dept, prog, sem, div, size):
        self.dept, self.prog, self.sem, self.div, self.size = dept, prog, sem, div, size
        self.rows = []              # (kind, course, theory, pra, tut, svc, fac_th, fac_b, batches)
        self.electives = OrderedDict()   # heading -> list of option rows
        self.oe = []                # list of OE names ('OE III', ...)
        self.batches = 0
        self.code = ""


def parse_tab(ws, tab):
    dept = TAB_DEPT.get(tab, tab)
    rows = list(ws.iter_rows(values_only=True))
    hi = next(i for i, r in enumerate(rows[:6]) if any("name of course" in s(v).lower() for v in r))
    m = header_map(rows[hi])
    g = lambda r, k: r[m[k]] if k in m and m[k] < len(r) else None
    classes, cur, elect = [], None, None
    last_prog = last_sem = ""
    for r in rows[hi + 1:]:
        if not any(s(v) for v in r):
            continue
        sr, prog, sem, div = num(g(r, "sr")), s(g(r, "program")), s(g(r, "sem")), s(g(r, "div"))
        course = s(g(r, "course"))
        size = num(g(r, "size"))
        th, pra, tut = num(g(r, "theory")), num(g(r, "pra")), num(g(r, "tut"))
        hrs, bat = num(g(r, "hours")), num(g(r, "batches"))
        svc = s(g(r, "svc"))
        fth = clean_name(g(r, "fac_th"))
        fb = [clean_name(r[j]) if j < len(r) else "" for j in m.get("fac_b", [])]
        div = "" if div in ("None", "1", "1.0") else div
        new_class = cur is None or (sr == 1 and prog) or (prog and sem and (
            prog != cur.prog or sem != cur.sem or (div and div != cur.div)))
        if new_class and prog and sem:
            cur = Class(dept, prog, sem, div, int(size) if size else 0)
            classes.append(cur)
            elect = None
        if cur is None:
            continue
        if size and not cur.size:
            cur.size = int(size)
        b_guess = int(bat) if bat >= 1 else (round(hrs / pra) if pra and hrs >= pra else 0)
        if b_guess:
            cur.batches = max(cur.batches, min(b_guess, 4))
        up = course.upper()
        if re.search(r"OPEN ELECTIVE", up):
            lvl = re.search(r"ELECTIVE\s*-?\s*([IVX]+|\d)", up)
            cur.oe.append("OE " + (lvl.group(1) if lvl else "?"))
            elect = None
            continue
        if re.search(r"ELECTIVE", up) and not (th or pra):
            heading = re.sub(r"^\d+", "", course).strip()
            elect = heading
            cur.electives[elect] = []
            continue
        if "COURSERA" in up:
            continue
        is_option = elect is not None and (not sr or not course)
        if is_option and (th or pra or tut):
            name = re.sub(r"\(.*", "", course).strip() or f"{elect} option {len(cur.electives[elect]) + 1}"
            cur.electives[elect].append(dict(course=name, th=th, pra=pra, svc=svc,
                                             fac=fth or next((x for x in fb if x), "")))
            continue
        elect = None
        if not course or not (th or pra or tut):
            continue
        cur.rows.append(dict(course=course, th=th, pra=pra, tut=tut, svc=svc, fth=fth, fb=fb))
    return classes


def parse_oe(ws):
    out, cur = defaultdict(list), None
    for r in ws.iter_rows(values_only=True):
        t = s(r[1]) if len(r) > 1 else ""
        mm = re.match(r"OE\s*-\s*(\d)", t)
        if mm:
            cur = {"3": "OE III", "4": "OE IV"}.get(mm.group(1), "OE " + mm.group(1))
            continue
        if cur is None or not t or t.lower().startswith("name of the module"):
            continue
        th, pra = num(r[2]), num(r[3])
        students = int(num(r[6])) or DEFAULT_SIZE
        fac = s(r[12]) if len(r) > 12 else ""
        if not (th or pra):
            continue
        out[cur].append(dict(course=t, students=students, fac=fac))
    return out


def main(src, dst, report, faculty=None):
    wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
    classes = []
    for tab in TAB_DEPT:
        if tab in wb.sheetnames:
            got = parse_tab(wb[tab], tab)
            classes += got
    oe_opts = parse_oe(wb["OE 3 & 4"]) if "OE 3 & 4" in wb.sheetnames else {}

    for c in classes:
        c.semn = ROMAN.get(c.sem.upper().strip(), 0) or int(num(c.sem))
        c.spec, c.pc = spec_code(c.prog), prog_code(c.prog)
    filled = [c for c in classes if c.rows or c.electives or c.oe]
    empty = [c for c in classes if c not in filled]
    copies, done_empty = [], set()
    for c in empty:
        if (c.prog, c.sem) in done_empty:
            continue
        done_empty.add((c.prog, c.sem))
        if not FIX["copy_empty_semesters"]:
            notes.append(f"{c.prog} sem {c.sem}: no courses filled in the sheet; left out.")
            continue
        donor = (next((d for d in filled if d.semn == c.semn and d.spec == c.spec), None)
                 or next((d for d in filled if d.semn == c.semn and d.dept == c.dept), None)
                 or min((d for d in filled if d.spec == c.spec and d.pc == c.pc),
                        key=lambda d: abs(d.semn - c.semn), default=None)
                 or next((d for d in filled if d.semn == c.semn), None))
        if not donor:
            notes.append(f"{c.prog} sem {c.sem}: empty and no similar semester to copy; left out.")
            continue
        n = re.search(r"(\d+)\s*Div", c.prog, re.I)
        letters = re.search(r"Div\s*([A-Z](?:\s*[,&]\s*[A-Z])+)", c.prog)
        divs = (re.findall(r"[A-Z]", letters.group(1)) if letters
                else [chr(65 + i) for i in range(int(n.group(1)))] if n else [c.div])
        prog = re.sub(r"\(.*?\)", "", c.prog).strip()
        for dv in divs:
            k = Class(c.dept, prog, c.sem, dv if len(divs) > 1 else c.div, c.size)
            k.semn, k.spec, k.pc, k.batches = c.semn, spec_code(prog), prog_code(prog), donor.batches
            k.rows = [dict(r, fth="", fb=[]) for r in donor.rows]
            k.electives = OrderedDict((h, [dict(o, fac="") for o in opts])
                                      for h, opts in donor.electives.items())
            k.oe = list(donor.oe)
            copies.append(k)
        notes.append(f"{c.prog} sem {c.sem}: empty in the sheet; copied the course list of "
                     f"{donor.prog} sem {donor.sem} ({len(divs)} division(s)), faculty left as TBA.")
    classes = filled + copies
    # ---- class codes (unique)
    seen = defaultdict(int)
    known = [c for c in classes if c.size]
    for c in classes:
        base = f"{c.semn}{c.pc} {c.spec}".strip()
        code = f"{base} {c.div}".strip()
        seen[code] += 1
        c.code = code if seen[code] == 1 else f"{code} ({seen[code]})"
    for c in classes:
        if c.size:
            continue
        cand = []
        if FIX["sizes_from_similar_classes"]:
            cand = ([k.size for k in known if k.pc == c.pc and k.spec == c.spec and k.semn > 2]
                    or [k.size for k in known if k.dept == c.dept and k.semn > 2]
                    or [k.size for k in known if k.pc == c.pc and k.spec == c.spec]
                    or [k.size for k in known if k.dept == c.dept])
        c.size = int(statistics.median(cand)) if cand else DEFAULT_SIZE
        notes.append(f"{c.code}: no student count in the sheet; used {c.size}"
                     f"{' (from similar classes)' if cand else ''}.")
    for c in classes:
        if not c.batches:
            c.batches = 2 if c.size > 40 else 1
        c.batches = max(c.batches, math.ceil(c.size / 40))   # batches must fit a lab

    depts, teachers = OrderedDict(), OrderedDict()
    groups, load, electives = [], [], []

    canon = {}

    def teacher(name, dept, cls, subj):
        if not name:
            name = f"TBA {cls} {subj}"[:90]
            placeholders.append(name)
        key = re.sub(r"^(dr|prof|mr|ms|mrs)\b\.?\s*", "", name.lower())
        key = re.sub(r"^(dr|prof)\b\.?\s*", "", key)
        key = re.sub(r"[^a-z0-9]", "", key)
        name = canon.setdefault(key, name)
        teachers.setdefault(name, dept)
        depts[dept] = 1
        return name

    for c in classes:
        depts[c.dept] = 1
        year = max(1, math.ceil(c.semn / 2))
        groups.append([c.code, c.dept, programme(c.prog), year, c.size, ""])
        bsize = math.ceil(c.size / c.batches)
        bcodes = [f"{c.code}-B{i + 1}" for i in range(c.batches)]
        for b in bcodes:
            groups.append([b, c.dept, programme(c.prog), year, bsize, ""])
            groups[-1][5] = c.code
        for r in c.rows:
            subj = r["course"][:80]
            tdept = service_dept(r["svc"], c.dept)
            th_t = teacher(r["fth"] or next((x for x in r["fb"] if x), ""), tdept, c.code, subj)
            if r["th"]:
                load.append([c.code, subj, th_t, int(r["th"]), "lecture", ""])
            for kind_h, label in ((r["pra"], "pra"), (r["tut"], "tut")):
                if not kind_h:
                    continue
                for i, b in enumerate(bcodes):
                    fb = r["fb"][i] if i < len(r["fb"]) and r["fb"][i] else ""
                    bt = teacher(fb, tdept, c.code, subj) if fb else th_t
                    h = int(kind_h)
                    if label == "pra" and not re.search(NON_LAB, subj.upper()):
                        h += h % 2
                        lt = "PHYSICS" if "PHYSICS" in subj.upper() else ""
                        load.append([b, subj + (" Lab" if "LAB" not in subj.upper() else ""), bt, h, "lab", lt])
                    else:
                        load.append([b, subj + (" Tut" if label == "tut" else " (batch)"), bt, h,
                                     "lecture", ""])
        for heading, opts in c.electives.items():
            if not opts:
                notes.append(f"{c.code}: '{heading}' has no options listed; skipped.")
                continue
            per = math.ceil(c.size / len(opts))
            th = int(max(o["th"] for o in opts))
            pra = int(max(o["pra"] for o in opts))
            for kind, h, suffix in (("lecture", th, ""), ("lab", pra + pra % 2, " Lab")):
                if not h:
                    continue
                blk = f"{heading} {c.code}{suffix}"
                used = set()
                for o in opts:
                    t = teacher(o["fac"], service_dept(o["svc"], c.dept), c.code, o["course"])
                    if t in used:
                        t = teacher("", c.dept, c.code, o["course"] + " (2)")
                    used.add(t)
                    electives.append([blk, c.code, o["course"][:80] + suffix, t, per, h, kind, ""])

    # ---- open electives shared across divisions
    members = defaultdict(list)
    for c in classes:
        for oe in c.oe:
            members[oe].append(c)
    for oe, cls in members.items():
        codes = ",".join(dict.fromkeys(c.code for c in cls))
        total = sum(c.size for c in cls)
        opts = oe_opts.get(oe)
        if not opts:
            n = max(1, math.ceil(total / 65))
            opts = [dict(course=f"{oe} option {i + 1}", students=math.ceil(total / n), fac="")
                    for i in range(n)]
            notes.append(f"{oe}: options are not in the sheet; made {n} placeholder options for "
                         f"{len(cls)} divisions ({total} students).")
        used = set()
        for o in opts:
            facs = [x.strip(" .,") for x in re.split(r",|\n|\d\.\s", o["fac"]) if x.strip(" .,")]
            secs = max(1, math.ceil(o["students"] / 80))
            for k in range(secs):
                name = o["course"][:70] + (f" (sec {k + 1})" if secs > 1 else "")
                f = clean_name(re.sub(r"^VF\s*_?\s*", "", facs[k])) if k < len(facs) else ""
                t = teacher(f, "First Year" if False else "BSH", oe, name)
                if t in used:
                    t = teacher("", "BSH", oe, name)
                used.add(t)
                electives.append([oe, codes, name, t, math.ceil(o["students"] / secs), 3, "lecture", ""])

    # ---- pool blank-faculty placeholders into shared TBA teachers per department
    pool_lines = []
    if FIX["pool_placeholder_teachers"]:
        ph = set(placeholders) & set(teachers)
        hrs, blocks = Counter(), defaultdict(set)
        for r in load:
            if r[2] in ph:
                hrs[r[2]] += r[3]
        for e in electives:
            if e[3] in ph:
                hrs[e[3]] += e[5]
                blocks[e[3]].add(e[0])
        pools, mapping = defaultdict(list), {}
        for name in sorted(ph, key=lambda x: (teachers[x], -hrs[x], x)):
            d = teachers[name]
            home = next((pl for pl in pools[d] if pl["h"] + hrs[name] <= FIX["pool_max_hours"]
                         and not (pl["b"] & blocks[name])), None)
            if home is None:
                home = dict(name=f"TBA {d} {len(pools[d]) + 1}", h=0, b=set(), n=0)
                pools[d].append(home)
            home["h"] += hrs[name]
            home["b"] |= blocks[name]
            home["n"] += 1
            mapping[name] = home["name"]
        for r in load:
            r[2] = mapping.get(r[2], r[2])
        for e in electives:
            e[3] = mapping.get(e[3], e[3])
        for name in ph:
            teachers.pop(name)
        for d, pls in pools.items():
            for pl in pls:
                teachers[pl["name"]] = d
                pool_lines.append(f"  {pl['name']}: {pl['h']} h/week, covers {pl['n']} blank-faculty courses")

    # ---- busy hours from the Individual Faculty Sheet
    prefs, busy_lines = [], []
    if FIX["faculty_sheet_busy_hours"] and faculty:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import faculty_busy
        busy, titles = faculty_busy.read_busy(faculty)
        named = [x for x in teachers if not x.startswith("TBA")]
        got = faculty_busy.match_busy(named, busy, titles)
        for tname, slots in got.items():
            if slots:
                prefs.append([tname, "", ",".join(sorted(slots)), "", "", "no"])
        busy_lines = [f"Faculty sheet: matched {len(got)} of {len(named)} named teachers; "
                      f"{len(prefs)} have busy hours blocked."]
        busy_lines += ["  not found in faculty sheet: " + x for x in named if x not in got]

    frames = {
        "Departments": pd.DataFrame([[d] for d in depts], columns=["department"]),
        "DepartmentRooms": pd.DataFrame(columns=["department", "room"]),
        "ClassGroups": pd.DataFrame(groups, columns=["code", "department", "programme", "year", "size",
                                                     "parent_code"]),
        "Teachers": pd.DataFrame([[t, d] for t, d in teachers.items()], columns=["teacher", "department"]),
        "TeachingLoad": pd.DataFrame(load, columns=["class_group", "subject", "teacher", "hours_per_week",
                                                    "type", "lab_type"]),
        "ClassPreferences": pd.DataFrame(columns=["class_group", "days_on_campus", "max_days", "saturday_ok",
                                                  "earliest_start", "latest_finish", "must"]),
        "TeacherPreferences": pd.DataFrame(prefs, columns=["teacher", "unavailable_days", "unavailable_hours",
                                                    "max_days", "preferred", "must"]),
        "Electives": pd.DataFrame(electives, columns=["block", "class_groups", "subject", "teacher", "students",
                                                      "hours_per_week", "type", "lab_type"]),
    }
    with pd.ExcelWriter(dst, engine="openpyxl") as xl:
        for k, df in frames.items():
            df.to_excel(xl, sheet_name=k, index=False)

    hours = frames["TeachingLoad"]["hours_per_week"].sum()
    lines = [f"Divisions: {len(classes)}   batches: {len(groups) - len(classes)}",
             f"Teachers: {len(teachers)}  (of which placeholders: {len(set(placeholders))})",
             f"Teaching-load rows: {len(load)}  ({hours} hours/week, excluding electives)",
             f"Elective rows: {len(electives)} in {frames['Electives']['block'].nunique()} blocks", "",
             "Notes:"] + ["  " + n for n in notes]
    if pool_lines:
        lines[1] = f"Teachers: {len(teachers)}  (of which pooled TBA teachers: {len(pool_lines)})"
        lines += ["", "Pooled TBA teachers (blank faculty in the sheet):"] + pool_lines
    else:
        lines += ["", "Placeholder teachers (faculty missing in the sheet):"] + \
                 ["  " + p for p in sorted(set(placeholders))]
    lines += [""] + busy_lines
    open(report, "w").write("\n".join(lines))
    print("\n".join(lines[:12]))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "convert_report.txt",
         sys.argv[4] if len(sys.argv) > 4 else None)
