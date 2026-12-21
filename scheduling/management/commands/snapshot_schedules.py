"""Capture one daily schedule snapshot per active semester.

Suggested cron:

    30 1 * * * cd /app && python manage.py snapshot_schedules
"""

from django.core.management.base import BaseCommand

from academics.models import Semester
from core.time_utils import ist_today
from scheduling.models import ScheduleSlot, ScheduleSnapshot
from scheduling.presenters import semester_slot_counts


class Command(BaseCommand):
    help = "Store a compact daily snapshot of each active semester schedule."

    def handle(self, *args, **options):
        today = ist_today()
        created = 0
        skipped = 0
        for semester in Semester.objects.filter(is_active=True):
            already = ScheduleSnapshot.objects.filter(
                semester=semester,
                snapshot_type=ScheduleSnapshot.SnapshotType.DAILY,
                created_at__date=today,
            ).exists()
            if already:
                skipped += 1
                continue
            slots = list(
                ScheduleSlot.objects.filter(semester=semester)
                .order_by("date", "start_minute", "section__code")
                .values(
                    "id",
                    "date",
                    "slot_index",
                    "section__code",
                    "subject__code",
                    "status",
                    "assigned_mentor_id",
                )[:5000]
            )
            for row in slots:
                row["date"] = row["date"].isoformat()
            ScheduleSnapshot.objects.create(
                semester=semester,
                snapshot_type=ScheduleSnapshot.SnapshotType.DAILY,
                version=semester.schedule_version,
                payload={"by_status": semester_slot_counts(semester), "slots": slots},
            )
            created += 1
        self.stdout.write(f"Daily snapshots created={created} skipped={skipped}")
