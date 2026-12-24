# MPSTME Timetable and Room Booking

A central, sign-in protected app for the timetable committee:

- **Find a room**: enter date, time, seats and room type; get the best free
  room and alternatives; book it in one click. Two people can never book the
  same room for the same hour: the database refuses the second one.
- **Generate the college timetable** for 8 AM to 6 PM, Monday to Saturday,
  from the teaching load and everyone's preferences.
- **Four timetables** from the same data: by class, teacher, department, room.
- **Import the existing workbooks as they are** (classrooms: one tab per day;
  labs: one tab per floor), and keep in step with the master Google Sheet.

The original small-scale demo is untouched in `../scheduling-app-pirate/`.

## New in this version

| | Before | Now |
|---|---|---|
| Real even-semester load (4,214 h a week) | 83% from the Generate button; 4,212 h after the full 7.5 min chain | **4,214 h in about 80 s** |
| Hours in other departments' rooms | 898 h, 128 department-room pairs | **about 430-455 h, 44-48 pairs** |
| Borrowed rooms | approved in batches of suggestions | one list, approve or refuse each |
| Load sheet changes | import again, timetable wiped | preview, then only the affected classes move |
| College workbooks | upload by hand | linked; only changed cells are handled |
| Hosted Postgres | did not start with current SQLAlchemy | tested end to end |
| Undo | none | last 30 published versions |

Measured on the committee's four workbooks, 2 cores, 90 s setting, three random seeds. Both checkers report no
violation. The rooms allocated to each department can hold at most 3,942 h, so at least 272 h must be borrowed.

| File | Does |
|---|---|
| `fullload.py` | the full-load engine: `place`, `repair`, `own_room_ceiling` |
| `versions.py` | publish, undo, staged updates from the sheets |
| `livesheets.py` | reads the college's Drive workbooks and finds what changed |
| `mirror.py` | the timetable in the college's own Excel layout |
| `sync_job.py`, `.github/workflows/sync.yml` | checks the workbooks on a timer |
| `move_to_postgres.py` | copies a local `college.db` to the hosted database |
| `run_full_load.py` | the whole chain from the command line |

Sections below that describe `run_max_load.py` and its stages are about the older chain, kept for comparison.

## Run it on your computer

```bash
pip install -r requirements.txt
streamlit run app.py
```

The first run asks you to create the admin account. Data is kept in
`college.db` in this folder. For a shared, hosted setup see [SETUP.md](SETUP.md).

To run the tests: `pip install pytest pdfplumber`, then `python -m pytest` in this folder.
The importer tests read the college workbooks from `tests/data/`
(`classrooms.xlsx`, `labs.xlsx`). Those files list staff names and emails, so
git ignores them and they are never pushed; without them those tests are skipped.

## First steps in the app

1. **Data > Room workbooks**: upload the classroom workbook and the lab
   workbook. Read the notes it shows, then save.
2. **Find a room** now works against the real occupancy.
3. **Data > Classes and teachers**: download the template, fill the eight
   tabs, upload. (Or load the sample college to try things out.)
4. **Generate timetable**: check, generate, review, publish.
5. **Users**: add coordinators and viewers.

## The committee's four sheets (the normal way in)

**Data > MPSTME sheets**: drop in the four workbooks together, in any
order. The app recognises each one by its tabs:

| Workbook | What is taken from it |
|---|---|
| Load distribution and service request sheet | every class (programme, semester, division, students), every course's theory, practical and tutorial hours, who teaches it and which department serves it; the *OE 3 & 4* tab's fixed open-elective days, hours and rooms |
| Individual faculty sheet | who is **core** faculty (anyone with a grid), the hours written in a grid title such as "(9 am to 4 pm)", and the **BD lab** and **AI lab** grids on the DATA SCIENCE tab |
| CR sheet | the classrooms, and who each one is for (row 1 of the day tabs: "B.Tech Comp Sem-4,6 Div-B", "MBA Tech 4th Year", "BTech FY") |
| Lab sheet | the labs and their department (block titles and the Labs summary tab) |

Filled class cells in the CR, lab and faculty grids are **not** imported:
the timetable is built fresh from the load sheet. Read the notes the import
shows (missing student counts, divisions without a letter, electives with
no options), then save.

Rules that come with these sheets:

- **Full-time faculty**: everyone named in the sheets (faculty grids or the
  load sheet) teaches Monday to Friday, 8 AM to 6 PM, or the hours their
  faculty-grid title gives.
