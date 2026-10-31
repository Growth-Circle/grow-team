"""Tests for the activity webhook, zerver/lib/activity_webhook.py: the outbox,
the payload, the retries, and the notice of a delivery that gave up."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Any
from unittest import mock

import orjson
import requests
import responses
import time_machine
from django.core.management import call_command
from django.test import override_settings
from typing_extensions import override

from zerver.lib.activity_webhook import (
    CONTENT_LIMIT,
    MAX_ATTEMPTS,
    RETRY_DELAYS,
    build_payload,
    enqueue_delivery,
    send_due_deliveries,
)
from zerver.lib.test_classes import ZulipTestCase
from zerver.models import ActivityWebhookDelivery, Message

WEBHOOK_URL = "https://hooks.example.test/automations/webhook/test-id"
AUTH_VALUE = "Bearer test-secret-value-1234"
START = datetime(2026, 10, 31, 7, 0, 0, tzinfo=timezone.utc)


class ActivityWebhookTestCase(ZulipTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.user = self.example_user("hamlet")
        self.sender = self.example_user("cordelia")
        auth_directory = tempfile.TemporaryDirectory()
        self.addCleanup(auth_directory.cleanup)
        self.auth_path = os.path.join(auth_directory.name, "auth")
        with open(self.auth_path, "w") as auth_file:
            auth_file.write(AUTH_VALUE + "\n")
        webhook_settings = override_settings(
            SANJI_ACTIVITY_WEBHOOK_USER_ID=str(self.user.id),
            SANJI_ACTIVITY_WEBHOOK_URL=WEBHOOK_URL,
            SANJI_ACTIVITY_WEBHOOK_AUTH_FILE=self.auth_path,
        )
        webhook_settings.enable()
        self.addCleanup(webhook_settings.disable)

    def payload(self, **fields: Any) -> dict[str, Any]:
        return build_payload(
            **{
                "event": "mention",
                "message_id": 1439,
                "task_id": None,
                "channel_id": 5,
                "channel": "general",
                "topic": "test webhook",
                "sender": self.sender,
                "content": "Test webhook for @Ari",
                "url": "https://zulip.testserver/#narrow/channel/5-general/topic/test/near/1439",
                "created_at": START,
                **fields,
            }
        )

    def queue(self, key: str = "m1", **fields: Any) -> ActivityWebhookDelivery:
        delivery = enqueue_delivery(
            user=self.user,
            event="mention",
            dedupe_key=key,
            payload=self.payload(**fields),
            message_id=None,
        )
        assert delivery is not None
        delivery.refresh_from_db()
        return delivery

    def failure_notices(self) -> list[Message]:
        return list(
            Message.objects.filter(
                realm_id=self.user.realm_id,
                sender=self.notification_bot(self.user.realm),
                usermessage__user_profile=self.user,
                content__contains="activity webhook",
            ).order_by("id")
        )


class PayloadTest(ActivityWebhookTestCase):
    def test_payload_has_the_fields_of_the_spec_and_a_wildcard_flag(self) -> None:
        payload = self.payload(wildcard=True)

        self.assertEqual(
            payload,
            {
                "event": "mention",
                "message_id": 1439,
                "task_id": None,
                "channel_id": 5,
                "channel": "general",
                "topic": "test webhook",
                "from_user_id": self.sender.id,
                "from": self.sender.full_name,
                "content": "Test webhook for @Ari",
                "url": "https://zulip.testserver/#narrow/channel/5-general/topic/test/near/1439",
                "created_at": "2026-10-31T14:00:00+07:00",
                "wildcard": True,
            },
        )

    def test_a_direct_message_has_no_channel_or_topic(self) -> None:
        payload = self.payload(event="dm", channel_id=None, channel=None, topic=None)

        self.assertIsNone(payload["channel_id"])
        self.assertIsNone(payload["channel"])
        self.assertIsNone(payload["topic"])
        self.assertIs(payload["wildcard"], False)

    def test_content_is_cut_at_the_limit(self) -> None:
        payload = self.payload(content="x" * (CONTENT_LIMIT + 50))

        self.assert_length(payload["content"], CONTENT_LIMIT)

    def test_time_is_in_jakarta_with_its_offset_and_without_fractions(self) -> None:
        payload = self.payload(
            created_at=datetime(2026, 10, 31, 23, 30, 5, 987, tzinfo=timezone.utc)
        )

        self.assertEqual(payload["created_at"], "2026-11-01T06:30:05+07:00")


class DeliveryTest(ActivityWebhookTestCase):
    @responses.activate
    def test_a_delivery_is_posted_once_with_the_payload_and_the_header(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})

        delivery = self.queue()

        self.assert_length(responses.calls, 1)
        request = responses.calls[0].request
        self.assertEqual(request.headers["Authorization"], AUTH_VALUE)
        self.assertEqual(request.headers["Content-Type"], "application/json")
        assert request.body is not None
        self.assertEqual(orjson.loads(request.body), delivery.payload)
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(delivery.attempts, 1)
        self.assertEqual(delivery.last_status_code, 200)
        self.assertEqual(delivery.last_error, "")

    @responses.activate
    def test_the_same_thing_queued_again_makes_no_second_delivery(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        self.queue("m1")

        again = enqueue_delivery(
            user=self.user, event="mention", dedupe_key="m1", payload=self.payload()
        )

        self.assertIsNone(again)
        self.assert_length(responses.calls, 1)
        self.assertEqual(ActivityWebhookDelivery.objects.count(), 1)

    @responses.activate
    def test_another_event_on_the_same_key_is_its_own_delivery(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        self.queue("m1")

        other = enqueue_delivery(
            user=self.user, event="dm", dedupe_key="m1", payload=self.payload(event="dm")
        )

        self.assertIsNotNone(other)
        self.assert_length(responses.calls, 2)

    @responses.activate
    def test_nothing_is_sent_while_the_feature_is_unconfigured(self) -> None:
        with override_settings(SANJI_ACTIVITY_WEBHOOK_URL=None):
            delivery = self.queue()
            self.assertEqual(send_due_deliveries(), 0)
        with override_settings(SANJI_ACTIVITY_WEBHOOK_USER_ID=None):
            self.assertEqual(send_due_deliveries(), 0)

        self.assert_length(responses.calls, 0)
        self.assertEqual(delivery.status, ActivityWebhookDelivery.PENDING)
        self.assertEqual(delivery.attempts, 0)

    @responses.activate
    def test_the_header_is_left_out_when_no_file_is_configured(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        with override_settings(SANJI_ACTIVITY_WEBHOOK_AUTH_FILE=None):
            self.queue()

        self.assertNotIn("Authorization", responses.calls[0].request.headers)

    @responses.activate
    def test_a_redirect_is_a_failure_and_is_not_followed(self) -> None:
        responses.add(
            responses.POST, WEBHOOK_URL, status=302, headers={"Location": "https://elsewhere.test/"}
        )

        delivery = self.queue()

        self.assert_length(responses.calls, 1)
        self.assertEqual(delivery.status, ActivityWebhookDelivery.PENDING)
        self.assertEqual(delivery.last_error, "HTTP 302")


class RetryTest(ActivityWebhookTestCase):
    @responses.activate
    def test_a_failed_delivery_is_retried_at_5s_30s_and_2min_and_then_fails(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)

        with time_machine.travel(START, tick=False) as traveler:
            delivery = self.queue()
            now = START
            self.assertEqual(delivery.status, ActivityWebhookDelivery.PENDING)
            self.assertEqual(delivery.attempts, 1)
            self.assertEqual(delivery.last_status_code, 500)
            self.assertEqual(delivery.last_error, "HTTP 500")

            for tries_so_far, delay in enumerate(RETRY_DELAYS, start=1):
                delivery.refresh_from_db()
                self.assertEqual(delivery.next_attempt_at, now + delay)

                # Not yet due: the command makes no request.
                traveler.move_to(now + delay - timedelta(seconds=1))
                self.assertEqual(send_due_deliveries(), 0)
                self.assert_length(responses.calls, tries_so_far)

                now += delay
                traveler.move_to(now)
                self.assertEqual(send_due_deliveries(), 1)
                self.assert_length(responses.calls, tries_so_far + 1)

            delivery.refresh_from_db()
            self.assertEqual(delivery.status, ActivityWebhookDelivery.FAILED)
            self.assertEqual(delivery.attempts, MAX_ATTEMPTS)

            # A failed delivery is not tried again.
            traveler.move_to(now + timedelta(hours=1))
            self.assertEqual(send_due_deliveries(), 0)

    @responses.activate
    def test_a_delivery_that_succeeds_on_a_retry_stops(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=503)
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})

        with time_machine.travel(START, tick=False) as traveler:
            delivery = self.queue()
            traveler.move_to(START + RETRY_DELAYS[0])
            send_due_deliveries()
            traveler.move_to(START + timedelta(hours=1))
            send_due_deliveries()

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(delivery.attempts, 2)
        self.assertEqual(delivery.last_status_code, 200)
        self.assertEqual(delivery.last_error, "")
        self.assert_length(responses.calls, 2)
        self.assertEqual(self.failure_notices(), [])

    @responses.activate
    def test_a_timeout_is_a_failure_and_the_request_has_a_10_second_timeout(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, body=requests.exceptions.ReadTimeout("slow"))

        delivery = self.queue()

        self.assertEqual(delivery.status, ActivityWebhookDelivery.PENDING)
        self.assertIsNone(delivery.last_status_code)
        self.assertEqual(delivery.last_error, "ReadTimeout")

    def test_the_request_waits_at_most_10_seconds(self) -> None:
        with responses.RequestsMock() as mock:
            mock.add(responses.POST, WEBHOOK_URL, json={})
            self.queue()

            self.assertEqual(mock.calls[0].request.req_kwargs["timeout"], 10)  # type: ignore[attr-defined]

    @responses.activate
    def test_a_delivery_that_a_dead_process_held_is_sent_again_after_the_lease(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        with time_machine.travel(START, tick=False) as traveler:
            with override_settings(SANJI_ACTIVITY_WEBHOOK_URL=None):
                delivery = self.queue()
            delivery.next_attempt_at = START + timedelta(seconds=60)
            delivery.attempts = 1
            delivery.save()

            self.assertEqual(send_due_deliveries(), 0)
            traveler.move_to(START + timedelta(seconds=61))
            self.assertEqual(send_due_deliveries(), 1)

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(delivery.attempts, 2)

    @responses.activate
    def test_the_command_sends_what_is_due(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        with time_machine.travel(START, tick=False) as traveler:
            delivery = self.queue()
            traveler.move_to(START + RETRY_DELAYS[0])
            output = StringIO()

            call_command("send_activity_webhooks", stdout=output)

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(output.getvalue().strip(), "Tried 1 delivery(ies).")

    @responses.activate
    def test_an_unreadable_auth_file_is_a_failure_with_a_clear_reason(self) -> None:
        with override_settings(SANJI_ACTIVITY_WEBHOOK_AUTH_FILE="/nonexistent/auth"):
            delivery = self.queue()

        self.assert_length(responses.calls, 0)
        self.assertEqual(delivery.last_error, "The authorization file could not be read.")


class FailureNoticeTest(ActivityWebhookTestCase):
    def give_up(self, key: str) -> ActivityWebhookDelivery:
        with time_machine.travel(START, tick=False) as traveler:
            delivery = self.queue(key)
            now = START
            for delay in RETRY_DELAYS:
                now += delay
                traveler.move_to(now)
                send_due_deliveries()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, ActivityWebhookDelivery.FAILED)
        return delivery

    @responses.activate
    def test_a_delivery_that_gave_up_is_reported_to_the_member_by_the_notification_bot(
        self,
    ) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)

        delivery = self.give_up("m1")

        [notice] = self.failure_notices()
        self.assertEqual(notice.sender, self.notification_bot(self.user.realm))
        self.assertIn("mention", notice.content)
        self.assertIn("4 tries", notice.content)
        self.assertIn("HTTP 500", notice.content)
        self.assertNotIn(WEBHOOK_URL, notice.content)
        self.assertIsNotNone(delivery.failure_notified_at)

    @responses.activate
    def test_at_most_one_notice_goes_out_in_an_hour(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)

        first = self.give_up("m1")
        second = self.give_up("m2")

        self.assert_length(self.failure_notices(), 1)
        self.assertIsNotNone(first.failure_notified_at)
        self.assertIsNone(second.failure_notified_at)

    @responses.activate
    def test_a_notice_goes_out_again_after_the_hour(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)
        self.give_up("m1")

        with time_machine.travel(START + timedelta(hours=1, minutes=1), tick=False) as traveler:
            self.queue("m2")
            now = START + timedelta(hours=1, minutes=1)
            for delay in RETRY_DELAYS:
                now += delay
                traveler.move_to(now)
                send_due_deliveries()

        self.assert_length(self.failure_notices(), 2)

    @responses.activate
    def test_a_failing_notice_does_not_stop_the_delivery_from_being_marked_failed(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)

        with (
            self.assertLogs("zerver.lib.activity_webhook", level="ERROR") as logs,
            mock.patch(
                "zerver.actions.message_send.internal_send_private_message",
                side_effect=RuntimeError("bot is gone"),
            ),
        ):
            delivery = self.give_up("m1")

        self.assertEqual(delivery.status, ActivityWebhookDelivery.FAILED)
        self.assertTrue(any("failure notice" in line for line in logs.output))


class SecretTest(ActivityWebhookTestCase):
    def assert_secret_absent(self, text: str) -> None:
        self.assertNotIn("test-secret-value", text)
        self.assertNotIn(AUTH_VALUE, text)

    @responses.activate
    def test_the_header_value_is_in_no_log_row_or_notice_after_every_kind_of_failure(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)
        responses.add(responses.POST, WEBHOOK_URL, body=requests.exceptions.ConnectTimeout("t"))
        responses.add(
            responses.POST,
            WEBHOOK_URL,
            body=requests.exceptions.ConnectionError(f"refused for {AUTH_VALUE}"),
        )
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})

        with (
            self.assertLogs("zerver.lib.activity_webhook", level="INFO") as logs,
            time_machine.travel(START, tick=False) as traveler,
        ):
            self.queue("m1")
            self.queue("m2")
            now = START
            for delay in RETRY_DELAYS:
                now += delay
                traveler.move_to(now)
                send_due_deliveries()

        self.assert_secret_absent("\n".join(logs.output))
        rows = list(ActivityWebhookDelivery.objects.values())
        self.assert_secret_absent(json.dumps(rows, default=str))
        self.assert_secret_absent("\n".join(message.content for message in self.failure_notices()))

    @responses.activate
    def test_the_secret_is_read_at_send_time_and_never_stored(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        with open(self.auth_path, "w") as auth_file:
            auth_file.write("Bearer rotated-value\n")

        self.queue()

        self.assertEqual(
            responses.calls[0].request.headers["Authorization"], "Bearer rotated-value"
        )
