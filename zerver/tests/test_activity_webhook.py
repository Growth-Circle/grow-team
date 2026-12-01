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

from zerver.actions.message_send import internal_send_private_message
from zerver.actions.muted_users import do_mute_user
from zerver.actions.tasks import do_add_task_note, do_create_task, do_update_task
from zerver.actions.user_topics import do_set_user_topic_visibility_policy
from zerver.lib.activity_webhook import (
    CONTENT_LIMIT,
    MAX_ATTEMPTS,
    PAYLOAD_TIMEZONE,
    RETRY_DELAYS,
    build_payload,
    enqueue_delivery,
    queue_card_delivery,
    queue_message_delivery,
    send_due_deliveries,
)
from zerver.lib.tasks import get_or_create_default_board, realm_task_id_prefix
from zerver.lib.test_classes import ZulipTestCase
from zerver.models import (
    ActivityWebhookDelivery,
    Message,
    Task,
    TaskNotification,
    UserProfile,
    UserTopic,
)
from zerver.models.streams import get_stream
from zerver.models.tasks import TaskNote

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
        self.assertEqual(
            orjson.loads(request.body), {**delivery.payload, "delivery_id": str(delivery.id)}
        )
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(delivery.attempts, 1)
        self.assertEqual(delivery.last_status_code, 200)
        self.assertEqual(delivery.last_error, "")

    @responses.activate
    def test_the_delivery_id_is_the_same_on_every_try_and_differs_between_deliveries(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=500)
        responses.add(responses.POST, WEBHOOK_URL, status=500)
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})

        with time_machine.travel(START, tick=False) as traveler:
            first = self.queue("m1")
            traveler.move_to(START + RETRY_DELAYS[0])
            send_due_deliveries()
            second = self.queue("m2")

        self.assert_length(responses.calls, 3)
        first_tries = [
            call.request
            for call in responses.calls
            if call.request.headers["X-Sanji-Delivery-Id"] == str(first.id)
        ]
        self.assert_length(first_tries, 2)
        for request in first_tries:
            assert request.body is not None
            self.assertEqual(orjson.loads(request.body)["delivery_id"], str(first.id))
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(responses.calls[2].request.headers["X-Sanji-Delivery-Id"], str(second.id))

    @responses.activate
    def test_a_refusal_is_logged_with_the_start_of_the_answer_on_one_line(self) -> None:
        responses.add(
            responses.POST,
            WEBHOOK_URL,
            status=400,
            body="bad\r\nrequest\x00\x1b[31m " + "x" * 400,
        )

        with self.assertLogs("zerver.lib.activity_webhook", level="WARNING") as logs:
            delivery = self.queue()

        [line] = logs.output
        self.assertIn(
            f"delivery {delivery.id} (mention) failed on try 1 of 4: HTTP 400 - bad", line
        )
        self.assertNotIn("\n", line)
        self.assertEqual(line.split("HTTP 400 - ")[1], ("bad request [31m " + "x" * 400)[:300])
        self.assertEqual(delivery.last_error, "HTTP 400")

    @responses.activate
    def test_a_refusal_with_no_body_is_logged_without_a_dangling_dash(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=400)

        with self.assertLogs("zerver.lib.activity_webhook", level="WARNING") as logs:
            self.queue()

        self.assertTrue(logs.output[0].endswith("failed on try 1 of 4: HTTP 400"))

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
    def test_a_run_makes_at_most_limit_tries(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, status=503)

        with time_machine.travel(START, tick=False) as traveler:
            for number in range(7):
                self.queue(f"m{number}")
            tries_before = len(responses.calls)
            traveler.move_to(START + timedelta(hours=1))

            self.assertEqual(send_due_deliveries(limit=5), 5)
            self.assertEqual(len(responses.calls) - tries_before, 5)
            self.assertEqual(send_due_deliveries(limit=5), 2)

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
    def test_a_receiver_that_echoes_the_header_does_not_put_it_in_the_log(self) -> None:
        responses.add(
            responses.POST, WEBHOOK_URL, status=400, body=f'{{"error": "bad header {AUTH_VALUE}"}}'
        )

        with self.assertLogs("zerver.lib.activity_webhook", level="INFO") as logs:
            delivery = self.queue()

        self.assertIn("[redacted]", "\n".join(logs.output))
        self.assert_secret_absent("\n".join(logs.output))
        self.assert_secret_absent(
            json.dumps(list(ActivityWebhookDelivery.objects.values()), default=str)
        )
        self.assert_secret_absent(delivery.last_error)

    @responses.activate
    def test_the_secret_is_read_at_send_time_and_never_stored(self) -> None:
        responses.add(responses.POST, WEBHOOK_URL, json={"success": True})
        with open(self.auth_path, "w") as auth_file:
            auth_file.write("Bearer rotated-value\n")

        self.queue()

        self.assertEqual(
            responses.calls[0].request.headers["Authorization"], "Bearer rotated-value"
        )


