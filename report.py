"""The timetable report: how much of the load is in the timetable, what is
left and why, every teacher's workload, and the independent rule check.
Shown on the Report page and downloadable as a PDF for the committee."""
import io
from collections import defaultdict
from datetime import date

import check_timetable
import db
import editor
import solver
import validate
from constants import DAYS, TT_HOURS


def departments(engine):
    """Departments that have classes, for the department picker."""
    p, _ = editor.current(engine)
    have = {p.groups[g]["dept"] for g in p.groups if not p.groups[g]["parent"]}
    return sorted(p.depts[d] for d in have if d in p.depts)


def build(engine, department=None):
    """-> dict with everything the Report page and the PDF show. With a
    department name, everything is about that department's classes only."""
    p, b = editor.current(engine)
    dept_id = next((d for d, n in p.depts.items() if n == department), None) if department else None
    mine = (lambda s: p.groups[p.root(s["group"])]["dept"] == dept_id) if dept_id else (lambda s: True)
    rows = solver.board_rows(p, b)
    sc = validate.score(p, rows)
    if dept_id:
        sess = [s for s in p.sessions if mine(s)]
        sc = dict(sc, total_hours=sum(s["dur"] for s in sess),
                  placed_hours=sum(s["dur"] for s in sess if s["id"] in b.time))
    dept_total, dept_placed = defaultdict(int), defaultdict(int)
    for s in p.sessions:
        d = p.depts.get(p.groups[p.root(s["group"])]["dept"], "No department")
        dept_total[d] += s["dur"]
        if s["id"] in b.time:
            dept_placed[d] += s["dur"]
    by_dept = [dict(Department=d, Hours=dept_total[d], Placed=dept_placed[d],
                    **{"Placed %": round(100 * dept_placed[d] / max(1, dept_total[d]), 1)})
               for d in sorted(dept_total, key=lambda d: dept_placed[d] / max(1, dept_total[d]))]
    left = [dict(Class=p.groups[u["session"]["group"]]["code"], Subject=u["session"]["subject"],
                 Hours=u["session"]["dur"], Teacher=p.teachers[u["session"]["teacher"]]["name"],
                 Why=u["reason"]) for u in solver.unplaced_reasons(p, b) if mine(u["session"])]
    teach = {s["teacher"] for s in p.sessions if mine(s)}
    work = [w for w in workload(p, b) if not dept_id or w["Teacher"] in {p.teachers[t]["name"] for t in teach}]
    kinds = defaultdict(int)
    for t in (teach if dept_id else p.teachers):
        kinds[p.tkind.get(t) or "other"] += 1
    own = {r for g in p.groups if p.groups[g]["dept"] == dept_id for r in p.allowed.get(g, set())} | \
        p.dept_rooms.get(dept_id, set()) if dept_id else None
    borrowed = sum(s["dur"] for s in p.sessions if mine(s) and s["id"] in b.time and own is not None
                   and b.room[s["id"]] not in own)
    return dict(
        score=sc, by_dept=by_dept, leftovers=left, workload=work,
        department=department or "All departments",
        load=dict(divisions=sum(1 for g in p.groups.values() if not g["parent"]
                                and (not dept_id or g["dept"] == dept_id)),
                  batches=sum(1 for gid, g in p.groups.items() if g["parent"]
                              and (not dept_id or p.groups[p.root(gid)]["dept"] == dept_id)),
                  teachers=len(teach) if dept_id else len(p.teachers), core=kinds["core"], tba=kinds["tba"],
                  borrowed_hours=borrowed if dept_id else None,
                  visiting=kinds["visiting"], rooms=len(p.rooms),
                  hours=sc["total_hours"], placed=sc["placed_hours"],
                  pct=round(100 * sc["placed_hours"] / max(1, sc["total_hours"]), 1),
                  loans=sum(len(v) for v in p.loans.values()),
                  saturday=sum(s["dur"] for s in p.sessions if mine(s) and b.time.get(s["id"], ("",))[0] == "Sat"),
                  sunday=sum(s["dur"] for s in p.sessions if mine(s) and b.time.get(s["id"], ("",))[0] == "Sun")),
        rules=dict(max_daily=p.teacher_max_daily, max_run=p.teacher_max_run, tba_days=p.tba_days,
                   room_rule=p.room_rule, tolerance=round(p.seat_slack * 100), lunch_years=p.lunch_years),
        check=check_timetable.run_checks(engine))