- **Visiting faculty** are not in the sheets. Add them on *Data > Teachers*:
  one row per teacher and course (full name or initials such as ATSA, as in
  the legend under a printed timetable), with classes optional. They take
  that course wherever no teacher is named yet, or in the classes you list,
  and teach on Saturday, Sunday only when Saturday is full. You can also
  upload the list as Excel or CSV (columns Teacher, Course, Classes). The
  list is kept and re-applied when the sheets are imported again.
- **Rooms**: a class uses only the classrooms its CR-sheet label allocates
  (first years: the FY rooms; MBA Tech year 4: the "MBA Tech 4th Year" rooms),
  preferring the one labelled with its own division. Elective options may use
  any classroom of the department. Labs: the department's own labs, plus the
  labs of the department that teaches the course (for example Physics for
  Quantum Physics). Departments with no labs of their own (CSDS) use the
  labs of the department that teaches most of their courses. The **BD lab**
  and **AI lab (DS)** are for Data Science only.
- **Borrowing a room**: when a class still cannot be placed, *Generate*
  lists rooms of other departments that are free when it could come in, and
  whose they are. Nothing is borrowed until you tick it and approve. An
  approved room is used only after the department's own rooms are full.
  Approvals are listed (and can be withdrawn) under *Data > Settings*.
- **Lunch**: only years 1 and 2 must get a free hour between 12 and 3.
  Teachers always keep one.
- **Open electives** (OE III, OE IV) run at the times and in the rooms on
  the OE tab; every class that lists them is kept free then, and the OE
  teachers are busy then.
- **Seats**: the CR sheet itself puts 65 students in 60-seat rooms, so a
  room may take up to 10% over its capacity (*Data > Settings*).
- Practicals are 2-hour labs per batch (batches from the sheet, otherwise
  two). Tutorials are per batch in a classroom. Elective practicals run in
  rounds of up to 35 students per option.
