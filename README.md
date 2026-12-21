# TimeGrid — Automated B.Tech Timetable & Syllabus Tracking Engine

An automated academic scheduling and syllabus tracking platform built with **Django 5.2**, **SQLite (WAL + integrity triggers)**, **HTMX**, **Alpine.js**, **Tailwind CSS**, and **Django REST Framework**.

## Key Features

- **Baseline Semester Generator** — Generates full week-by-week timetables across parallel B.Tech sections while respecting working days, holidays, breaks/lunch windows, fractional slot weights (`0.50`, `1.00`, `2.00`), and room/mentor availability.
- **Interactive Timetable UI** — Obsidian black & yellow `TIMEGRID` theme with:
  - **Week Selector Dropdown** (`All Weeks` or any individual week `W1..WN`)
  - **Master Matrix** (multi-section weekly grid) and **Single Section** weekly view
  - **Slot Inspector Drawer** for live edits, mentor swaps/merges, and delivery tracking
- **Live Operations & Disruption Handling**
  - Leave resolution (swap to secondary mentor or merge with a parallel section) + automatic merge fallback
  - Same-day ad-hoc industry/guest session insertion with auto-cancel & FIFO syllabus shifting
  - Bulk holiday/extended-leave re-projection with dry-run diff preview & Admin confirmation
  - Weekly **Co-Primary (`INTERNAL` + `EXTERNAL`)** topic bifurcation workflow
- **Progress Analytics (`/dashboard/`)** — Planned vs. Delivered completion tracking with **Weekly Progress**, **By Section**, **By Subject**, **Section × Subject**, and **By Module** views plus Semester/Section/Subject filters.
- **RBAC Security** — Four roles (`Admin`, `Academic Ops`, `Mentor`, `Student`) with 403 audit logging.
- **Exports & API** — CSV & PDF exports (WeasyPrint with ReportLab fallback), OpenAPI 3.0 schema & Swagger UI (`/api/docs/`), HMAC-signed webhooks, and rolling 30-day history/backup purge command (`purge_old_history`).

## Tech Stack

- **Backend:** Python 3.12, Django 5.2, DRF, `drf-spectacular`
- **Database:** SQLite (`WAL` mode, `BEGIN IMMEDIATE`, custom integrity triggers)
- **Frontend:** Django Templates, HTMX, Alpine.js, Tailwind CSS
- **Exports:** CSV + WeasyPrint / ReportLab PDF
- **Tests:** `pytest` & `pytest-django` (33 passing)

## Quick Start

```bash
# 1. Create and activate virtualenv
python3.12 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -e .

# 3. Apply migrations
python manage.py migrate

# 4. Load data (choose one)
python manage.py import_real_data --reset   # Real dataset from real_data/ CSVs
# OR
python manage.py seed_demo                 # Lightweight demo dataset

# 5. Run the local server
python manage.py runserver 127.0.0.1:8000
```

Open **http://127.0.0.1:8000/** in your browser.

### Default Login Accounts

| Role | Username | Password |
| --- | --- | --- |
| Admin | `admin` | `admin123` |
| Academic Ops | `ops` | `ops123` |
| Mentor | `mentor` | `mentor123` |
| Student | `student` | `student123` |

## Project Structure

```text
├── academics/       # Campus, Batch, Semester, AcademicCalendar, BellSlot, Holiday, Room, Section, Mentor
├── accounts/        # Custom User model, RBAC groups & permission mixins
├── api/             # DRF endpoints, OpenAPI schema & Swagger UI
├── config/          # Django settings (base, local, test) & URL routing
├── core/            # SQLite PRAGMAs/locking, IST time helpers, CSV utilities
├── curriculum/      # Subject, hierarchical SyllabusNode & CSV/JSON ingestion
├── operations/      # Leaves, events, co-primary plans, re-projections, AuditLog, webhooks & retention
├── real_data/       # Single-campus CSV dataset & 14 subject syllabus CSVs
├── scheduling/      # Baseline generator, conflicts, analytics, exports, views & management commands
├── templates/       # Black & yellow TimeGrid UI templates
└── tests/           # Phase 1–4 pytest test suite
```

## Key URLs

- `/` — Timetable (Week selector, All Weeks, Single Week Matrix, Single Section)
- `/dashboard/` — Syllabus Progress & Weekly/Bifurcated Analytics
- `/coprimary/` — Weekly Co-Primary Topic Bifurcation
- `/curriculum/import/` — CSV/JSON Hierarchical Syllabus Upload
- `/api/docs/` — Swagger UI (OpenAPI 3.0)
- `/admin/` — Django Admin

## Running Tests & Maintenance

```bash
# Run full test suite
pytest -q

# Purge audit/operational logs & backups older than 30 days
python manage.py purge_old_history
```
