from django.db import connection
from django.db.backends.signals import connection_created
from django.dispatch import receiver


@receiver(connection_created)
def configure_sqlite_pragmas(sender, connection, **kwargs):
    """Apply durability, integrity, and concurrency PRAGMAs on SQLite connections."""
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA foreign_keys = ON;")
        cursor.execute("PRAGMA busy_timeout = 5000;")
        # In-memory test databases cannot switch to WAL; file-backed DBs use WAL.
        db_name = str(connection.settings_dict.get("NAME", ""))
        if db_name and db_name != ":memory:" and "mode=memory" not in db_name:
            cursor.execute("PRAGMA journal_mode = WAL;")
            cursor.execute("PRAGMA synchronous = NORMAL;")


def lock_rows(queryset, order_by=("pk",)):
    """Portable row-locking helper.

    On PostgreSQL this acquires row locks via SELECT ... FOR UPDATE in deterministic
    order. On SQLite, write serialization is enforced by BEGIN IMMEDIATE + WAL mode
    and database triggers, so FOR UPDATE is safely skipped.
    """
    ordered = queryset.order_by(*order_by)
    if connection.features.has_select_for_update:
        # of=("self",) prevents PostgreSQL FeatureNotSupported when querysets
        # include select_related() over nullable ForeignKeys (outer joins).
        return ordered.select_for_update(of=("self",))
    return ordered
