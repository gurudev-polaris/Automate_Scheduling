"""Delete audit logs, delivery logs, snapshots, webhook deliveries, and backups older than 30 days.

Suggested cron (daily, after the backup job):

    15 2 * * * cd /app && python manage.py purge_old_history
"""

from django.core.management.base import BaseCommand

from operations.services.retention import purge_old_history


class Command(BaseCommand):
    help = "Purge schedule history and backup files older than the rolling retention window."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Retention window in days (defaults to settings.RETENTION_DAYS).",
        )

    def handle(self, *args, **options):
        counts = purge_old_history(retention_days=options["days"])
        self.stdout.write(
            "Purged "
            f"audit_logs={counts['audit_logs']} "
            f"delivery_logs={counts['delivery_logs']} "
            f"snapshots={counts['schedule_snapshots']} "
            f"webhook_deliveries={counts['webhook_deliveries']} "
            f"backup_files={counts['backup_files']} "
            f"cutoff={counts['cutoff']}"
        )