class WebhookEndpointTestCase(ActivityWebhookTestCase):
    """An endpoint that accepts every post, and the members of the scenes."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.othello = self.example_user("othello")
        self.realm = self.user.realm
        for user in [self.user, self.sender, self.othello]:
            self.subscribe(user, "Denmark")
        self.requests = responses.RequestsMock(assert_all_requests_are_fired=False)
        self.requests.start()
        self.addCleanup(self.requests.stop)
        self.addCleanup(self.requests.reset)
        self.requests.add(responses.POST, WEBHOOK_URL, json={"success": True})

    def deliveries(self) -> list[ActivityWebhookDelivery]:
        return list(ActivityWebhookDelivery.objects.order_by("id"))

    def posted(self) -> list[dict[str, Any]]:
        bodies = [call.request.body for call in self.requests.calls]
        return [orjson.loads(body) for body in bodies if body is not None]


class MessageActivityTest(WebhookEndpointTestCase):
    """The activity webhook, from a message that is sent to what is posted."""

    def follow(self, user: UserProfile, topic: str) -> None:
        do_set_user_topic_visibility_policy(
            user,
            get_stream("Denmark", self.realm),
            topic,
            visibility_policy=UserTopic.VisibilityPolicy.FOLLOWED,
        )

    def test_a_mention_of_the_member_posts_the_spec_payload(self) -> None:
        stream = get_stream("Denmark", self.realm)

        message_id = self.send_stream_message(
            self.sender,
            "Denmark",
            f"Please **look** at `this` @**{self.user.full_name}**",
            topic_name="launch",
        )

        [payload] = self.posted()
        [delivery] = self.deliveries()
        message = Message.objects.get(id=message_id)
        self.assertEqual(
            payload,
            {
                "event": "mention",
                "message_id": message_id,
                "task_id": None,
                "channel_id": stream.id,
                "channel": "Denmark",
                "topic": "launch",
                "from_user_id": self.sender.id,
                "from": self.sender.full_name,
                "content": f"Please look at this @{self.user.full_name}",
                "url": f"{self.realm.url}/#narrow/channel/{stream.id}-Denmark/topic/launch/near/{message_id}",
                "created_at": message.date_sent.astimezone(PAYLOAD_TIMEZONE)
                .replace(microsecond=0)
                .isoformat(),
                "wildcard": False,
                "delivery_id": str(delivery.id),
            },
        )
        self.assertTrue(payload["created_at"].endswith("+07:00"))
        [delivery] = self.deliveries()
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)
        self.assertEqual(delivery.message_id, message_id)
        self.assertIsNone(delivery.task_id)

    def test_a_channel_wildcard_mention_is_a_mention_marked_as_wildcard(self) -> None:
        self.send_stream_message(self.sender, "Denmark", "Hello @**all**", topic_name="launch")

        [payload] = self.posted()
        self.assertEqual(payload["event"], "mention")
        self.assertIs(payload["wildcard"], True)

    def test_a_topic_wildcard_mention_reaches_a_participant_of_the_topic(self) -> None:
        self.send_stream_message(self.user, "Denmark", "I am here", topic_name="launch")
        self.send_stream_message(self.sender, "Denmark", "Hello @**topic**", topic_name="launch")

        [payload] = self.posted()
        self.assertEqual(payload["event"], "mention")
        self.assertIs(payload["wildcard"], True)

    def test_a_personal_mention_in_a_message_with_a_wildcard_is_not_a_wildcard(self) -> None:
        self.send_stream_message(
            self.sender, "Denmark", f"@**all** and @**{self.user.full_name}**", topic_name="launch"
        )

        [payload] = self.posted()
        self.assertIs(payload["wildcard"], False)

    def test_a_direct_message_has_no_channel_and_links_to_the_conversation(self) -> None:
        message_id = self.send_personal_message(self.sender, self.user, "Hi **there**")

        [payload] = self.posted()
        user_ids = ",".join(str(user_id) for user_id in sorted([self.user.id, self.sender.id]))
        self.assertEqual(payload["event"], "dm")
        self.assertEqual(payload["message_id"], message_id)
        self.assertEqual(payload["content"], "Hi there")
        self.assertIsNone(payload["channel_id"])
        self.assertIsNone(payload["channel"])
        self.assertIsNone(payload["topic"])
        self.assertEqual(
            payload["url"], f"{self.realm.url}/#narrow/dm/{user_ids}/near/{message_id}"
        )

    def test_a_group_direct_message_is_a_dm(self) -> None:
        message_id = self.send_group_direct_message(self.sender, [self.user, self.othello], "Hi")

        [payload] = self.posted()
        self.assertEqual(payload["event"], "dm")
        self.assertEqual(payload["message_id"], message_id)
        self.assertIn("-group/near/", payload["url"])

    def test_a_direct_message_that_mentions_the_member_is_one_dm_and_no_mention(self) -> None:
        self.send_personal_message(self.sender, self.user, f"@**{self.user.full_name}** hi")

        self.assertEqual([payload["event"] for payload in self.posted()], ["dm"])

    def test_a_direct_message_from_the_notification_bot_makes_no_delivery(self) -> None:
        notification_bot = self.notification_bot(self.realm)

        with self.captureOnCommitCallbacks(execute=True):
            internal_send_private_message(notification_bot, self.user, "Your reminder")

        self.assertEqual(self.deliveries(), [])
        self.assert_length(self.requests.calls, 0)

    def test_the_members_own_messages_make_no_delivery(self) -> None:
        self.send_stream_message(self.user, "Denmark", "Hi @**all**", topic_name="launch")
        self.send_stream_message(
            self.user, "Denmark", f"@**{self.user.full_name}** note", topic_name="launch"
        )
        self.send_personal_message(self.user, self.user, "note to self")
        self.send_personal_message(self.user, self.sender, "Hello")
        self.send_group_direct_message(self.user, [self.sender, self.othello], "Hello")

        self.assertEqual(self.deliveries(), [])
        self.assert_length(self.requests.calls, 0)

    def test_messages_that_are_not_for_the_member_make_no_delivery(self) -> None:
        self.send_stream_message(self.sender, "Denmark", "Hello everyone", topic_name="launch")
        self.send_stream_message(
            self.sender, "Denmark", f"@**{self.othello.full_name}** hi", topic_name="launch"
        )
        self.send_personal_message(self.sender, self.othello, "Hello")

        self.assertEqual(self.deliveries(), [])

    def test_a_followed_topic_makes_a_reply_once_the_member_has_written_in_it(self) -> None:
        self.follow(self.user, "launch")
        self.send_stream_message(self.sender, "Denmark", "Before you wrote", topic_name="launch")
        self.assert_length(self.requests.calls, 0)

        self.send_stream_message(self.user, "Denmark", "My message", topic_name="launch")
        message_id = self.send_stream_message(
            self.sender, "Denmark", "After you wrote", topic_name="launch"
        )

        [payload] = self.posted()
        self.assertEqual(payload["event"], "reply")
        self.assertEqual(payload["message_id"], message_id)
        self.assertEqual(payload["topic"], "launch")
        self.assertIs(payload["wildcard"], False)

    def test_the_topic_name_of_a_reply_matches_without_regard_to_case(self) -> None:
        self.follow(self.user, "Launch")
        self.send_stream_message(self.user, "Denmark", "My message", topic_name="LAUNCH")
        self.send_stream_message(self.sender, "Denmark", "Answer", topic_name="launch")

        self.assertEqual([payload["event"] for payload in self.posted()], ["reply"])

    def test_a_topic_that_is_not_followed_makes_no_reply(self) -> None:
        self.send_stream_message(self.user, "Denmark", "My message", topic_name="launch")
        self.send_stream_message(self.sender, "Denmark", "Answer", topic_name="launch")

        self.assertEqual(self.deliveries(), [])

    def test_a_followed_topic_that_the_member_never_wrote_in_makes_no_reply(self) -> None:
        self.follow(self.user, "launch")
        self.send_stream_message(self.sender, "Denmark", "Anyone here?", topic_name="launch")

        self.assertEqual(self.deliveries(), [])

    def test_a_bot_makes_no_reply(self) -> None:
        bot = self.create_test_bot("activity", self.sender)
        self.subscribe(bot, "Denmark")
        self.follow(self.user, "launch")
        self.send_stream_message(self.user, "Denmark", "My message", topic_name="launch")

        self.send_stream_message(bot, "Denmark", "Automated update", topic_name="launch")

        self.assertEqual(self.deliveries(), [])

    def test_a_bot_that_mentions_the_member_still_makes_a_mention(self) -> None:
        bot = self.create_test_bot("activity", self.sender)
        self.subscribe(bot, "Denmark")

        self.send_stream_message(
            bot, "Denmark", f"@**{self.user.full_name}** build failed", topic_name="launch"
        )

        [payload] = self.posted()
        self.assertEqual(payload["event"], "mention")
        self.assertEqual(payload["from_user_id"], bot.id)

    def test_a_mention_in_a_followed_topic_is_a_mention_and_not_also_a_reply(self) -> None:
        self.follow(self.user, "launch")
        self.send_stream_message(self.user, "Denmark", "My message", topic_name="launch")

        self.send_stream_message(
            self.sender, "Denmark", f"@**{self.user.full_name}** ping", topic_name="launch"
        )

        self.assertEqual([payload["event"] for payload in self.posted()], ["mention"])
        self.assert_length(self.deliveries(), 1)

    def test_a_message_from_someone_the_member_muted_makes_no_delivery(self) -> None:
        do_mute_user(self.user, self.sender)

        self.send_stream_message(
            self.sender, "Denmark", f"@**{self.user.full_name}** hi", topic_name="launch"
        )
        self.send_personal_message(self.sender, self.user, "Hello")

        self.assertEqual(self.deliveries(), [])

    def test_the_same_message_queued_again_is_not_sent_again(self) -> None:
        with mock.patch(
            "zerver.lib.activity_webhook.queue_message_delivery", wraps=queue_message_delivery
        ) as queued:
            self.send_personal_message(self.sender, self.user, "Hello")

        queue_message_delivery(*queued.call_args.args)

        self.assert_length(self.requests.calls, 1)
        self.assert_length(self.deliveries(), 1)

    def test_nothing_is_queued_while_the_feature_is_unconfigured(self) -> None:
        with override_settings(SANJI_ACTIVITY_WEBHOOK_URL=None):
            self.send_personal_message(self.sender, self.user, "Hello")
        with override_settings(SANJI_ACTIVITY_WEBHOOK_USER_ID=None):
            self.send_stream_message(
                self.sender, "Denmark", f"@**{self.user.full_name}** hi", topic_name="launch"
            )
        with override_settings(SANJI_ACTIVITY_WEBHOOK_USER_ID="", SANJI_ACTIVITY_WEBHOOK_URL=""):
            self.send_personal_message(self.sender, self.user, "Hello")

        self.assertEqual(self.deliveries(), [])
        self.assert_length(self.requests.calls, 0)

    def test_a_member_of_another_organization_with_that_id_gets_nothing(self) -> None:
        zephyr_user = self.mit_user("starnine")
        with override_settings(SANJI_ACTIVITY_WEBHOOK_USER_ID=str(zephyr_user.id)):
            self.send_personal_message(self.sender, self.user, "Hello")

        self.assertEqual(self.deliveries(), [])

    def test_a_message_is_sent_even_when_queuing_the_delivery_fails(self) -> None:
        with (
            self.assertLogs("zerver.lib.activity_webhook", level="ERROR") as logs,
            mock.patch(
                "zerver.lib.activity_webhook.enqueue_delivery", side_effect=RuntimeError("down")
            ),
        ):
            message_id = self.send_personal_message(self.sender, self.user, "Hello")

        self.assertTrue(Message.objects.filter(id=message_id, realm_id=self.realm.id).exists())
        self.assertIn(f"message {message_id}", logs.output[0])

    def test_a_message_is_sent_even_when_the_user_id_setting_is_not_a_number(self) -> None:
        with (
            self.assertLogs("zerver.lib.activity_webhook", level="ERROR"),
            override_settings(SANJI_ACTIVITY_WEBHOOK_USER_ID="ari"),
        ):
            message_id = self.send_personal_message(self.sender, self.user, "Hello")

        self.assertTrue(Message.objects.filter(id=message_id, realm_id=self.realm.id).exists())
        self.assertEqual(self.deliveries(), [])

    def test_a_failing_endpoint_is_retried_and_does_not_affect_the_message(self) -> None:
        self.requests.replace(responses.POST, WEBHOOK_URL, status=500)

        message_id = self.send_personal_message(self.sender, self.user, "Hello")

        [delivery] = self.deliveries()
        self.assertEqual(delivery.message_id, message_id)
        self.assertEqual(delivery.status, ActivityWebhookDelivery.PENDING)
        self.assertEqual(delivery.last_error, "HTTP 500")
        self.assertTrue(Message.objects.filter(id=message_id, realm_id=self.realm.id).exists())


class CardActivityTest(WebhookEndpointTestCase):
    """The activity webhook, from a card that is handed over or a note that
    mentions the member."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.board = get_or_create_default_board(self.realm)
        self.column = self.board.columns.all()[0]

    def create_card(self, assignee: UserProfile | None = None, **fields: Any) -> Task:
        with self.captureOnCommitCallbacks(execute=True):
            return do_create_task(
                user_profile=self.sender,
                board=self.board,
                column=self.column,
                title="Lock the October feature list",
                assignee=assignee,
                **fields,
            )

    def add_note(self, author: UserProfile, task: Task, mentioning: UserProfile) -> TaskNote:
        with self.captureOnCommitCallbacks(execute=True):
            return do_add_task_note(
                user_profile=author,
                task=task,
                content=f"@**{mentioning.full_name}|{mentioning.id}** please **check** this",
            ).note

    def test_a_card_created_for_the_member_posts_task_assigned(self) -> None:
        task = self.create_card(self.user)

        [payload] = self.posted()
        [delivery] = self.deliveries()
        notification = TaskNotification.objects.get(task=task)
        self.assertEqual(
            payload,
            {
                "event": "task_assigned",
                "message_id": None,
                "task_id": task.id,
                "channel_id": None,
                "channel": None,
                "topic": None,
                "from_user_id": self.sender.id,
                "from": self.sender.full_name,
                "content": f"{realm_task_id_prefix(self.realm)}-{task.counter} {task.title}",
                "url": f"{self.realm.url}/#tasks/{task.id}",
                "created_at": notification.date_created.astimezone(PAYLOAD_TIMEZONE)
                .replace(microsecond=0)
                .isoformat(),
                "wildcard": False,
                "delivery_id": str(delivery.id),
            },
        )
        self.assertEqual(delivery.task_id, task.id)
        self.assertIsNone(delivery.message_id)
        self.assertEqual(delivery.status, ActivityWebhookDelivery.SENT)

    def test_a_card_that_has_a_channel_and_topic_carries_them(self) -> None:
        stream = get_stream("Denmark", self.realm)

        self.create_card(self.user, stream_id=stream.id, topic="launch")

        [payload] = self.posted()
        self.assertEqual(payload["channel_id"], stream.id)
        self.assertEqual(payload["channel"], "Denmark")
        self.assertEqual(payload["topic"], "launch")

    def test_handing_a_card_to_the_member_later_posts_task_assigned(self) -> None:
        task = self.create_card(self.othello)
        self.assert_length(self.requests.calls, 0)

        with self.captureOnCommitCallbacks(execute=True):
            do_update_task(user_profile=self.sender, task=task, changes={"assignee": self.user})

        [payload] = self.posted()
        self.assertEqual(payload["event"], "task_assigned")
        self.assertEqual(payload["task_id"], task.id)

    def test_a_review_request_to_the_member_is_not_delivered(self) -> None:
        review_column = next(column for column in self.board.columns.all() if column.is_review)

        with self.captureOnCommitCallbacks(execute=True):
            do_create_task(
                user_profile=self.sender,
                board=self.board,
                column=review_column,
                title="Lock the October feature list",
                assignee=self.othello,
                reviewer=self.user,
            )

        self.assertTrue(TaskNotification.objects.filter(user=self.user, kind="review").exists())
        self.assertEqual(self.posted(), [])
        self.assertEqual(self.deliveries(), [])

    def test_a_card_handed_back_to_the_member_is_another_delivery(self) -> None:
        task = self.create_card(self.user)
        for assignee in [self.othello, self.user]:
            with self.captureOnCommitCallbacks(execute=True):
                do_update_task(user_profile=self.sender, task=task, changes={"assignee": assignee})

        self.assertEqual([payload["event"] for payload in self.posted()], ["task_assigned"] * 2)

    def test_the_same_notification_queued_again_is_not_sent_again(self) -> None:
        task = self.create_card(self.user)
        notification = TaskNotification.objects.get(task=task)

        queue_card_delivery(notification, f"{self.realm.url}/#tasks/{task.id}", "label")

        self.assert_length(self.requests.calls, 1)
        self.assert_length(self.deliveries(), 1)

    def test_a_note_that_mentions_the_member_posts_card_mention(self) -> None:
        task = self.create_card(None)

        note = self.add_note(self.sender, task, self.user)

        [payload] = self.posted()
        self.assertEqual(payload["event"], "card_mention")
        self.assertEqual(payload["task_id"], task.id)
        self.assertIsNone(payload["message_id"])
        self.assertEqual(payload["from_user_id"], self.sender.id)
        self.assertEqual(payload["content"], f"@{self.user.full_name} please check this")
        self.assertEqual(payload["url"], f"{self.realm.url}/#tasks/{task.id}")
        self.assertEqual(
            payload["created_at"],
            note.date_created.astimezone(PAYLOAD_TIMEZONE).replace(microsecond=0).isoformat(),
        )

    def test_two_notes_that_mention_the_member_are_two_deliveries(self) -> None:
        task = self.create_card(None)

        self.add_note(self.sender, task, self.user)
        self.add_note(self.othello, task, self.user)

        self.assertEqual([payload["event"] for payload in self.posted()], ["card_mention"] * 2)
        self.assert_length(self.deliveries(), 2)

    def test_the_members_own_actions_on_a_card_make_no_delivery(self) -> None:
        own_card = self.create_card(None)
        with self.captureOnCommitCallbacks(execute=True):
            do_update_task(user_profile=self.user, task=own_card, changes={"assignee": self.user})
        self.add_note(self.user, own_card, self.user)

        self.assertEqual(self.deliveries(), [])
        self.assert_length(self.requests.calls, 0)

    def test_cards_and_notes_that_are_for_someone_else_make_no_delivery(self) -> None:
        task = self.create_card(self.othello)
        self.add_note(self.sender, task, self.othello)

        self.assertEqual(self.deliveries(), [])

    def test_nothing_is_queued_for_a_card_while_the_feature_is_unconfigured(self) -> None:
        with override_settings(SANJI_ACTIVITY_WEBHOOK_URL=None):
            task = self.create_card(self.user)
            self.add_note(self.sender, task, self.user)

        self.assertEqual(self.deliveries(), [])
        self.assert_length(self.requests.calls, 0)

    def test_a_card_is_saved_even_when_queuing_the_delivery_fails(self) -> None:
        with (
            self.assertLogs("zerver.lib.activity_webhook", level="ERROR") as logs,
            mock.patch(
                "zerver.lib.activity_webhook.enqueue_delivery", side_effect=RuntimeError("down")
            ),
        ):
            task = self.create_card(self.user)

        self.assertTrue(Task.objects.filter(id=task.id, realm_id=self.realm.id).exists())
        self.assertTrue(TaskNotification.objects.filter(task=task, user=self.user).exists())
        self.assertIn(f"task {task.id}", logs.output[0])
