"""Send the activity of one member to a webhook, so that an assistant on the
other side hears of a mention, a direct message, a card or a reply at once.

What happened is written to an outbox row (ActivityWebhookDelivery) when the
transaction behind it commits, and a worker of the "deferred_work" queue makes
the first try right away. A try that fails is made again at 5 s, 30 s and
2 minutes by `manage.py send_activity_webhooks`, which a timer of the host
runs every few seconds. A delivery that still fails is marked failed, and the
member is told by direct message, at most once an hour.

The feature is off while SANJI_ACTIVITY_WEBHOOK_USER_ID or
SANJI_ACTIVITY_WEBHOOK_URL is empty. The Authorization header is read from
the file named by SANJI_ACTIVITY_WEBHOOK_AUTH_FILE each time it is sent and is
never logged or stored: what is kept about a failure is a status code or the
name of the exception class, nothing else.

Queuing is on the path that sends messages and saves cards, so it must never
fail them: the entry points log an error and carry on.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils.timezone import now as timezone_now
from django.utils.translation import gettext as _
from django.utils.translation import override as override_language

from zerver.lib.outgoing_http import OutgoingSession
from zerver.lib.push_notifications import get_mobile_push_content
from zerver.lib.queue import queue_json_publish_rollback_unsafe
from zerver.models import ActivityWebhookDelivery, UserProfile
from zerver.models.users import get_system_bot

logger = logging.getLogger(__name__)

CONTENT_LIMIT = 2000
REQUEST_TIMEOUT_SECONDS = 10
# The wait before each retry, after the first try.
RETRY_DELAYS = (timedelta(seconds=5), timedelta(seconds=30), timedelta(minutes=2))
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
# While a try runs, nothing else may pick up its row. This is longer than the
# request can take, so only a process that died mid-try gets its row back.
CLAIM_LEASE = timedelta(seconds=60)
FAILURE_NOTICE_INTERVAL = timedelta(hours=1)
# The most deliveries one run of the command sends.
RUN_LIMIT = 100

# The assistant on the other side reads the time of the team, not UTC.
PAYLOAD_TIMEZONE = ZoneInfo("Asia/Jakarta")


class AuthFileUnreadableError(Exception):
    pass


@contextmanager
def logged_not_raised(what: str) -> Iterator[None]:
    """Keep a fault in the webhook from reaching the code that sends the
    message or saves the card."""
    try:
        yield
    except Exception:
        logger.exception("The activity webhook failed at %s.", what)


def activity_webhook_target_user_id() -> int | None:
    if not settings.SANJI_ACTIVITY_WEBHOOK_URL or not settings.SANJI_ACTIVITY_WEBHOOK_USER_ID:
        return None
    # A container passes every setting as a string.
    return int(settings.SANJI_ACTIVITY_WEBHOOK_USER_ID)


def plain_content(rendered_content: str) -> str:
    return get_mobile_push_content(rendered_content)[:CONTENT_LIMIT]


def build_payload(
    *,
    event: str,
    message_id: int | None,
    task_id: int | None,
    channel_id: int | None,
    channel: str | None,
    topic: str | None,
    sender: UserProfile,
    content: str,
    url: str,
    created_at: datetime,
    wildcard: bool = False,
) -> dict[str, Any]:
    return {
        "event": event,
        "message_id": message_id,
        "task_id": task_id,
        "channel_id": channel_id,
        "channel": channel,
        "topic": topic,
        "from_user_id": sender.id,
        "from": sender.full_name,
        "content": content[:CONTENT_LIMIT],
        "url": url,
        "created_at": created_at.astimezone(PAYLOAD_TIMEZONE).replace(microsecond=0).isoformat(),
        "wildcard": wildcard,
    }


def enqueue_delivery(
    *,
    user: UserProfile,
    event: str,
    dedupe_key: str,
    payload: dict[str, Any],
    message_id: int | None = None,
    task_id: int | None = None,
) -> ActivityWebhookDelivery | None:
    """Write the delivery and ask a worker to send it. Returns None when the
    same thing was queued before. If the worker cannot be reached, the row
    stays due and the command sends it."""
    delivery, created = ActivityWebhookDelivery.objects.get_or_create(
        user=user,
        event=event,
        dedupe_key=dedupe_key,
        defaults={
            "realm_id": user.realm_id,
            "message_id": message_id,
            "task_id": task_id,
            "payload": payload,
        },
    )
    if not created:
        return None
    queue_json_publish_rollback_unsafe(
        "deferred_work", {"type": "send_activity_webhook", "delivery_id": delivery.id}
    )
    return delivery


def read_auth_header() -> str | None:
    path = settings.SANJI_ACTIVITY_WEBHOOK_AUTH_FILE
    if not path:
        return None
    try:
        with open(path) as auth_file:
            header = auth_file.read().strip()
    except OSError:
        raise AuthFileUnreadableError from None
    return header or None


def claim_delivery(delivery_id: int | None = None) -> ActivityWebhookDelivery | None:
    """Take one delivery that is due, and hold it for the try that the caller
    is about to make. Another process that asks meanwhile skips it."""
    now = timezone_now()
    with transaction.atomic(durable=True):
        due = ActivityWebhookDelivery.objects.select_for_update(
            skip_locked=True, no_key=True
        ).filter(status=ActivityWebhookDelivery.PENDING, next_attempt_at__lte=now)
        if delivery_id is not None:
            due = due.filter(id=delivery_id)
        delivery = due.order_by("next_attempt_at", "id").first()
        if delivery is None:
            return None
        delivery.attempts += 1
        delivery.next_attempt_at = now + CLAIM_LEASE
        delivery.last_updated = now
        delivery.save(update_fields=["attempts", "next_attempt_at", "last_updated"])
    return delivery


def post_payload(payload: dict[str, Any]) -> int:
    """Returns the status code. Raises on a request that never got one."""
    url = settings.SANJI_ACTIVITY_WEBHOOK_URL
    assert url is not None
    headers = {}
    auth_header = read_auth_header()
    if auth_header is not None:
        headers["Authorization"] = auth_header
    with OutgoingSession(role="activity_webhook", timeout=REQUEST_TIMEOUT_SECONDS) as session:
        response = session.post(
            url,
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
            # A redirect could carry the request to a host nobody chose.
            allow_redirects=False,
        )
    return response.status_code


def attempt_delivery(delivery: ActivityWebhookDelivery) -> None:
    """Make the try that `claim_delivery` reserved, and record how it went."""
    status_code: int | None = None
    error: str | None
    try:
        status_code = post_payload(delivery.payload)
    except AuthFileUnreadableError:
        error = "The authorization file could not be read."
    except Exception as exception:
        # Only the class: the text of a request error can quote the request.
        error = type(exception).__name__
    else:
        error = None if 200 <= status_code < 300 else f"HTTP {status_code}"

    now = timezone_now()
    delivery.last_status_code = status_code
    delivery.last_updated = now
    if error is None:
        delivery.status = ActivityWebhookDelivery.SENT
        delivery.last_error = ""
        logger.info("Activity webhook delivery %s (%s) sent.", delivery.id, delivery.event)
    else:
        delivery.last_error = error
        if delivery.attempts >= MAX_ATTEMPTS:
            delivery.status = ActivityWebhookDelivery.FAILED
        else:
            delivery.next_attempt_at = now + RETRY_DELAYS[delivery.attempts - 1]
        logger.warning(
            "Activity webhook delivery %s (%s) failed on try %s of %s: %s",
            delivery.id,
            delivery.event,
            delivery.attempts,
            MAX_ATTEMPTS,
            error,
        )
    delivery.save(
        update_fields=[
            "status",
            "last_status_code",
            "last_error",
            "next_attempt_at",
            "last_updated",
        ]
    )
    if delivery.status == ActivityWebhookDelivery.FAILED:
        with logged_not_raised("a failure notice"):
            notify_delivery_failed(delivery)


def notify_delivery_failed(delivery: ActivityWebhookDelivery) -> None:
    """Tell the member from the Notification Bot, unless a notice went to
    them within the hour."""
    from zerver.actions.message_send import internal_send_private_message

    now = timezone_now()
    with transaction.atomic(durable=True):
        # One notice at a time per member, so that two deliveries that give
        # up together do not both send one.
        user = UserProfile.objects.select_for_update(no_key=True).get(id=delivery.user_id)
        if ActivityWebhookDelivery.objects.filter(
            user=user, failure_notified_at__gt=now - FAILURE_NOTICE_INTERVAL
        ).exists():
            return
        delivery.failure_notified_at = now
        delivery.save(update_fields=["failure_notified_at"])
        with override_language(user.default_language):
            content = _(
                "The activity webhook could not deliver a {event} event after {attempts} "
                "tries ({reason}). The event was not sent."
            ).format(event=delivery.event, attempts=delivery.attempts, reason=delivery.last_error)
        sender = get_system_bot(settings.NOTIFICATION_BOT, delivery.realm_id)
        internal_send_private_message(sender, user, content)


def send_due_deliveries(*, delivery_id: int | None = None, limit: int = RUN_LIMIT) -> int:
    """Send what is due, one delivery named by `delivery_id` or up to `limit`
    of them. Returns how many tries were made."""
    if activity_webhook_target_user_id() is None:
        return 0
    tries = 0
    while tries < limit:
        delivery = claim_delivery(delivery_id)
        if delivery is None:
            break
        attempt_delivery(delivery)
        tries += 1
        if delivery_id is not None:
            break
    return tries
