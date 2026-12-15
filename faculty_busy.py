"""Read the Individual Faculty Sheet: every filled cell = that teacher is busy then."""
import re
import openpyxl

DAYS = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}


def name_key(name):
    k = re.sub(r"^(dr|prof|mr|ms|mrs)\b\.?\s*", "", name.lower().strip())
    k = re.sub(r"^(dr|prof)\b\.?\s*", "", k)
    return re.sub(r"[^a-z0-9]", "", k)


def _hour(label):
    m = re.match(r"\s*(\d{1,2})", str(label or ""))
    if not m:
        return None
    h = int(m.group(1))
    if "pm" in str(label).lower().split("-")[0] and h < 12:
        h += 12
    if h < 8:
        h += 12
    return h if 8 <= h <= 17 else None


def _names(title):
    """'JJO (Dr. JayKrishna Joshi)' / 'Shweta Mishra (SMI)' -> candidate names."""
    t = re.sub(r"\s+", " ", str(title)).strip()
    parts = [t] + re.findall(r"\(([^)]*)\)", t) + [re.sub(r"\([^)]*\)", "", t)]
    parts += [x for x in re.split(r"\s*[:\u2013]\s*|\s+-\s+|^[A-Z]{2,4}\s+", t) if x]
    return [p.strip() for p in parts if len(re.sub(r"[^A-Za-z]", "", p)) > 4]


def read_busy(path):
    """-> {name_key: set('Mon-14', ...)} plus {name_key: raw title}."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    busy, titles = {}, {}
    for ws in wb.worksheets:
        if ws.title.lower() == "codes":
            continue
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        for r, row in enumerate(rows):
            for c, v in enumerate(row):
                if str(v or "").strip().lower() != "time":
                    continue
                days = {}
                for cc in range(c + 1, min(c + 8, len(row))):
                    d = DAYS.get(str(row[cc] or "").strip()[:3].lower())
                    if d:
                        days[cc] = d
                if len(days) < 5 or r == 0:
                    continue
                title = next((rows[r - 1][x] for x in range(c, min(c + 7, len(rows[r - 1])))
                              if rows[r - 1][x] and len(str(rows[r - 1][x]).strip()) > 3), None)
                if not title:
                    continue
                slots = set()
                for rr in range(r + 1, min(r + 13, len(rows))):
                    h = _hour(rows[rr][c] if c < len(rows[rr]) else None)
                    if h is None:
                        continue
                    for cc, d in days.items():
                        if cc < len(rows[rr]) and str(rows[rr][cc] or "").strip():
                            slots.add(f"{d}-{h}")
                for n in _names(title):
                    k = name_key(n)
                    if k:
                        busy.setdefault(k, set()).update(slots)
                        titles.setdefault(k, str(title).strip())
    return busy, titles


TITLE_WORDS = {"dr", "prof", "mr", "ms", "mrs", "jrf", "vf", "c"}


def tokens(name):
    t = re.sub(r"\([^)]*\)", " ", name.lower())
    t = re.sub(r"[^a-z ]", " ", t.replace(".", " "))
    return {w for w in t.split() if len(w) > 1 and w not in TITLE_WORDS}


def match_busy(teacher_names, busy, titles):
    """Map each load-sheet teacher to a faculty-sheet entry: exact key first,
    then name words (all words of the shorter name appear in the longer one,
    at least 2 words). Ambiguous matches are skipped. -> {teacher: slots}"""
    entries = {}
    for k, title in titles.items():
        for n in _names(title):
            tk = frozenset(tokens(n))
            if len(tk) >= 2:
                entries.setdefault(tk, set()).add(k)
    out = {}
    for t in teacher_names:
        k = name_key(t)
        if k in busy:
            out[t] = busy[k]
            continue
        tt = tokens(t)
        if len(tt) < 2:
            continue
        hits = {kk for tk, ks in entries.items() if (tk <= tt or tt <= tk) for kk in ks}
        if len({frozenset(busy[h]) for h in hits}) == 1:
            out[t] = busy[next(iter(hits))]
    return out
