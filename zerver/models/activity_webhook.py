"""Outbox of the activity webhook: one row for each thing that happened to
the configured member and that is sent to an outside service."""

from django.db import models
from django.utils.timezone import now as timezone_now

from zerver.models.messages import Message
from zerver.models.realms import Realm
from zerver.models.tasks import Task
from zerver.models.users import UserProfile

ACTIVITY_WEBHOOK_EVENTS = ["mention", "dm", "task_assigned", "card_mention", "reply"]


class ActivityWebhookDelivery(models.Model):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    STATUSES = [PENDING, SENT, FAILED]

    realm = models.ForeignKey(Realm, on_delete=models.CASCADE)
    # The member whose activity this is, the one the webhook is for.
    # manage.py delete_realm removes UserProfile rows without knowing this
    # table exists, so the reference carries no database-level constraint.
    user = models.ForeignKey(
        UserProfile, on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    event = models.CharField(
        max_length=20, choices=[(value, value) for value in ACTIVITY_WEBHOOK_EVENTS]
    )
    # Retention removes Message rows, and a card can be deleted, without
    # knowing this table exists. A delivery outlives both as a record of what
    # was sent, so neither reference has a constraint or a cascade, which
    # would also cost deleting messages a query.
    message = models.ForeignKey(
        Message, on_delete=models.DO_NOTHING, null=True, db_constraint=False, related_name="+"
    )
    task = models.ForeignKey(
        Task, on_delete=models.DO_NOTHING, null=True, db_constraint=False, related_name="+"
    )
    # Names the thing that happened: "m<message id>", or "n<id of the
    # TaskNotification>" for a card, so that two mentions on one card, or
    # a card handed back to the same member, are separate deliveries.
    dedupe_key = models.CharField(max_length=40)
    payload = models.JSONField()
    status = models.CharField(
        max_length=10,
        choices=[(value, value) for value in STATUSES],
        db_default=PENDING,
        default=PENDING,
    )
    # Tries made so far, counting one that was started and never finished.
    attempts = models.PositiveSmallIntegerField(db_default=0, default=0)
    # When the next try is due. While a try is running, it is pushed out so
    # that nothing else picks the row up.
    next_attempt_at = models.DateTimeField(default=timezone_now)
    last_status_code = models.PositiveSmallIntegerField(null=True, default=None)
    # A short reason for the last failure. It never holds the URL or a
    # header of the request.
    last_error = models.CharField(max_length=200, db_default="", default="")
    # Set on the row that raised the "delivery failed" notice, which is sent
    # at most once an hour for the member.
    failure_notified_at = models.DateTimeField(null=True, default=None)
    date_created = models.DateTimeField(default=timezone_now)
    last_updated = models.DateTimeField(default=timezone_now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "event", "dedupe_key"], name="activity_webhook_delivery_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "sent", "failed"]),
                name="activity_webhook_delivery_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["next_attempt_at"],
                condition=models.Q(status="pending"),
                name="activity_webhook_delivery_due",
            )
        ]
