"""POST pending webhook deliveries. Suggested cron: every 5 minutes.

    */5 * * * * cd /app && python manage.py dispatch_webhooks
"""

from django.core.management.base import BaseCommand

from operations.services.webhooks import dispatch_pending_webhooks


class Command(BaseCommand):
    help = "Deliver pending webhook outbox rows to subscribed endpoints."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=50)

    def handle(self, *args, **options):
        result = dispatch_pending_webhooks(limit=options["limit"])
        self.stdout.write(
            f"Webhooks sent={result['sent']} retried={result['retried']} "
            f"failed={result['failed']} considered={result['considered']}"
        )
