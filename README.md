# TimeGrid — Automated B.Tech Timetable & OJT Scheduling Engine

A Django 5.2 + PostgreSQL (Neon) / SQLite + HTMX/Alpine.js/Tailwind scheduling platform for **Main Classes (`A`, `B`, `09:30–16:00 IST`)** and **On-Job Training / OJT (`A1–A5`, `16:00–18:00 IST`, primary-mentors only)** — single campus (`MAIN`, no `campuses.csv` needed).

- **Production:** https://automate-scheduling.vercel.app/
- **Stack:** Django 5.2 · HTMX · Alpine.js · Tailwind CSS · DRF · ReportLab PDF/CSV · Neon PostgreSQL (prod) / SQLite (local)

---

## Standard Operating Procedure (SOP)

### 1. Initial Onboarding & Baseline Schedule Generation (`/setup/`)
You can onboard master data **either directly in the platform** via **`/setup/`** (Admin / Academic Ops) **or via CSV** (`import_real_data`):

1. Work through **Steps 1 → 12** in order:
   `Batches` → `Semesters` → `Calendars` → `Bell Slots` → `Holidays` → `Rooms` → `Sections` → `Mentors` → `Subjects` → `Semester Subjects` → `Faculty Mappings` → `Syllabi`.
2. **Multiple Branches in One Batch** (e.g., AI-ML, Cloud, Product Management): create one batch code per `year + branch` (e.g., `BTECH-2026-AIML`, `BTECH-2026-CLOUD`, `BTECH-2026-PM`) and a matching unique `semester_label` (e.g., `SEM 1 (AI-ML)`). Each branch gets its own subjects while mentor/room double-booking checks run across **all** semesters.
3. **Multiple Primary & Secondary Mentors:** In **Setup → Faculty Mappings**, use the **Primary Mentors** and **Secondary Mentors** checkbox grids to add as many mentors as needed per subject. Each mentor shows their already-assigned subjects right next to their name.
4. Click **`Generate Baseline →`** in the `/setup/` header (pick the semester; optionally check **`Replace future`**). This creates `ScheduleSlot` rows (conflict-free, week-by-week), packs syllabus topics (`SlotTopicAllocation`), and saves a baseline snapshot.

### 2. Daily Ops Workflow
1. **Main Timetable (`/`):**
   - Switch **Semester**, **Week** dropdown, and views (**`All Weeks`**, **`3 Weeks`** Prev/Current/Upcoming, **`Single Week`**, **`Single Section`**).
   - **Mentor Colors:** Every mentor has a consistent color + legend below the grid; `Time IST` stays pinned on the left when scrolling.
   - **Leave Handling:** Click a class → choose **`Swap to Secondary`** or **`Merge Section`** (audited).
   - **Free Slots & Inline Scheduling:** Click a class → **`Mark as Free Slot`** (releases mentor/room). Click any **`FREE`** slot to **schedule a session directly inside the side panel** (no scrolling down), **pull the next lecture forward**, or **drag & drop** any class onto a **`Free`** slot across any week (**merged guest sections move automatically with their host**; dropping onto an occupied slot is blocked).
   - **Session / Event Override:** Choose **`Industry session`**, **`Guest lecture`**, **`College event`**, or **`Regular class`**. Live check detects free vs. occupied slots:
     - **Free slot:** Inserts immediately.
     - **Occupied slot:** Choose **`Specific date & time`** (popup blocks occupied targets) or **`Automatic`** (moves to the first open future slot, extending `end_date` with a persistent dashboard **`ALERT`**).
     - Click any **`EVENT`** block to update title, type, speaker, room, date, start/end time, or attending sections.
2. **OJT Schedule (`/ojt/`):**
   - Shows **all active semesters** in the semester dropdown (with batch label); defaults to the first semester with OJT sections (`SEM 5`). Semesters without OJT sections display a direct link to `/setup/?tab=sections`.
   - Dedicated **`A1–A5`** view for **`4:00 PM – 6:00 PM IST`** with fixed tracks: **Mon** DSA · **Tue** System Design · **Wed** Computer Fundamentals · **Thu** Project Evaluation · **Fri** Communication Session.
   - **Full Parity with Main:** Includes **`Insert Guest Session / Event (OJT)`** (scopes: `All OJT Sections`, `All OJT Sections Across All Semesters`, or specific `A1–A5`), **`Bulk Holiday Shift Preview`**, and inline **`FREE`** slot actions. Marking a slot free, pulling forward, editing, or inserting an event keeps you on the OJT grid.
   - **Holiday Sync:** Any holiday marked for a semester applies to **both Main classes and OJT (`A1–A5`)** on that date.
   - **Primary-Only Rule:** Secondary mentor swaps are disabled — if a mentor is absent, **Merge** into another `A1–A5` group, **Mark Free**, or reassign via **Manual Edit**.
3. **Syllabus Bulk Import (`/curriculum/import/`):** Upload hierarchical CSV/JSON syllabi per subject.
4. **Exports:** Click **CSV** or **PDF** in the grid toolbar to export weekly or full-semester schedules.

### 3. Roles & Default Logins
| Role | Username | Password | Access |
| --- | --- | --- | --- |
| Admin | `admin` | `admin123` | Full setup, overrides, bulk re-projection, `/admin/` |
| Academic Ops | `ops` | `ops123` | Setup, daily scheduling, leaves, merges, events, free slots |
| Mentor | `mentor` | `mentor123` | View own schedule |
| Student | `student` | `student123` | Read-only section timetable |

