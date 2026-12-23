from django.db import migrations

from scheduling.migrations import __name__ as _pkg  # noqa: F401
from importlib import import_module

_mig0002 = import_module("scheduling.migrations.0002_sqlite_integrity_triggers")


def restore_triggers(apps, schema_editor):
    if schema_editor.connection.vendor != "sqlite":
        return
    for stmt in _mig0002.DROP_STATEMENTS:
        schema_editor.execute(stmt)
    for stmt in _mig0002.TRIGGER_STATEMENTS:
        schema_editor.execute(stmt)


class Migration(migrations.Migration):
    dependencies = [
        ("scheduling", "0004_facultymapping_allow_secondary"),
    ]

    operations = [
        migrations.RunPython(restore_triggers, migrations.RunPython.noop),
    ]
