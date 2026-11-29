"""
Send waiting EasyFix Marketplace webhooks (retries with backoff).

Run every minute by a systemd timer (see marketplace_link/deploy/). Safe to run
while the web app also sends: every event is claimed before it is sent.

    python manage.py marketplace_send_outbox            # one pass
    python manage.py marketplace_send_outbox --loop 30  # keep running, a pass every 30 s
"""
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from marketplace_link.outbox import send_due


class Command(BaseCommand):
    help = "Send waiting EasyFix Marketplace webhooks (with retry/backoff)."

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, help="Repeat every N seconds instead of exiting.")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            result = send_due()
            if options["verbosity"] > 1 or any(result.values()):
                self.stdout.write(f"marketplace outbox: {result['sent']} sent, "
                                  f"{result['failed']} failed (will retry), {result['refused']} refused")
            if not options["loop"]:
                return
            time.sleep(max(options["loop"], 5))