---

## Required Data Files & Schema (`ops_onboarding_sample/`)

Keep exact headers. Dates = `YYYY-MM-DD`, times = `HH:MM` (24-hr IST). Single campus defaults to `MAIN`.

| Step | File | Exact Columns | Notes |
| --- | --- | --- | --- |
| 1 | `batches.csv` | `code,start_year,end_year` | Unique `code` (e.g. `BTECH-2026-AIML`); `end_year >= start_year` |
| 2 | `semesters.csv` | `batch_code,number,label` | Unique `(batch_code, number)`; keep each `label` unique |
| 3 | `academic_calendar.csv` | `semester_label,start_date,end_date,working_weekdays` | JSON list e.g. `"[0,1,2,3,4]"` (`0=Mon`) |
| 4 | `bell_slots.csv` | `semester_label,slot_index,label,start_time,end_time,slot_type,slot_weight` | `CLASS`/`BREAK`/`LUNCH`; include `OJT Session` (`16:00–18:00`, `2.00`) |
| 5 | `holidays.csv` | `semester_label,date,name,holiday_type` | `GAZETTED` \| `COLLEGE` \| `EXAM`; applies to Main & OJT |
| 6 | `rooms.csv` | `code,name,capacity,is_lab,is_active` | Unique `code`, `capacity > 0` |
| 7 | `sections.csv` | `semester_label,code,section_type,strength,default_room_code` | `MAIN` (`A,B`) \| `OJT` (`A1–A5`); don't share rooms across simultaneous sections |
| 8 | `mentors.csv` | `employee_code,full_name,email,mentor_type,max_daily_slots` | `INTERNAL` \| `EXTERNAL` |
| 9 | `subjects.csv` | `code,name,syllabus_version,default_slot_weight,requires_lab` | Unique `(code, syllabus_version)`; include `OJT-DSA`, `OJT-SD`, `OJT-CF`, `OJT-PROJ`, `OJT-COMM` |
| 10 | `semester_subjects.csv` | `semester_label,subject_code,is_synchronized,sync_group_key,weekly_slot_quota,preferred_block_size` | Sync subjects need distinct primary mentors per section |
| 11 | `faculty_mappings.csv` | `semester_label,section_code,subject_code,mapping_mode,primary_mentor_codes,secondary_mentor_codes,allow_secondary` | `SINGLE_PRIMARY` \| `CO_PRIMARY`; quote comma-separated codes (`"M-1,M-2"`); legacy single columns (`primary_mentor_code`, `co_primary_internal_code`, `co_primary_external_code`) still supported; `allow_secondary=false` for OJT |
| 12 | `syllabi/<CODE>.csv` | `module_code,module_title,module_order,sub_module_code,sub_module_title,sub_module_order,slot_weight,is_co_primary_splittable` | Supports fractional weights (`0.50`, `1.00`, `2.00`) |

*Optional Ops templates included in `ops_onboarding_sample/`:* `users.csv`, `events_sample.csv`, `mentor_leaves_sample.csv`. Full guide: [OPS_ONBOARDING_GUIDE.md](ops_onboarding_sample/OPS_ONBOARDING_GUIDE.md).

---

## Quick Start & Key Commands

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate

# Load onboarding dataset & generate baseline schedule (Main A/B + OJT A1–A5)
python manage.py import_real_data --data-dir ops_onboarding_sample --reset

# Run locally (LAN-shareable)
python manage.py runserver 0.0.0.0:8000

# Run tests / 30-day rolling cleanup
pytest -q
python manage.py purge_old_history
```

## Non-Negotiable Safeguards
- **No Double-Booking:** Database integrity constraints/triggers and `MentorAvailabilityIndex` / `RoomAvailabilityIndex` block overlapping mentor, room, or section slots across all semesters.
- **PostgreSQL Safe Locking:** `core/db.py` uses `select_for_update(of=("self",))` so row locks work identically on Neon PostgreSQL and SQLite.
- **Past-Date Immutability:** Overrides and moves never alter past or `DELIVERED` dates.
- **Audited Changes:** Manual edits, leaves, moves, and events write to `AuditLog` (30-day rolling retention).
- **Timezone:** Stored as `YYYY-MM-DD`, rendered in **IST (`UTC+05:30`)**.

## Key URLs
`/` Timetable · `/ojt/` OJT (`A1–A5`, 4–6 PM) · `/setup/` Master Data Setup (Steps 1–12 + Generate Baseline) · `/curriculum/import/` Syllabus Bulk Upload · `/api/docs/` Swagger UI · `/admin/` Django Admin

## Production Deployment (Vercel + Neon PostgreSQL)
- Configured via `vercel.json`, `config/settings/vercel.py`, and `pyproject.toml` (Vercel Python runtime installs from `pyproject.toml`).
- Set **`DATABASE_URL`** in Vercel → Project → Settings → Environment Variables pointing to your **Neon PostgreSQL** database so all edits, events, leaves, free slots, and setup records persist permanently across cold starts.
- Every push to `main` triggers an automatic production deploy to https://automate-scheduling.vercel.app/.
