# Academic Ops Onboarding Data Pack (`ops_onboarding_sample/`)

This folder contains **complete, conflict-free dummy/sample CSV files** structured from your workbook to match **every functional & non-functional requirement** of **TimeGrid**.

- **Sections:** Standardized to **`A`, `B`, `C`** across **all 3 semesters** (9 sections total).
- **Calendar:** Active 20-week window (`2026-12-14` → `2027-04-30`) with real gazetted/college holidays so today (`2026-12-22`) opens directly onto populated working classes.
- **Mentors & Sync:** Includes distinct primary mentors for synchronized parallel subjects (`MATH2` in Sem 3, `DSA` in Sem 1), `CO_PRIMARY` pairs (`INTERNAL` + `EXTERNAL`) for `DLGA` and `PSCT`, and a backup substitute pool (`M-SUB-1..3`).
- **Single Campus Note:** No `campuses.csv` is required — the platform defaults to a single campus (`MAIN`).

---

## 1. Master Setup CSVs (Required to Generate Timetables)

| File | Purpose | Key Format / Validation Rules |
| --- | --- | --- |
| `batches.csv` | Cohort/batch years (`BTECH-2024`, `BTECH-2025`, `BTECH-2026`) | `end_year >= start_year` |
| `semesters.csv` | Active semesters | `number` (`1–12`), unique `(batch_code, number)` |
| `academic_calendar.csv` | Semester start/end dates & working weekdays | Dates `YYYY-MM-DD`; `working_weekdays` JSON list (`0=Mon .. 6=Sun`) |
| `bell_slots.csv` | Daily class periods, breaks & lunch windows (IST) | `HH:MM` 24-hour; `slot_type` = `CLASS` \| `BREAK` \| `LUNCH` \| `BUFFER`; `BREAK`/`LUNCH` must have `slot_weight = 0.00` |
| `holidays.csv` | Gazetted holidays, college events & exam days | `YYYY-MM-DD`; `holiday_type` = `GAZETTED` \| `COLLEGE` \| `EXAM` |
| `rooms.csv` | Classrooms, labs & auditoriums | Unique `code`; `capacity > 0`; `is_lab` = `true`/`false` *(placeholder capacities — replace with real numbers)* |
| `sections.csv` | Parallel sections per semester | `strength > 0`; `default_room_code` must exist in `rooms.csv` |
| `mentors.csv` | All internal & external faculty | Unique `employee_code`; `mentor_type` = `INTERNAL` \| `EXTERNAL`; `max_daily_slots >= 1` *(emails are sample placeholders)* |
| `subjects.csv` | Subject master catalog | Unique `code`; `default_slot_weight` (`0.50`, `1.00`, `2.00`, etc.) |
| `semester_subjects.csv` | Subjects offered per semester & weekly quotas | `is_synchronized` = `true`/`false` *(sync subjects require distinct primary mentors per parallel section)* |
| `faculty_mappings.csv` | Links `(Section, Subject)` to mentors | `mapping_mode` = `SINGLE_PRIMARY` (needs `primary_mentor_code`) OR `CO_PRIMARY` (needs both `INTERNAL` + `EXTERNAL` codes); quote multi-value `secondary_mentor_codes` like `"M-A,M-B"` |

---

## 2. Hierarchical Syllabus CSVs (`syllabi/*.csv`)

One CSV per subject inside `syllabi/<SUBJECT_CODE>.csv` (14 included).

Required columns:
```text
module_code,module_title,module_order,sub_module_code,sub_module_title,sub_module_order,slot_weight,is_co_primary_splittable
```
- Supports fractional/integer `slot_weight` (`0.50`, `1.00`, `1.50`, `2.00`, etc., max 2 decimals).
- `is_co_primary_splittable` = `true` for co-taught subjects (`DLGA`, `PSCT`).

---

## 3. Operational & RBAC Sample CSVs (Templates for Day-to-Day Ops)

| File | Purpose | Notes |
| --- | --- | --- |
| `users.csv` | Optional user logins & roles | `role` = `ADMIN` \| `ACADEMIC_OPS` \| `MENTOR` \| `STUDENT` |
| `events_sample.csv` | Guest lectures / industry sessions / college events | Shows `target_scope` (`ALL_CAMPUS` \| `ALL_SEMESTER` \| `SELECTED`), `recurrence_mode` (`NONE` \| `DAILY` \| `WEEKLY`), `displacement_strategy` (`SHIFT_TO_DATE` \| `SHIFT_FORWARD` \| `FREE_SLOT` \| `EXTEND_CALENDAR`) |
| `mentor_leaves_sample.csv` | Sample mentor leaves & resolution preference | `preferred_resolution` = `SWAP` \| `MERGE` \| `AUTO` |

---

## 4. Non-Functional Rules Built Into This Schema
- **No Double-Booking:** SQLite integrity triggers prevent overlapping mentor, room, or section bookings.
- **Timezone Safety:** All calendar dates stored as `YYYY-MM-DD`; all slot times displayed in **IST (`UTC+05:30`)**.
- **Past-Date Immutability:** Overrides, leaves, and re-projections only alter future un-taught slots.
- **Rolling 30-Day Retention:** Operational logs and backups are purged after 30 days via `python manage.py purge_old_history`.

---

## 5. How to Load This Folder Into TimeGrid
```bash
python manage.py import_real_data --data-dir ops_onboarding_sample --reset
```
Then open **http://127.0.0.1:8000/** and sign in with:
- `admin / admin123` (Admin)
- `ops / ops123` (Academic Ops)
- `mentor / mentor123` (Mentor)
- `student / student123` (Student)

---

## 6. Placeholder Fields Ops Must Replace Before Go-Live
- **Room capacities & lab flags** in `rooms.csv`
- **Real mentor email addresses, `INTERNAL`/`EXTERNAL` tags, and `max_daily_slots`** in `mentors.csv`
- **Exact bell slot start/end times, breaks, and lunch window** in `bell_slots.csv`
- **Distinct primary mentors** for any subject marked `is_synchronized = true` in `semester_subjects.csv`
- **Real user accounts** in `users.csv` (if staff/students will log in)
