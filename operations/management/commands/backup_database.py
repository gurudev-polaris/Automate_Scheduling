"""Daily logical backup retained by purge_old_history.

Suggested cron:

    0 2 * * * cd /app && python manage.py backup_database
"""

from django.core.management.base import BaseCommand

from operations.services.retention import backup_database


class Command(BaseCommand):
    help = "Write a timestamped database backup into BACKUP_DIR."

    def handle(self, *args, **options):
        path = backup_database()
        self.stdout.write(f"Backup written to {path}")