- Courses with no faculty named get a placeholder teacher ("TBA · class
  course") so they are still timetabled; fill the names in the load sheet
  and import again.

On the real even-semester 2026-27 sheets (80 divisions, 167 batches,
3,743 class hours a week), the first pass places about 95% of class
sessions using only each class's own rooms, with zero rule violations.
Most of the rest need a room you approve.

## Max load on the real sheets, and what was added for it

Tested on the committee's real even-semester 2026-27 sheets at full load:
91 divisions, 189 lab/tutorial batches, 314 teachers, 96 rooms, 4,214 class
hours a week. Every number below passed both the app's audit and the
independent checker (`check_timetable.py`).

| Stage | Hours placed |
|---|---|
| First pass (own rooms only) | 83.2% |
| + CP-SAT polish | 83.2% (tidier) |
| + agents (now rescue waiting classes) | 84.2% |
| + approving the suggested room loans | 96.2% |
| + safe suggested moves | 96.9% |
| + fill to max (borrow, moves, exact CP-SAT fill, repeated) | **100%** |

Every class session is placed, with every rule kept (both checks pass) and
92.7% of soft preferences met. The price is visible in the Report page: about
150 borrowed rooms (two thirds of classes still sit in their own department's
rooms) and about 500 Saturday hours, almost all taken by teachers not yet
named (TBA). Two electives in the load sheet name one teacher for two options
that run at the same hour (6B AI, 6M AI); the second option is given a TBA
teacher and the clash is listed for the HoD.

**Fill to max** (`solver.fill`, `suggest.fill_to_max`, Generate page > Fill the
rest): for each department-year with classes still waiting, CP-SAT re-plans
that part of the timetable together with the other classes of the teachers
involved and, if needed, the classes sitting in the rooms the waiting ones
could use. It chooses times and rooms together and keeps elective options
at the same hour. A new plan is kept only if every class that was placed is
still placed and the Board accepts every placement under every rule;
otherwise that part is put back exactly as it was.

**Gap filling at import** (`FIXES` in `real_import.py`, each can be switched off):
semesters with no courses copy a sister semester's course list; missing
student counts use the median of similar classes; courses with no faculty
named share realistic "TBA · <Dept> n" teachers (up to 18 h a week each) so
teacher clashes are still tested; online courses (Coursera, NPTEL, SWAYAM,
MOOC) get no room or slot. Clashes inside the sheet's OE tab are reported.

**Rules** (Generate timetable > College rules): a teacher teaches at most
6 hours a day and 4 in a row; teachers not yet named teach Monday to
Saturday (or any day / Monday to Friday); seat tolerance. The solver, the
CP-SAT polish, the agents, the audit and the independent checker all use them.

**Other ways to fit the remaining classes** (Generate page, `suggest.py`):
moving one or two classes out of the way (applied with one click, every rule
re-checked), another teacher of the same department who is free, a Saturday
slot for a visiting teacher, or splitting a division bigger than every room.
Each idea is tried against all rules before it is shown.

**Agents** gained a `rescue_leftover` action: a department agent fits one of
its waiting classes by moving one or two others. What they learn can be
saved (`agent_brains.json`, made by `Timetable_max_load_and_training.ipynb`)
and loaded on the Generate page; models from before this change (version 1)
must be retrained.

**Report page**: hours placed by department, what is still waiting and why,
each teacher's workload, the independent rule check, and a PDF for the
committee. **Sign-in**: five wrong passwords lock the account for 15 minutes.

Command line: `python run_max_load.py <4 sheets> out.db 60 150` runs the
whole chain; `python check_timetable.py out.db` checks it independently.

## Running a real semester

- **Electives and open electives.** Fill the optional *Electives* tab of the
  inputs workbook. Every row with the same `block` runs at the same hours,
  each with its own teacher and a room sized for its `students`; every class
  listed in `class_groups` is kept free during the block. One division's
  department elective is a block that lists just that division; an open
  elective lists every division whose students choose from it. Blocks are
  placed first (late afternoon preferred, a different day for each hour)
  and are then fixed.
- **Edit by hand.** *Edit timetable* (admin): pick a class or teacher and a
  session, then move it to any of the legal times shown (with the free rooms
  that fit), or swap it with another session. The same rule checks as the
  generator are applied, so a hand edit cannot create a clash.
- **Lock.** Lock a class (or all of a class's sessions) to keep its day, time
  and room when the timetable is generated again. If a lock has become
  impossible (say the teacher is now unavailable), Generate says so and
  schedules that class normally.
- **Printable sheets.** On *Timetables*, choose Class or Teacher and download
  a PDF in the college's own layout (header, grid with merged lab blocks,
  break, subject and faculty legends, HOD and Dean lines), or one PDF with
  every class or every teacher.
- **Sundays.** The college also runs on Sundays for some classes (the final
  and second-last years). A class is timetabled on Sunday only if its
  `days_on_campus` lists `Sun`; leaving it blank means Monday to Saturday.
  *Data > Settings > Sunday classes* chooses whether Sunday is used like any
  other day for those classes, or only when the weekdays cannot fit them.
  Rooms can be found and booked on Sundays too. Timetables and PDFs show a
  Sunday column only when something is on it.
- **Semesters.** *Data > Settings*: set the academic year, term, w.e.f. date
  and campus (used for semester numbers and PDF headers). *Start a new
  semester* archives the published timetable, then clears generated and
  hand-edited classes and the locks. Archived timetables stay downloadable.

## How the timetable is built

| Step | What happens | File |
|---|---|---|
| Check | Names anything impossible before starting (teacher with more hours than free time, class too big for any room) | `solver.check_feasible` |
| Construct | Places locked classes, then elective blocks, then every other class, most constrained first, in a room, with a reserved lunch hour per division | `solver.construct` |
| Polish | Google OR-Tools CP-SAT re-times one department-year at a time against everything else | `solver.improve` |
| Negotiate | Department agents ask for better slots and their own rooms; room agents rule on disputed rooms. Both learn with Expected SARSA (or Q-Learning) | `agents.negotiate` |
| Audit | An independent checker re-derives every rule from the result | `validate.audit` |

Rules that are never broken: one place at a time for every room, teacher and
class (a lab batch also clashes with its own division); enough seats and the
right kind of room; labs are two consecutive hours in one lab; classes only
on a group's campus days; teachers never when unavailable; one free lunch
hour between 12 and 3 for every class and teacher; existing bookings kept.

Preferences that are satisfied as far as possible: own-department rooms,
maximum days per week, Saturday, earliest and latest hours, teacher morning
or afternoon, compact days. Mark `must = yes` to make a row's preferences
unbreakable.

A must-have `max_days` applies to the whole class: the division and its lab
batches together come in on no more than that many days.

## Sample college

**Data > Classes and teachers > Load sample college** fills in a made-up
teaching load on the real rooms, so the generator can be tried before the
committee's sheets exist. Every programme runs all the years it has in
A.Y. 2026-27, odd semester:

| Programme | Years | Notes |
|---|---|---|
| B.Tech | 1 to 4 | year 1 belongs to the First Year department |
| MBA Tech | 1 to 5 | year 1 likewise; management subjects from year 3 |
| BTI | 4 to 6 | admissions stopped; the last batch finishes in 2029 |
| MCA | 1 to 2 | |
| Diploma | 1 to 3 | Computer, Mechanical, EXTC |
| M.Tech | 1 to 2 | Data Science, AI; small classes without lab batches |
| PhD | coursework | Research Methodology, Research and Publication Ethics |

Senior cohorts (B.Tech years 3 and 4, MBA Tech year 4, BTI year 5) each share
an open-elective block across departments, and final-year B.Tech Data Science
has a department elective. Semester numbers follow the term in Settings.

Final and second-last years may also come on Sunday (their campus days list Sun). Older years ask for fewer days and no Saturday; final years ask for at most
4 days. One class is real: **9BTI DS** (BTI Data Science, Semester IX) has
its actual subjects and teachers, and must come in at most 3 days a week.
It takes part in the BTI year-5 open elective like everyone else.
Sizes: Small (Computer and Data Science), Medium (five departments, one
division each), Full college (all departments, 97 divisions).

Lunch is staggered by giving each division a reserved hour (12-1, 1-2 or
2-3) in rotation, so about a third of students eat in each hour.

## Measured on a college-sized test

Real room list (42 classrooms, 52 labs) with a made-up load of 87 divisions,
174 lab batches, 187 teachers and 2,349 class hours a week:

| Stage | Hours placed | Hours with no complaint | Penalty | Time |
|---|---|---|---|---|
| Construct | 2349 / 2349 | 95.7% | 3496 | about 2 s |
| + CP-SAT polish (60 s) | 2349 / 2349 | 97.1% | about 2440 | 60 s |
| + agent negotiation (150 rounds) | 2349 / 2349 | 97.9% | about 1970 | about 8 s |

Busiest lunch hour: 34% of students. Audit: zero violations. These numbers
come from made-up teaching loads on a 2-core machine; real loads will differ.

## Limits to know about

- In the even-semester sheets, 1,887 of 4,214 hours have no named teacher (TBA). Clashes for those people
  cannot be checked until they are named.
- The canteen limit is reported against, not optimised for.
- Which department owns which room is guessed from the labels in the
  workbooks until a `DepartmentRooms` tab is uploaded.
- Sheet cells that say "booked" without a readable date stay blocked every
  week until an admin clears them under Data > Needs checking.
- Publishing a generated timetable replaces the weekly classes imported
  from the sheets.
- The live link was tested with real copies of the college's workbooks, but not yet through Google itself.

## Files

```
app.py            pages and navigation
db.py             tables, connection, the only write paths
importer.py       reads the classroom and lab workbooks
finder.py         room search, ranking, booking, cancelling
templates.py      the eight-tab input workbook and its checks
sample_data.py    a made-up college for trying the generator
solver.py         feasibility check, construction, CP-SAT polish
board.py          live timetable with every hard rule checked per move
agents.py         department and room agents, negotiation
validate.py       independent audit and scoring
views.py          the four timetables and Excel export
pdfs.py           printable timetables in the college format
editor.py         hand edits, swaps and locks
semester.py       semester settings, new semester, archives
auth.py           sign-in and roles
sync.py           sheet edit inbox and re-upload diff
sheet_script.gs   script to paste into the Google Sheet
theme.py          blue, red and black styling
tests/            165 tests; run with: python -m pytest tests
```

## OR-Tools will not load on Windows

If starting the app (or clicking Generate) shows `DLL load failed` or
`WinDLL(dll_path)` from `ortools`, Windows cannot load the solver's library.
The app still runs without it: the polish step is skipped and the timetable
is still complete and checked. To fix it:

1. Install the latest Microsoft Visual C++ Redistributable (x64) from
   https://aka.ms/vs/17/release/vc_redist.x64.exe, then close and reopen
   VS Code.
2. If it still fails, Anaconda's base environment is loading older copies of
   those files first. Use a clean environment instead:

   ```bash
   conda create -n timetable python=3.12 -y
   conda activate timetable
   cd college-timetable
   pip install -r requirements.txt
   streamlit run app.py
   ```

   In VS Code, choose that interpreter: Ctrl+Shift+P, "Python: Select
   Interpreter", then `timetable`.
