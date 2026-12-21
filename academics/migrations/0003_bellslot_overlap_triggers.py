from django.db import migrations

TRIGGER_STATEMENTS = [
    """
    CREATE TRIGGER trg_bellslot_no_overlap_insert
    BEFORE INSERT ON academics_bellslot
    WHEN EXISTS (
        SELECT 1 FROM academics_bellslot
        WHERE calendar_id = NEW.calendar_id
          AND id != COALESCE(NEW.id, -1)
          AND start_minute < NEW.end_minute
          AND end_minute > NEW.start_minute
    )
    BEGIN
        SELECT RAISE(ABORT, 'BellSlot time window overlaps an existing slot in this calendar');
    END;
    """,
    """
    CREATE TRIGGER trg_bellslot_no_overlap_update
    BEFORE UPDATE OF calendar_id, start_minute, end_minute ON academics_bellslot
    WHEN EXISTS (
        SELECT 1 FROM academics_bellslot
        WHERE calendar_id = NEW.calendar_id
          AND id != COALESCE(NEW.id, -1)
          AND start_minute < NEW.end_minute
          AND end_minute > NEW.start_minute
    )
    BEGIN
        SELECT RAISE(ABORT, 'BellSlot time window overlaps an existing slot in this calendar');
    END;
    """,
]

DROP_STATEMENTS = [
    "DROP TRIGGER IF EXISTS trg_bellslot_no_overlap_insert;",
    "DROP TRIGGER IF EXISTS trg_bellslot_no_overlap_update;",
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
        ("academics", "0002_initial"),
    ]

    operations = [
        migrations.RunPython(create_triggers, drop_triggers),
    ]
