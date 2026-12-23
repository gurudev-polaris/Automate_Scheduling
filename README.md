# TimeGrid — Automated B.Tech Timetable & OJT Scheduling Engine

A Django 5.2 + SQLite + HTMX/Alpine.js/Tailwind scheduling platform for **Main Classes (`A`, `B`, `09:30–16:00 IST`)** and **On-Job Training / OJT (`A1–A5`, `16:00–18:00 IST`, primary-mentors only)** — single campus (`MAIN`, no `campuses.csv` needed).

---

## Standard Operating Procedure (SOP)

### 1. Daily Ops Workflow
1. **Main Timetable (`/`):**
   - Switch **Semester**, **Week** dropdown, and views (**`All Weeks`**, **`3 Weeks`** Prev/Current/Upcoming, **`Single Week`**, **`Single Section`**).
   - **Mentor Colors:** Every mentor has a consistent color + legend below the grid; `Time IST` stays pinned on the left when scrolling.
   - **Leave Handling:** Click a class → choose **`Swap to Secondary`** or **`Merge Section`** (audited).
   - **Free Slots & Rescheduling:** Click a class → **`Mark as Free Slot`** (releases mentor/room). Drag & drop any class onto a **`Free`** slot across any week — **merged guest sections move automatically with their host**. Dropping onto an occupied slot is blocked.
   - **Guest Session / Event:** Use **`Insert Guest Session / Event`** (1-day, pick `All Semesters`, `Current Semester`, or specific sections). Live check detects free vs. occupied slots:
     - **Free slot:** Inserts immediately.
     - **Occupied slot:** Choose **`Specific date & time`** (popup blocks occupied targets) or **`Automatic`** (moves to the first open future slot, extending `end_date` with a persistent dashboard **`ALERT`**).
     - Click any yellow **`EVENT`** block to update title, type, speaker, room, date, start/end time, or attending sections.
2. **OJT Schedule (`/ojt/`):**
   - Dedicated **`A1–A5`** view for **`4:00 PM – 6:00 PM IST`** with fixed tracks: **Mon** DSA · **Tue** System Design · **Wed** Computer Fundamentals · **Thu** Project Evaluation · **Fri** Communication Session.
   - **Primary-Only Rule:** Secondary mentor swaps are disabled — if a mentor is absent, **Merge** into another `A1–A5` group, **Mark Free**, or reassign via **Manual Edit**.
3. **Co-Primary Splits (`/coprimary/`):** Confirm weekly `INTERNAL` vs. `EXTERNAL` mentor assignments for co-taught subjects (`DLGA`, `PSCT`).
4. **Syllabus Import (`/curriculum/import/`):** Upload hierarchical CSV/JSON syllabi per subject.
5. **Exports:** Click **CSV** or **PDF** in the grid toolbar to export weekly or full-semester schedules.

### 2. Roles & Default Logins
| Role | Username | Password | Access |
| --- | --- | --- | --- |
| Admin | `admin` | `admin123` | Full config, overrides, bulk re-projection, `/admin/` |
| Academic Ops | `ops` | `ops123` | Daily scheduling, leaves, merges, events, free slots |
| Mentor | `mentor` | `mentor123` | View own schedule & co-primary splits |
| Student | `student` | `student123` | Read-only section timetable |

---

## Required Data Files & Schema (`ops_onboarding_sample/`)

Keep exact headers. Dates = `YYYY-MM-DD`, times = `HH:MM` (24-hr IST). Single campus defaults to `MAIN`.

| File | Exact Columns | Notes |
| --- | --- | --- |
| `batches.csv` | `code,start_year,end_year` | `end_year >= start_year` |
| `semesters.csv` | `batch_code,number,label` | Unique `(batch_code, number)` |
| `academic_calendar.csv` | `semester_label,start_date,end_date,working_weekdays` | JSON list e.g. `"[0,1,2,3,4]"` (`0=Mon`) |
| `bell_slots.csv` | `semester_label,slot_index,label,start_time,end_time,slot_type,slot_weight` | `CLASS`/`BREAK`/`LUNCH`; include `OJT Session` (`16:00–18:00`, `2.00`) |
| `holidays.csv` | `semester_label,date,name,holiday_type` | `GAZETTED` \| `COLLEGE` \| `EXAM` |
| `rooms.csv` | `code,name,capacity,is_lab,is_active` | Unique `code`, `capacity > 0` |
| `sections.csv` | `semester_label,code,section_type,strength,default_room_code` | `section_type` = `MAIN` (`A,B`) \| `OJT` (`A1–A5`) |
| `mentors.csv` | `employee_code,full_name,email,mentor_type,max_daily_slots` | `INTERNAL` \| `EXTERNAL` |
| `subjects.csv` | `code,name,syllabus_version,default_slot_weight,requires_lab` | Include `OJT-DSA`, `OJT-SD`, `OJT-CF`, `OJT-PROJ`, `OJT-COMM` |
| `semester_subjects.csv` | `semester_label,subject_code,is_synchronized,sync_group_key,weekly_slot_quota,preferred_block_size` | Sync subjects need distinct primary mentors per section |
| `faculty_mappings.csv` | `semester_label,section_code,subject_code,mapping_mode,primary_mentor_code,co_primary_internal_code,co_primary_external_code,secondary_mentor_codes,allow_secondary` | `SINGLE_PRIMARY` \| `CO_PRIMARY`; set `allow_secondary=false` for OJT; quote multi-value secondaries (`"M-1,M-2"`) |
| `syllabi/<CODE>.csv` | `module_code,module_title,module_order,sub_module_code,sub_module_title,sub_module_order,slot_weight,is_co_primary_splittable` | Supports fractional weights (`0.50`, `1.00`, `2.00`) |

*Optional Ops templates included in `ops_onboarding_sample/`:* `users.csv`, `events_sample.csv`, `mentor_leaves_sample.csv`. Full guide: [OPS_ONBOARDING_GUIDE.md](ops_onboarding_sample/OPS_ONBOARDING_GUIDE.md).

---

## Quick Start & Key Commands

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate

# Load onboarding dataset (Main A/B + OJT A1–A5)
python manage.py import_real_data --data-dir ops_onboarding_sample --reset

# Run locally (LAN-shareable)
python manage.py runserver 0.0.0.0:8000

# Run tests / 30-day rolling cleanup
pytest -q
python manage.py purge_old_history
```

## Non-Negotiable Safeguards
- **No Double-Booking:** SQLite integrity triggers block overlapping mentor, room, or section slots.
- **Past-Date Immutability:** Overrides and moves never alter past dates.
- **Audited Changes:** Manual edits, leaves, moves, and events write to `AuditLog` (30-day rolling retention).
- **Timezone:** Stored as `YYYY-MM-DD`, rendered in **IST (`UTC+05:30`)**.

## Key URLs
`/` Timetable · `/ojt/` OJT (`A1–A5`, 4–6 PM) · `/coprimary/` Co-Primary Splits · `/curriculum/import/` Syllabus Upload · `/api/docs/` Swagger UI · `/admin/` Django Admin

> **Deployment Note:** Configured for Vercel via `vercel.json` + `config/settings/vercel.py` (uses `seed_db.sqlite3` copied to `/tmp/db.sqlite3` — ephemeral on serverless cold starts; connect PostgreSQL for permanent cloud writes).
