"""Run every few seconds. Send the activity webhook deliveries that are due:
the retries of ones that failed, and any that no worker took up."""

from typing import Any

from typing_extensions import override

from zerver.lib.activity_webhook import send_due_deliveries
from zerver.lib.management import ZulipBaseCommand


class Command(ZulipBaseCommand):
    help = "Send the activity webhook deliveries that are due."

    @override
    def handle(self, *args: Any, **options: Any) -> None:
        self.stdout.write(f"Tried {send_due_deliveries()} delivery(ies).")
