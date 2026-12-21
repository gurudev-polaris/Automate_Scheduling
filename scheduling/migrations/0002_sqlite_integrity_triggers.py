from django.db import migrations

TRIGGER_STATEMENTS = [
    # Mentor time overlap (Invariant #1)
    """
    CREATE TRIGGER trg_slot_mentor_no_overlap_insert
    BEFORE INSERT ON scheduling_scheduleslot
    WHEN NEW.assigned_mentor_id IS NOT NULL
      AND NEW.merged_into_slot_id IS NULL
      AND NEW.status IN ('PLANNED', 'DELIVERED', 'EVENT')
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE assigned_mentor_id = NEW.assigned_mentor_id
            AND date = NEW.date
            AND merged_into_slot_id IS NULL
            AND status IN ('PLANNED', 'DELIVERED', 'EVENT')
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Mentor time overlap detected');
    END;
    """,
    """
    CREATE TRIGGER trg_slot_mentor_no_overlap_update
    BEFORE UPDATE OF assigned_mentor_id, date, start_minute, end_minute, merged_into_slot_id, status
    ON scheduling_scheduleslot
    WHEN NEW.assigned_mentor_id IS NOT NULL
      AND NEW.merged_into_slot_id IS NULL
      AND NEW.status IN ('PLANNED', 'DELIVERED', 'EVENT')
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE assigned_mentor_id = NEW.assigned_mentor_id
            AND date = NEW.date
            AND merged_into_slot_id IS NULL
            AND status IN ('PLANNED', 'DELIVERED', 'EVENT')
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Mentor time overlap detected');
    END;
    """,
    # Room time overlap
    """
    CREATE TRIGGER trg_slot_room_no_overlap_insert
    BEFORE INSERT ON scheduling_scheduleslot
    WHEN NEW.room_id IS NOT NULL
      AND NEW.merged_into_slot_id IS NULL
      AND NEW.status IN ('PLANNED', 'DELIVERED', 'EVENT')
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE room_id = NEW.room_id
            AND date = NEW.date
            AND merged_into_slot_id IS NULL
            AND status IN ('PLANNED', 'DELIVERED', 'EVENT')
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Room time overlap detected');
    END;
    """,
    """
    CREATE TRIGGER trg_slot_room_no_overlap_update
    BEFORE UPDATE OF room_id, date, start_minute, end_minute, merged_into_slot_id, status
    ON scheduling_scheduleslot
    WHEN NEW.room_id IS NOT NULL
      AND NEW.merged_into_slot_id IS NULL
      AND NEW.status IN ('PLANNED', 'DELIVERED', 'EVENT')
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE room_id = NEW.room_id
            AND date = NEW.date
            AND merged_into_slot_id IS NULL
            AND status IN ('PLANNED', 'DELIVERED', 'EVENT')
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Room time overlap detected');
    END;
    """,
    # Section active time overlap (CANCELLED_BY_EVENT excluded so history stays alongside EVENT row)
    """
    CREATE TRIGGER trg_slot_section_no_overlap_insert
    BEFORE INSERT ON scheduling_scheduleslot
    WHEN NEW.status != 'CANCELLED_BY_EVENT'
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE section_id = NEW.section_id
            AND date = NEW.date
            AND status != 'CANCELLED_BY_EVENT'
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Section time overlap detected');
    END;
    """,
    """
    CREATE TRIGGER trg_slot_section_no_overlap_update
    BEFORE UPDATE OF section_id, date, start_minute, end_minute, status
    ON scheduling_scheduleslot
    WHEN NEW.status != 'CANCELLED_BY_EVENT'
      AND EXISTS (
          SELECT 1 FROM scheduling_scheduleslot
          WHERE section_id = NEW.section_id
            AND date = NEW.date
            AND status != 'CANCELLED_BY_EVENT'
            AND id != COALESCE(NEW.id, -1)
            AND start_minute < NEW.end_minute
            AND end_minute > NEW.start_minute
      )
    BEGIN
        SELECT RAISE(ABORT, 'Section time overlap detected');
    END;
    """,
    # FacultyMapping co-primary mentor types (INTERNAL + EXTERNAL)
    """
    CREATE TRIGGER trg_facmap_coprimary_types_insert
    BEFORE INSERT ON scheduling_facultymapping
    WHEN NEW.mapping_mode = 'CO_PRIMARY'
      AND (
          NOT EXISTS (
              SELECT 1 FROM academics_mentor
              WHERE id = NEW.co_primary_internal_id AND mentor_type = 'INTERNAL'
          )
          OR NOT EXISTS (
              SELECT 1 FROM academics_mentor
              WHERE id = NEW.co_primary_external_id AND mentor_type = 'EXTERNAL'
          )
      )
    BEGIN
        SELECT RAISE(ABORT, 'Co-primary internal/external mentor types mismatch');
    END;
    """,
    """
    CREATE TRIGGER trg_facmap_coprimary_types_update
    BEFORE UPDATE OF mapping_mode, co_primary_internal_id, co_primary_external_id
    ON scheduling_facultymapping
    WHEN NEW.mapping_mode = 'CO_PRIMARY'
      AND (
          NOT EXISTS (
              SELECT 1 FROM academics_mentor
              WHERE id = NEW.co_primary_internal_id AND mentor_type = 'INTERNAL'
          )
          OR NOT EXISTS (
              SELECT 1 FROM academics_mentor
              WHERE id = NEW.co_primary_external_id AND mentor_type = 'EXTERNAL'
          )
      )
    BEGIN
        SELECT RAISE(ABORT, 'Co-primary internal/external mentor types mismatch');
    END;
    """,
]

DROP_STATEMENTS = [
    "DROP TRIGGER IF EXISTS trg_slot_mentor_no_overlap_insert;",
    "DROP TRIGGER IF EXISTS trg_slot_mentor_no_overlap_update;",
    "DROP TRIGGER IF EXISTS trg_slot_room_no_overlap_insert;",
    "DROP TRIGGER IF EXISTS trg_slot_room_no_overlap_update;",
    "DROP TRIGGER IF EXISTS trg_slot_section_no_overlap_insert;",
    "DROP TRIGGER IF EXISTS trg_slot_section_no_overlap_update;",
    "DROP TRIGGER IF EXISTS trg_facmap_coprimary_types_insert;",
    "DROP TRIGGER IF EXISTS trg_facmap_coprimary_types_update;",
]


def create_triggers(apps, schema_editor):
    if schema_editor.connection.vendor != "sqlite":
        return
    for sql in TRIGGER_STATEMENTS:
        schema_editor.execute(sql)


def drop_triggers(apps, schema_editor):
    if schema_editor.connection.vendor != "sqlite":
        return
    for sql in DROP_STATEMENTS:
        schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("scheduling", "0001_initial"),
        ("academics", "0003_bellslot_overlap_triggers"),
    ]

    operations = [
        migrations.RunPython(create_triggers, drop_triggers),
    ]