def workload(p, b):
    """One row per teacher: weekly hours, busiest day, longest run, days in."""
    per = defaultdict(lambda: defaultdict(set))
    for (t, d, h) in b.t_busy:
        per[t][d].add(h)
    for (t, d, h) in p.t_fixed:
        per[t][d].add(h)
    out = []
    for t, v in p.teachers.items():
        days = per.get(t, {})
        hours = sum(len(x) for x in days.values())
        if not hours:
            continue
        busiest = max((len(x) for x in days.values()), default=0)
        run = max((solver.longest_run(x) for x in days.values()), default=0)
        over = bool((p.teacher_max_daily and busiest > p.teacher_max_daily)
                    or (p.teacher_max_run and run > p.teacher_max_run))
        out.append({"Teacher": v["name"], "Department": p.depts.get(v["dept"], ""),
                    "Kind": p.tkind.get(t) or "", "Hours a week": hours, "Busiest day (h)": busiest,
                    "Longest run (h)": run, "Days in": ", ".join(d for d in DAYS if d in days),
                    "Over limit": "yes" if over else ""})
    out.sort(key=lambda r: (-r["Hours a week"], r["Teacher"]))
    return out


def pdf(engine, college="MPSTME", semester="", department=None):
    """The report as a PDF (bytes); for one department when one is named."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    r = build(engine, department)
    st = getSampleStyleSheet()
    small = st["BodyText"].clone("small", fontSize=7.5, leading=9)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm, title="Timetable report")

    def table(rows, cols, widths=None, limit=None):
        data = [[Paragraph(f"<b>{c}</b>", small) for c in cols]]
        for row in (rows[:limit] if limit else rows):
            data.append([Paragraph(str(row.get(c, "")), small) for c in cols])
        tb = Table(data, colWidths=widths, repeatRows=1)
        tb.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8eef7")),
                                ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return tb

    L, R = r["load"], r["rules"]
    story = [Paragraph(f"{college} timetable report {semester}".strip()
                       + (f" · {department}" if department else ""), st["Title"]),
             Paragraph(f"Generated {db.today():%d %b %Y}", st["Normal"]), Spacer(1, 4 * mm),
             Paragraph(f"<b>Load:</b> {L['divisions']} divisions, {L['batches']} lab/tutorial batches, "
                       f"{L['teachers']} teachers ({L['core']} full-time, {L['tba']} TBA, {L['visiting']} visiting), "
                       f"{L['rooms']} rooms, {L['hours']} class hours a week.", st["Normal"]),
             Paragraph(f"<b>Placed:</b> {L['placed']} of {L['hours']} hours ({L['pct']}%)"
                       + (f", {L['borrowed_hours']} h of them in rooms of other departments"
                          if L.get("borrowed_hours") is not None else f", using {L['loans']} approved room loans")
                       + f". Saturday {L['saturday']} h, Sunday {L['sunday']} h.", st["Normal"]),
             Paragraph(f"<b>Rules:</b> own rooms only ({R['room_rule']}), {R['tolerance']}% seat tolerance, "
                       f"lunch hour for years 1-{R['lunch_years']}, teachers at most {R['max_daily'] or '-'} h a day "
                       f"and {R['max_run'] or '-'} h in a row, TBA teachers: {R['tba_days']}.", st["Normal"]),
             Spacer(1, 4 * mm), Paragraph("Independent rule check", st["Heading2"])]
    chk = [{"Rule": rule, "Checks": n, "Problems": len(pr), "Result": "OK" if not pr else "FAIL"}
           for rule, n, pr in r["check"]["rules"]]
    story.append(table(chk, ["Rule", "Checks", "Problems", "Result"], [110 * mm, 30 * mm, 30 * mm, 30 * mm]))
    if r["check"]["sheet_clashes"]:
        story.append(Paragraph("Clashes inside the OE tab of the load sheet (fixed bookings, to fix in the sheet): "
                               + "; ".join(r["check"]["sheet_clashes"][:12]), small))
    story += [Spacer(1, 4 * mm), Paragraph("By department", st["Heading2"]),
              table(r["by_dept"], ["Department", "Hours", "Placed", "Placed %"])]
    story += [PageBreak(), Paragraph(f"Not yet in the timetable ({len(r['leftovers'])} sessions)", st["Heading2"]),
              table(r["leftovers"], ["Class", "Subject", "Hours", "Teacher", "Why"],
                    [30 * mm, 55 * mm, 12 * mm, 40 * mm, 130 * mm], limit=120)]
    over = [w for w in r["workload"] if w["Over limit"]]
    story += [PageBreak(), Paragraph("Teacher workload (busiest 60)", st["Heading2"]),
              Paragraph(f"{len(over)} teacher(s) over the daily limits.", st["Normal"]),
              table(r["workload"], ["Teacher", "Department", "Kind", "Hours a week", "Busiest day (h)",
                                    "Longest run (h)", "Days in", "Over limit"], limit=60)]
    doc.build(story)
    return buf.getvalue()
