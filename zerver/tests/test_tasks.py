from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest import mock

import orjson
from django.conf import settings
from django.utils.timezone import now as timezone_now
from typing_extensions import override

from zerver.actions.tasks import do_create_task, do_move_task, do_review_task, do_update_task
from zerver.actions.users import do_deactivate_user
from zerver.lib import needs
from zerver.lib.event_schema import (
    check_task_note_add,
    check_task_note_remove,
    check_task_notification_add,
    check_task_notification_resolve,
    check_task_update,
)
from zerver.lib.exceptions import JsonableError
from zerver.lib.tasks import (
    get_or_create_default_board,
    hidden_done_task_ids,
    realm_task_id_prefix,
    task_event_audience,
    visible_tasks,
)
from zerver.lib.test_classes import ZulipTestCase
from zerver.models import (
    Message,
    Task,
    TaskBoard,
    TaskBoardColumn,
    TaskHistory,
    TaskNote,
    TaskNotification,
    UserProfile,
)
from zerver.models.agents import AgentRealmSettings
from zerver.models.users import get_system_bot

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse as TestHttpResponse


class TaskBoardTestCase(ZulipTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.hamlet = self.example_user("hamlet")
        self.board = get_or_create_default_board(self.hamlet.realm)
        self.columns = list(self.board.columns.all())

    def column_named(self, name: str) -> TaskBoardColumn:
        return next(column for column in self.columns if column.name == name)

    def create_card(
        self, *, title: str = "Write the regression test", column: TaskBoardColumn | None = None
    ) -> Task:
        return do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=column or self.columns[0],
            title=title,
        )


class TaskBoardFetchTest(TaskBoardTestCase):
    def test_default_board_is_created_once(self) -> None:
        self.login_user(self.hamlet)

        result = self.client_get("/json/tasks")
        response = self.assert_json_success(result)

        self.assertEqual(response["board"]["id"], self.board.id)
        self.assert_length(response["columns"], 4)
        self.assert_length(response["tasks"], 0)
        self.assertEqual(response["columns"][1]["work_limit"], 3)
        self.assertEqual(response["columns"][3]["done_window_days"], 7)

        # A second fetch reuses the same board rather than making another.
        self.client_get("/json/tasks")
        self.assertEqual(self.hamlet.realm.taskboard_set.count(), 1)

    def test_board_tells_the_workspace_timezone(self) -> None:
        self.login_user(self.hamlet)
        self.assertEqual(
            self.assert_json_success(self.client_get("/json/tasks"))["workspace_timezone"],
            "Asia/Jakarta",
        )

        AgentRealmSettings.objects.update_or_create(
            realm=self.hamlet.realm, defaults={"timezone": "Asia/Makassar"}
        )
        self.assertEqual(
            self.assert_json_success(self.client_get("/json/tasks"))["workspace_timezone"],
            "Asia/Makassar",
        )

    def test_unknown_board_is_rejected(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_get("/json/tasks", {"board_id": self.board.id + 999})
        self.assert_json_error(result, "Task board does not exist.")


class TaskCreateTest(TaskBoardTestCase):
    def test_create_card_records_origin_and_history(self) -> None:
        self.login_user(self.hamlet)
        stream = self.make_stream("release-plan")
        self.subscribe(self.hamlet, "release-plan")
        message_id = self.send_stream_message(self.hamlet, "release-plan", topic_name="cut-off")

        result = self.client_post(
            "/json/tasks",
            {
                "title": "Lock the October feature list",
                "body": "Decide the list before the cut-off.",
                "column_id": self.columns[0].id,
                "stream_id": stream.id,
                "topic": "cut-off",
                "origin_message_id": message_id,
                "labels": orjson.dumps(["ops"]).decode(),
                "checklist": orjson.dumps([{"text": "Ask product", "done": False}]).decode(),
            },
        )
        response = self.assert_json_success(result)
        self.assertEqual(response["display_id"], "GT-1")

        task = Task.objects.get(id=response["task_id"])
        self.assertEqual(task.stream_id, stream.id)
        self.assertEqual(task.topic, "cut-off")
        self.assertEqual(task.origin_message_id, message_id)
        self.assertEqual(task.labels, ["ops"])
        self.assertEqual(task.checklist, [{"text": "Ask product", "done": False}])

        history = TaskHistory.objects.filter(task=task)
        self.assert_length(history, 1)
        self.assertEqual(history[0].kind, TaskHistory.CREATED)

    def test_create_card_without_a_due_date_is_accepted(self) -> None:
        # The web form prefills a due date; the API does not, so a caller that
        # sends none gets a card without one.
        self.login_user(self.hamlet)

        result = self.client_post(
            "/json/tasks", {"title": "No deadline", "column_id": self.columns[0].id}
        )
        response = self.assert_json_success(result)

        self.assertIsNone(Task.objects.get(id=response["task_id"]).due_at)

    def test_counter_never_repeats(self) -> None:
        first = self.create_card(title="First")
        second = self.create_card(title="Second")
        self.assertEqual(first.display_id, "GT-1")
        self.assertEqual(second.display_id, "GT-2")

        first.delete()
        third = self.create_card(title="Third")
        self.assertEqual(third.display_id, "GT-3")

    def test_origin_channel_the_user_cannot_read_is_rejected(self) -> None:
        self.login_user(self.hamlet)
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(self.example_user("cordelia"), "secret-plan")

        result = self.client_post(
            "/json/tasks",
            {
                "title": "Read the private channel",
                "column_id": self.columns[0].id,
                "stream_id": private_stream.id,
            },
        )
        self.assert_json_error(result, "Invalid channel ID")

    def test_unknown_column_is_rejected(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_post(
            "/json/tasks",
            {"title": "Card without a column", "column_id": self.columns[-1].id + 999},
        )
        self.assert_json_error(result, "Task board column does not exist.")

    def test_label_limits(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_post(
            "/json/tasks",
            {
                "title": "Too many labels",
                "column_id": self.columns[0].id,
                "labels": orjson.dumps([f"label-{index}" for index in range(11)]).decode(),
            },
        )
        self.assert_json_error(result, "Too many labels.")

        result = self.client_post(
            "/json/tasks",
            {
                "title": "Label too long",
                "column_id": self.columns[0].id,
                "labels": orjson.dumps(["x" * 41]).decode(),
            },
        )
        self.assert_json_error(result, "Label is too long.")


class TaskAccessTest(TaskBoardTestCase):
    def test_card_from_a_private_channel_stays_hidden(self) -> None:
        cordelia = self.example_user("cordelia")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(cordelia, "secret-plan")

        card = do_create_task(
            user_profile=cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card only Cordelia may read",
            stream_id=private_stream.id,
            topic="plan",
        )
        manual_card = self.create_card(title="Card with no origin channel")

        visible_to_cordelia = {task.id for task in visible_tasks(cordelia, self.board)}
        self.assertEqual(visible_to_cordelia, {card.id, manual_card.id})

        visible_to_hamlet = {task.id for task in visible_tasks(self.hamlet, self.board)}
        self.assertEqual(visible_to_hamlet, {manual_card.id})

        self.login_user(self.hamlet)
        result = self.client_patch(f"/json/tasks/{card.id}", {"title": "Rename it"})
        self.assert_json_error(result, "Task does not exist.")

        result = self.client_get(f"/json/tasks/{card.id}/history")
        self.assert_json_error(result, "Task does not exist.")

    def test_event_audience_follows_the_origin_channel(self) -> None:
        cordelia = self.example_user("cordelia")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(cordelia, "secret-plan")

        card = do_create_task(
            user_profile=cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card only Cordelia may read",
            stream_id=private_stream.id,
        )
        self.assertEqual(task_event_audience(cordelia.realm, card), [cordelia.id])

        manual_card = self.create_card(title="Manual card")
        self.assertIn(self.hamlet.id, task_event_audience(self.hamlet.realm, manual_card))


class TaskUpdateTest(TaskBoardTestCase):
    def test_move_records_history_and_marks_done(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        done_column = self.column_named("Done")

        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": done_column.id})
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.column_id, done_column.id)
        self.assertIsNotNone(card.completed_at)

        moves = TaskHistory.objects.filter(task=card, kind=TaskHistory.MOVED)
        self.assert_length(moves, 1)
        self.assertEqual(moves[0].extra_data["to_column_name"], "Done")

        # Moving back out of the done column clears the completion time.
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[0].id})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertIsNone(card.completed_at)

    def test_reorder_inside_a_column_writes_no_move_history(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        result = self.client_patch(f"/json/tasks/{card.id}", {"position": "500.0"})
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.position, 500.0)
        self.assert_length(TaskHistory.objects.filter(task=card, kind=TaskHistory.MOVED), 0)

    def test_assign_and_unassign(self) -> None:
        self.login_user(self.hamlet)
        cordelia = self.example_user("cordelia")
        card = self.create_card()

        result = self.client_patch(f"/json/tasks/{card.id}", {"assignee_id": cordelia.id})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.assignee_id, cordelia.id)
        self.assert_length(TaskHistory.objects.filter(task=card, kind=TaskHistory.ASSIGNED), 1)

        result = self.client_patch(f"/json/tasks/{card.id}", {"clear_assignee": "true"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertIsNone(card.assignee_id)

    def test_edit_fields(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        result = self.client_patch(
            f"/json/tasks/{card.id}",
            {
                "title": "Renamed card",
                "body": "New description.",
                "blocked": "true",
                "due_at": "1790000000",
            },
        )
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.title, "Renamed card")
        self.assertEqual(card.body, "New description.")
        self.assertTrue(card.blocked)
        self.assertIsNotNone(card.due_at)

        result = self.client_patch(f"/json/tasks/{card.id}", {"clear_due_at": "true"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertIsNone(card.due_at)

    def test_empty_update_writes_no_history(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        result = self.client_patch(f"/json/tasks/{card.id}", {})
        self.assert_json_success(result)
        self.assert_length(TaskHistory.objects.filter(task=card), 1)

    def test_history_endpoint(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        self.client_patch(f"/json/tasks/{card.id}", {"title": "Renamed card"})

        result = self.client_get(f"/json/tasks/{card.id}/history")
        response = self.assert_json_success(result)
        self.assertEqual(
            [entry["kind"] for entry in response["history"]],
            [TaskHistory.EDITED, TaskHistory.CREATED],
        )

    def test_delete_card(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_success(result)
        self.assertFalse(Task.objects.filter(id=card.id).exists())

        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_error(result, "Task does not exist.")


class TaskBoardRenameTest(TaskBoardTestCase):
    def test_rename_board(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_patch(
            f"/json/task_boards/{self.board.id}", {"name": "October release"}
        )
        self.assert_json_success(result)

        self.board.refresh_from_db()
        self.assertEqual(self.board.name, "October release")

        result = self.client_patch(f"/json/task_boards/{self.board.id + 999}", {"name": "Nope"})
        self.assert_json_error(result, "Task board does not exist.")


class DoneWindowTest(TaskBoardTestCase):
    def test_old_done_cards_are_folded_away(self) -> None:
        done_column = self.column_named("Done")
        recent = self.create_card(title="Finished today", column=done_column)
        old = self.create_card(title="Finished long ago", column=done_column)

        recent.completed_at = timezone_now()
        recent.save(update_fields=["completed_at"])
        old.completed_at = timezone_now().replace(year=timezone_now().year - 1)
        old.save(update_fields=["completed_at"])

        folded = hidden_done_task_ids(self.columns, [recent, old])
        self.assertEqual(folded, {old.id})

    def test_column_without_a_window_folds_nothing(self) -> None:
        card = self.create_card()
        self.assertEqual(hidden_done_task_ids([self.columns[0]], [card]), set())


class WorkCountsTest(TaskBoardTestCase):
    def test_counts_before_any_board_exists(self) -> None:
        self.board.delete()
        self.login_user(self.hamlet)

        result = self.client_get("/json/tasks/counts")
        counts = self.assert_json_success(result)["counts"]
        self.assertEqual(
            counts,
            {"task_board": 0, "my_tasks": 0, "awaiting_my_review": 0, "agent_running": 0},
        )
        # Reading the counts does not create a board.
        self.assertFalse(TaskBoard.objects.filter(realm=self.hamlet.realm).exists())

    def test_counts_follow_assignee_reviewer_and_columns(self) -> None:
        cordelia = self.example_user("cordelia")
        review_column = self.column_named("Awaiting review")
        self.assertTrue(review_column.is_review)

        mine = self.create_card(title="Mine")
        mine.assignee = self.hamlet
        mine.save(update_fields=["assignee"])

        to_review = self.create_card(title="Review this", column=review_column)
        to_review.reviewer = self.hamlet
        to_review.save(update_fields=["reviewer"])

        # A reviewer outside the review column is not waiting on anyone yet.
        not_yet = self.create_card(title="Not ready")
        not_yet.reviewer = self.hamlet
        not_yet.save(update_fields=["reviewer"])

        finished = self.create_card(title="Finished", column=self.column_named("Done"))
        finished.assignee = self.hamlet
        finished.completed_at = timezone_now()
        finished.save(update_fields=["assignee", "completed_at"])

        someone_else = self.create_card(title="Cordelia's")
        someone_else.assignee = cordelia
        someone_else.save(update_fields=["assignee"])

        self.login_user(self.hamlet)
        counts = self.assert_json_success(self.client_get("/json/tasks/counts"))["counts"]
        self.assertEqual(counts["task_board"], 5)
        self.assertEqual(counts["my_tasks"], 1)
        self.assertEqual(counts["awaiting_my_review"], 1)
        self.assertEqual(counts["agent_running"], 0)

    def test_counts_skip_cards_the_user_cannot_read(self) -> None:
        cordelia = self.example_user("cordelia")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(cordelia, "secret-plan")
        do_create_task(
            user_profile=cordelia,
            board=self.board,
            column=self.columns[0],
            title="Private card",
            stream_id=private_stream.id,
            assignee=self.hamlet,
        )

        self.login_user(self.hamlet)
        counts = self.assert_json_success(self.client_get("/json/tasks/counts"))["counts"]
        self.assertEqual(counts["task_board"], 0)
        self.assertEqual(counts["my_tasks"], 0)

    def test_set_and_clear_reviewer(self) -> None:
        self.login_user(self.hamlet)
        cordelia = self.example_user("cordelia")
        card = self.create_card()

        result = self.client_patch(f"/json/tasks/{card.id}", {"reviewer_id": cordelia.id})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.reviewer_id, cordelia.id)

        result = self.client_patch(f"/json/tasks/{card.id}", {"clear_reviewer": "true"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertIsNone(card.reviewer_id)

    def test_create_with_reviewer(self) -> None:
        self.login_user(self.hamlet)
        cordelia = self.example_user("cordelia")
        result = self.client_post(
            "/json/tasks",
            {"title": "Needs review", "column_id": self.columns[0].id, "reviewer_id": cordelia.id},
        )
        task = Task.objects.get(id=self.assert_json_success(result)["task_id"])
        self.assertEqual(task.reviewer_id, cordelia.id)


class TaskIdPrefixTest(TaskBoardTestCase):
    def test_prefix_defaults_to_gt(self) -> None:
        self.assertEqual(realm_task_id_prefix(self.hamlet.realm), "GT")
        card = self.create_card()
        self.assertEqual(card.display_id, "GT-1")

    def test_workspace_prefix_is_used(self) -> None:
        AgentRealmSettings.objects.create(realm=self.hamlet.realm, task_id_prefix="ACME")
        self.assertEqual(realm_task_id_prefix(self.hamlet.realm), "ACME")

        self.login_user(self.hamlet)
        result = self.client_post(
            "/json/tasks", {"title": "Prefixed card", "column_id": self.columns[0].id}
        )
        response = self.assert_json_success(result)
        self.assertEqual(response["display_id"], "ACME-1")

        board_result = self.assert_json_success(self.client_get("/json/tasks"))
        self.assertEqual(board_result["tasks"][0]["display_id"], "ACME-1")


class TaskSourceTest(TaskBoardTestCase):
    def test_create_with_source(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_post(
            "/json/tasks",
            {"title": "From a brief", "column_id": self.columns[0].id, "source": "brief"},
        )
        task = Task.objects.get(id=self.assert_json_success(result)["task_id"])
        self.assertEqual(task.source, "brief")

        board_result = self.assert_json_success(self.client_get("/json/tasks"))
        listed = next(item for item in board_result["tasks"] if item["id"] == task.id)
        self.assertEqual(listed["source"], "brief")

        # Omitting it keeps the manual default (05-D6).
        result = self.client_post(
            "/json/tasks", {"title": "No source given", "column_id": self.columns[0].id}
        )
        task = Task.objects.get(id=self.assert_json_success(result)["task_id"])
        self.assertEqual(task.source, "manual")

    def test_invalid_source_is_rejected(self) -> None:
        self.login_user(self.hamlet)
        result = self.client_post(
            "/json/tasks",
            {"title": "Bad source", "column_id": self.columns[0].id, "source": "nonsense"},
        )
        self.assert_json_error(result, "Invalid source")


class TaskPriorityTest(TaskBoardTestCase):
    def test_priority_defaults_to_none_and_is_set_on_create_and_update(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        self.assertEqual(card.priority, 0)

        result = self.client_post(
            "/json/tasks",
            {"title": "Urgent", "column_id": self.columns[0].id, "priority": "3"},
        )
        urgent = Task.objects.get(id=self.assert_json_success(result)["task_id"])
        self.assertEqual(urgent.priority, 3)

        board = self.assert_json_success(self.client_get("/json/tasks"))
        listed = {item["id"]: item for item in board["tasks"]}
        self.assertEqual(listed[urgent.id]["priority"], 3)
        self.assertEqual(listed[card.id]["priority"], 0)

        result = self.client_patch(f"/json/tasks/{card.id}", {"priority": "1"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.priority, 1)
        self.assertEqual(
            TaskHistory.objects.get(task=card, kind=TaskHistory.EDITED).extra_data,
            {"fields": ["priority"]},
        )

        result = self.client_patch(f"/json/tasks/{card.id}", {"priority": "0"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.priority, 0)

    def test_invalid_priority_is_rejected_and_changes_nothing(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        for bad in ["4", "-1", "high", "1.5", ""]:
            result = self.client_patch(f"/json/tasks/{card.id}", {"priority": bad})
            self.assert_json_error_contains(result, "priority")
            result = self.client_post(
                "/json/tasks",
                {"title": "Bad priority", "column_id": self.columns[0].id, "priority": bad},
            )
            self.assert_json_error_contains(result, "priority")
        card.refresh_from_db()
        self.assertEqual(card.priority, 0)
        self.assertFalse(Task.objects.filter(title="Bad priority").exists())
        self.assert_length(TaskHistory.objects.filter(task=card, kind=TaskHistory.EDITED), 0)

    def test_priority_change_is_sent_in_the_task_event(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        with self.capture_send_event_calls(expected_num_events=1) as events:
            self.assert_json_success(self.client_patch(f"/json/tasks/{card.id}", {"priority": "2"}))
        event = events[0]["event"]
        self.assertEqual(event["op"], "update")
        self.assertEqual(event["task"]["priority"], 2)


class TaskLocalizedColumnsTest(ZulipTestCase):
    def test_new_board_uses_indonesian_columns_for_id_workspaces(self) -> None:
        hamlet = self.example_user("hamlet")
        AgentRealmSettings.objects.create(realm=hamlet.realm, agent_language="id")
        board = get_or_create_default_board(hamlet.realm)
        names = [column.name for column in board.columns.order_by("order")]
        self.assertEqual(names, ["Belum", "Dikerjakan", "Review", "Selesai"])

    def test_new_board_defaults_to_english_without_workspace_settings(self) -> None:
        hamlet = self.example_user("hamlet")
        board = get_or_create_default_board(hamlet.realm)
        names = [column.name for column in board.columns.order_by("order")]
        self.assertEqual(names, ["Inbox", "In progress", "Awaiting review", "Done"])


class TaskReassignmentPermissionTest(TaskBoardTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.cordelia = self.example_user("cordelia")
        self.iago = self.example_user("iago")
        self.stream = self.make_stream("task-room")
        self.subscribe(self.hamlet, "task-room")
        self.subscribe(self.cordelia, "task-room")

    def card_in_room(self) -> Task:
        return do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.columns[0],
            title="Room card",
            stream_id=self.stream.id,
            topic="general",
        )

    def test_bystander_cannot_edit_or_delete(self) -> None:
        card = self.card_in_room()
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"title": "Hijacked"})
        self.assert_json_error(result, "You do not have permission to change this task.")
        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_error(result, "You do not have permission to change this task.")
        card.refresh_from_db()
        self.assertEqual(card.title, "Room card")

    def test_bystander_moves_card_and_history_names_actor(self) -> None:
        card = self.card_in_room()
        self.login_user(self.cordelia)
        result = self.client_patch(
            f"/json/tasks/{card.id}", {"column_id": self.columns[1].id, "position": "250.0"}
        )
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.column_id, self.columns[1].id)
        self.assertEqual(card.position, 250.0)
        entry = TaskHistory.objects.get(task=card, kind=TaskHistory.MOVED)
        self.assertEqual(entry.acting_user_id, self.cordelia.id)
        self.assertEqual(entry.extra_data["to_column_name"], self.columns[1].name)

    def test_bystander_reorders_inside_a_column(self) -> None:
        card = self.card_in_room()
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"position": "42.0"})
        self.assert_json_success(result)
        card.refresh_from_db()
        self.assertEqual(card.position, 42.0)

    def test_bystander_cannot_mix_a_move_with_an_edit(self) -> None:
        card = self.card_in_room()
        self.login_user(self.cordelia)
        edits: list[dict[str, str]] = [
            {"title": "Hijacked"},
            {"body": "New body"},
            {"blocked": "true"},
            {"labels": orjson.dumps(["x"]).decode()},
            {"checklist": orjson.dumps([{"text": "a", "done": False}]).decode()},
            {"due_at": "1893456000"},
            {"clear_due_at": "true"},
            {"priority": "3"},
            {"assignee_id": str(self.cordelia.id)},
            {"clear_assignee": "true"},
            {"reviewer_id": str(self.cordelia.id)},
            {"clear_reviewer": "true"},
        ]
        for edit in edits:
            result = self.client_patch(
                f"/json/tasks/{card.id}", {"column_id": self.columns[1].id, **edit}
            )
            self.assert_json_error(result, "You do not have permission to change this task.")
        card.refresh_from_db()
        self.assertEqual(card.column_id, self.columns[0].id)
        self.assertEqual(card.title, "Room card")
        self.assertIsNone(card.assignee_id)
        self.assert_length(TaskHistory.objects.filter(task=card, kind=TaskHistory.MOVED), 0)

    def test_guest_cannot_move_a_card(self) -> None:
        guest = self.example_user("polonius")
        card = self.create_card()
        self.login_user(guest)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[1].id})
        self.assert_json_error(result, "You do not have permission to change this task.")
        card.refresh_from_db()
        self.assertEqual(card.column_id, self.columns[0].id)

    def test_guest_with_a_card_role_may_still_move(self) -> None:
        guest = self.example_user("polonius")
        card = self.create_card()
        card.assignee = guest
        card.save(update_fields=["assignee"])
        self.login_user(guest)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[1].id})
        self.assert_json_success(result)

    def test_member_cannot_move_a_card_they_cannot_see(self) -> None:
        private = self.make_stream("task-private", invite_only=True)
        self.subscribe(self.hamlet, "task-private")
        card = do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.columns[0],
            title="Hidden card",
            stream_id=private.id,
            topic="general",
        )
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[1].id})
        self.assert_json_error(result, "Task does not exist.")

    def test_creator_pic_and_admin_may_move(self) -> None:
        card = self.card_in_room()
        self.login_user(self.hamlet)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[1].id})
        self.assert_json_success(result)

        card.assignee = self.cordelia
        card.save(update_fields=["assignee"])
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[2].id})
        self.assert_json_success(result)

        self.login_user(self.iago)
        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_success(result)

    def test_reviewer_may_move(self) -> None:
        card = self.card_in_room()
        card.reviewer = self.cordelia
        card.save(update_fields=["reviewer"])
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[3].id})
        self.assert_json_success(result)

    def test_room_owner_may_move(self) -> None:
        from zerver.actions.streams import do_change_stream_group_based_setting
        from zerver.actions.user_groups import check_add_user_group

        card = self.card_in_room()
        owner_group = check_add_user_group(
            self.hamlet.realm, "task-room-owners", [self.cordelia], acting_user=self.hamlet
        )
        do_change_stream_group_based_setting(
            self.stream, "can_administer_channel_group", owner_group, acting_user=self.hamlet
        )
        self.login_user(self.cordelia)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": self.columns[1].id})
        self.assert_json_success(result)


class TaskStatusNoticeTest(TaskBoardTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.stream = self.make_stream("task-room")
        self.subscribe(self.hamlet, "task-room")

    def move_card(self, title: str = "Room card") -> Task:
        card = do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.columns[0],
            title=title,
            stream_id=self.stream.id,
            topic="general",
        )
        do_move_task(user_profile=self.hamlet, task=card, column=self.columns[1], position=None)
        return card

    def test_notice_is_off_by_default(self) -> None:
        before = self.get_last_message().id
        self.move_card()
        self.assertEqual(self.get_last_message().id, before)

    def test_notice_posts_when_enabled(self) -> None:
        AgentRealmSettings.objects.create(realm=self.hamlet.realm, task_status_notices=True)
        before = self.get_last_message().id
        self.move_card()
        message = self.get_last_message()
        self.assertNotEqual(message.id, before)
        self.assertEqual(message.recipient.type_id, self.stream.id)
        self.assertEqual(message.topic_name(), "general")
        self.assertIn("`Room card`", message.content)
        self.assertIn(f"`{self.columns[1].name}`", message.content)

    def test_notice_cannot_mention_anyone(self) -> None:
        AgentRealmSettings.objects.create(realm=self.hamlet.realm, task_status_notices=True)
        self.move_card(title="Ping @**all** `now`")
        message = self.get_last_message()
        self.assertIn("`Ping @**all** 'now'`", message.content)
        assert message.rendered_content is not None
        self.assertNotIn('data-user-id="*"', message.rendered_content)


class TaskNoteTest(TaskBoardTestCase):
    def add_note(self, card: Task, content: str = "Waiting on the design review.") -> int:
        result = self.client_post(f"/json/tasks/{card.id}/notes", {"content": content})
        return self.assert_json_success(result)["note"]["id"]

    def test_add_note_renders_records_history_and_notifies_the_audience(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        with self.capture_send_event_calls(expected_num_events=2) as events:
            result = self.client_post(
                f"/json/tasks/{card.id}/notes", {"content": "  Check **the numbers**  "}
            )
        note = self.assert_json_success(result)["note"]

        self.assertEqual(note["task_id"], card.id)
        self.assertEqual(note["author_id"], self.hamlet.id)
        self.assertEqual(note["content"], "Check **the numbers**")
        self.assertEqual(note["rendered_content"], "<p>Check <strong>the numbers</strong></p>")
        self.assertEqual(TaskNote.objects.get(id=note["id"]).task_id, card.id)

        history = TaskHistory.objects.get(task=card, kind=TaskHistory.NOTE_ADDED)
        self.assertEqual(history.acting_user_id, self.hamlet.id)
        self.assertEqual(history.extra_data, {"note_id": note["id"]})

        audience = task_event_audience(self.hamlet.realm, card)
        note_event = events[0]["event"]
        self.assertEqual(sorted(events[0]["users"]), sorted(audience))
        check_task_note_add("events[0]", {**note_event, "id": 0})
        self.assertEqual(note_event["note"], note)

        update_event = events[1]["event"]
        self.assertEqual(sorted(events[1]["users"]), sorted(audience))
        check_task_update("events[1]", {**update_event, "id": 0})
        self.assertEqual(update_event["task"]["note_count"], 1)

    def test_blank_or_oversized_note_is_rejected(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()

        for content in ["", "   \n  "]:
            result = self.client_post(f"/json/tasks/{card.id}/notes", {"content": content})
            self.assert_json_error(result, "content cannot be blank")

        result = self.client_post(
            f"/json/tasks/{card.id}/notes", {"content": "x" * (TaskNote.MAX_CONTENT_LENGTH + 1)}
        )
        self.assert_json_error(result, "content is too long (limit: 10000 characters)")
        self.assertFalse(TaskNote.objects.filter(task=card).exists())

        self.add_note(card, "x" * TaskNote.MAX_CONTENT_LENGTH)
        self.assertEqual(TaskNote.objects.filter(task=card).count(), 1)

    def test_note_on_a_card_the_user_cannot_read_is_rejected(self) -> None:
        cordelia = self.example_user("cordelia")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(cordelia, "secret-plan")
        card = do_create_task(
            user_profile=cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card only Cordelia may read",
            stream_id=private_stream.id,
        )
        self.login_user(cordelia)
        note_id = self.add_note(card)

        self.login_user(self.hamlet)
        result = self.client_post(f"/json/tasks/{card.id}/notes", {"content": "Let me in"})
        self.assert_json_error(result, "Task does not exist.")
        result = self.client_get(f"/json/tasks/{card.id}/notes")
        self.assert_json_error(result, "Task does not exist.")
        result = self.client_delete(f"/json/tasks/{card.id}/notes/{note_id}")
        self.assert_json_error(result, "Task does not exist.")
        self.assertEqual(TaskNote.objects.filter(task=card).count(), 1)

    def test_notes_are_listed_oldest_first_and_counted_on_the_board(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        other_card = self.create_card(title="A card without notes")
        first_id = self.add_note(card, "First")
        second_id = self.add_note(card, "Second")

        result = self.client_get(f"/json/tasks/{card.id}/notes")
        notes = self.assert_json_success(result)["notes"]
        self.assertEqual([note["id"] for note in notes], [first_id, second_id])
        self.assertEqual(
            set(notes[0]),
            {"id", "task_id", "author_id", "content", "rendered_content", "date_created"},
        )

        result = self.client_get("/json/tasks")
        counts = {
            task["id"]: task["note_count"] for task in self.assert_json_success(result)["tasks"]
        }
        self.assertEqual(counts, {card.id: 2, other_card.id: 0})

    def test_author_and_admin_may_delete_a_note_but_nobody_else(self) -> None:
        card = self.create_card()
        cordelia = self.example_user("cordelia")
        self.login_user(cordelia)
        note_id = self.add_note(card)

        self.login_user(self.example_user("othello"))
        result = self.client_delete(f"/json/tasks/{card.id}/notes/{note_id}")
        self.assert_json_error(result, "Only the author or an administrator can delete a note.")
        self.assertTrue(TaskNote.objects.filter(id=note_id).exists())

        self.login_user(cordelia)
        with self.capture_send_event_calls(expected_num_events=2) as events:
            result = self.client_delete(f"/json/tasks/{card.id}/notes/{note_id}")
        self.assert_json_success(result)
        self.assertFalse(TaskNote.objects.filter(id=note_id).exists())
        remove_event = events[0]["event"]
        check_task_note_remove("events[0]", {**remove_event, "id": 0})
        self.assertEqual(remove_event["note_id"], note_id)
        self.assertEqual(events[1]["event"]["task"]["note_count"], 0)

        later_note_id = self.add_note(card)
        self.login_user(self.example_user("iago"))
        result = self.client_delete(f"/json/tasks/{card.id}/notes/{later_note_id}")
        self.assert_json_success(result)
        self.assertFalse(TaskNote.objects.filter(id=later_note_id).exists())

    def test_note_of_another_card_cannot_be_deleted_through_this_one(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        other_card = self.create_card(title="Another card")
        note_id = self.add_note(other_card)

        result = self.client_delete(f"/json/tasks/{card.id}/notes/{note_id}")
        self.assert_json_error(result, "Note does not exist.")
        self.assertTrue(TaskNote.objects.filter(id=note_id).exists())

    def test_deleting_a_card_deletes_its_notes(self) -> None:
        self.login_user(self.hamlet)
        card = self.create_card()
        self.add_note(card)

        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_success(result)
        self.assertFalse(TaskNote.objects.filter(task_id=card.id).exists())


class TaskNoteMentionTest(TaskBoardTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.cordelia = self.example_user("cordelia")
        self.bot = get_system_bot(settings.NOTIFICATION_BOT, self.hamlet.realm_id)

    def mention(self, user: UserProfile) -> str:
        return f"@**{user.full_name}|{user.id}**"

    def post_note(self, author: UserProfile, card: Task, content: str) -> dict[str, Any]:
        self.login_user(author)
        result = self.client_post(f"/json/tasks/{card.id}/notes", {"content": content})
        return self.assert_json_success(result)

    def notification_messages(self, user: UserProfile) -> list[Message]:
        return list(
            Message.objects.filter(
                realm_id=user.realm_id, sender=self.bot, usermessage__user_profile_id=user.id
            )
        )

    def test_mention_opens_a_need_sends_a_direct_message_and_an_event(self) -> None:
        card = self.create_card(title="Lock the October feature list")

        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            response = self.post_note(
                self.hamlet, card, f"{self.mention(self.cordelia)} take a look"
            )

        note = TaskNote.objects.get(task=card)
        notification = TaskNotification.objects.get()
        self.assertEqual(notification.user_id, self.cordelia.id)
        self.assertEqual(notification.actor_id, self.hamlet.id)
        self.assertEqual(notification.kind, TaskNotification.MENTION)
        self.assertEqual(notification.note_id, note.id)
        self.assertIsNone(notification.resolved_at)
        self.assertEqual(response["ignored_mentions"], [])

        [message] = self.notification_messages(self.cordelia)
        self.assertIn("`GT-1 Lock the October feature list`", message.content)
        self.assertIn(f"[Open the card]({self.hamlet.realm.url}/#tasks/{card.id})", message.content)
        self.assertIn(f"@_**{self.hamlet.full_name}|{self.hamlet.id}**", message.content)

        [notification_call] = [
            call
            for call in send_event.call_args_list
            if call.args[1]["type"] == "task_notification"
        ]
        event = notification_call.args[1]
        check_task_notification_add("event", {**event, "id": 0})
        self.assertEqual(
            event, {"type": "task_notification", "op": "add", "task_id": card.id, "kind": "mention"}
        )
        self.assertEqual(notification_call.args[2], [self.cordelia.id])

    def test_author_bots_wildcards_and_repeats_notify_at_most_once(self) -> None:
        card = self.create_card()
        bot_user = self.example_user("default_bot")
        content = " ".join(
            [
                self.mention(self.hamlet),
                self.mention(self.cordelia),
                self.mention(self.cordelia),
                self.mention(bot_user),
                "@**all** @**topic**",
            ]
        )

        response = self.post_note(self.hamlet, card, content)

        self.assertEqual(response["ignored_mentions"], [])
        self.assertEqual(
            list(TaskNotification.objects.values_list("user_id", flat=True)), [self.cordelia.id]
        )
        self.assert_length(self.notification_messages(self.cordelia), 1)
        self.assertEqual(self.notification_messages(self.hamlet), [])
        self.assertEqual(self.notification_messages(bot_user), [])

    def test_silent_mention_does_not_notify(self) -> None:
        card = self.create_card()
        self.post_note(self.hamlet, card, f"@_**{self.cordelia.full_name}|{self.cordelia.id}**")
        self.assertFalse(TaskNotification.objects.exists())

    def test_member_who_cannot_read_the_card_is_reported_and_not_notified(self) -> None:
        iago = self.example_user("iago")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(self.cordelia, "secret-plan")
        self.subscribe(iago, "secret-plan")
        card = do_create_task(
            user_profile=self.cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card for the private channel",
            stream_id=private_stream.id,
        )

        response = self.post_note(
            iago, card, f"{self.mention(self.hamlet)} {self.mention(self.cordelia)}"
        )

        self.assertEqual(response["ignored_mentions"], [self.hamlet.id])
        self.assertEqual(
            list(TaskNotification.objects.values_list("user_id", flat=True)), [self.cordelia.id]
        )
        self.assertEqual(self.notification_messages(self.hamlet), [])

    def test_opening_the_card_resolves_the_open_notifications_once(self) -> None:
        card = self.create_card()
        self.post_note(self.hamlet, card, f"{self.mention(self.cordelia)} first")
        self.post_note(self.hamlet, card, f"{self.mention(self.cordelia)} second")
        other_card = self.create_card(title="Another card")
        self.post_note(self.hamlet, other_card, f"{self.mention(self.cordelia)} elsewhere")

        self.login_user(self.cordelia)
        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            result = self.client_post(f"/json/tasks/{card.id}/notifications/resolve")
        self.assert_json_success(result)

        open_task_ids = TaskNotification.objects.filter(resolved_at__isnull=True).values_list(
            "task_id", flat=True
        )
        self.assertEqual(list(open_task_ids), [other_card.id])
        [call] = send_event.call_args_list
        event = call.args[1]
        check_task_notification_resolve("event", {**event, "id": 0})
        self.assertEqual(event, {"type": "task_notification", "op": "resolve", "task_id": card.id})
        self.assertEqual(call.args[2], [self.cordelia.id])

        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            result = self.client_post(f"/json/tasks/{card.id}/notifications/resolve")
        self.assert_json_success(result)
        send_event.assert_not_called()

    def test_resolving_a_card_the_user_cannot_read_is_rejected(self) -> None:
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(self.cordelia, "secret-plan")
        card = do_create_task(
            user_profile=self.cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card only Cordelia may read",
            stream_id=private_stream.id,
        )
        self.login_user(self.hamlet)
        result = self.client_post(f"/json/tasks/{card.id}/notifications/resolve")
        self.assert_json_error(result, "Task does not exist.")

    def assign(self, actor: UserProfile, card: Task, assignee: UserProfile) -> None:
        self.login_user(actor)
        result = self.client_patch(f"/json/tasks/{card.id}", {"assignee_id": assignee.id})
        self.assert_json_success(result)

    def test_new_responsible_member_gets_a_need_a_direct_message_and_an_event(self) -> None:
        card = self.create_card(title="Lock the October feature list")

        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            self.assign(self.hamlet, card, self.cordelia)

        notification = TaskNotification.objects.get()
        self.assertEqual(notification.user_id, self.cordelia.id)
        self.assertEqual(notification.actor_id, self.hamlet.id)
        self.assertEqual(notification.kind, TaskNotification.ASSIGNED)
        self.assertIsNone(notification.note)

        [message] = self.notification_messages(self.cordelia)
        self.assertIn(
            f"@_**{self.hamlet.full_name}|{self.hamlet.id}** made you responsible", message.content
        )
        self.assertIn("`GT-1 Lock the October feature list`", message.content)
        self.assertIn(f"[Open the card]({self.hamlet.realm.url}/#tasks/{card.id})", message.content)

        [call] = [c for c in send_event.call_args_list if c.args[1]["type"] == "task_notification"]
        check_task_notification_add("event", {**call.args[1], "id": 0})
        self.assertEqual(call.args[1]["kind"], "assigned")
        self.assertEqual(call.args[2], [self.cordelia.id])

    def test_assigning_oneself_clearing_or_repeating_the_assignee_notifies_nobody(self) -> None:
        card = self.create_card()
        self.assign(self.hamlet, card, self.hamlet)

        self.assign(self.hamlet, card, self.cordelia)
        self.assertEqual(TaskNotification.objects.count(), 1)
        self.assign(self.hamlet, card, self.cordelia)
        self.assertEqual(TaskNotification.objects.count(), 1)
        self.assert_length(self.notification_messages(self.cordelia), 1)

        result = self.client_patch(f"/json/tasks/{card.id}", {"clear_assignee": "true"})
        self.assert_json_success(result)
        self.assertEqual(TaskNotification.objects.count(), 1)

    def test_assigning_a_bot_notifies_nobody(self) -> None:
        card = self.create_card()
        bot_user = self.example_user("default_bot")
        self.assign(self.hamlet, card, bot_user)

        self.assertFalse(TaskNotification.objects.exists())
        self.assertEqual(self.notification_messages(bot_user), [])

    def test_assigning_a_member_who_cannot_read_the_card_notifies_nobody(self) -> None:
        iago = self.example_user("iago")
        private_stream = self.make_stream("secret-plan", invite_only=True)
        self.subscribe(self.cordelia, "secret-plan")
        self.subscribe(iago, "secret-plan")
        card = do_create_task(
            user_profile=self.cordelia,
            board=self.board,
            column=self.columns[0],
            title="Card for the private channel",
            stream_id=private_stream.id,
        )

        self.assign(iago, card, self.hamlet)

        self.assertFalse(TaskNotification.objects.exists())
        self.assertEqual(self.notification_messages(self.hamlet), [])

    def create_assigned_card(self, creator: UserProfile, assignee: UserProfile) -> dict[str, Any]:
        self.login_user(creator)
        result = self.client_post(
            "/json/tasks",
            {
                "title": "Lock the October feature list",
                "column_id": self.columns[0].id,
                "assignee_id": assignee.id,
            },
        )
        return self.assert_json_success(result)

    def test_card_created_for_another_member_notifies_them(self) -> None:
        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            response = self.create_assigned_card(self.hamlet, self.cordelia)

        notification = TaskNotification.objects.get()
        self.assertEqual(notification.task_id, response["task_id"])
        self.assertEqual(notification.user_id, self.cordelia.id)
        self.assertEqual(notification.actor_id, self.hamlet.id)
        self.assertEqual(notification.kind, TaskNotification.ASSIGNED)

        [message] = self.notification_messages(self.cordelia)
        self.assertIn(
            f"@_**{self.hamlet.full_name}|{self.hamlet.id}** made you responsible", message.content
        )
        self.assertIn("`GT-1 Lock the October feature list`", message.content)

        [call] = [c for c in send_event.call_args_list if c.args[1]["type"] == "task_notification"]
        check_task_notification_add("event", {**call.args[1], "id": 0})
        self.assertEqual(call.args[1]["kind"], "assigned")
        self.assertEqual(call.args[2], [self.cordelia.id])

    def test_card_created_for_oneself_or_a_bot_notifies_nobody(self) -> None:
        self.create_assigned_card(self.hamlet, self.hamlet)
        self.create_assigned_card(self.hamlet, self.example_user("default_bot"))

        self.assertFalse(TaskNotification.objects.exists())
        self.assertEqual(self.notification_messages(self.hamlet), [])

    def test_deleting_a_note_or_a_card_deletes_its_notifications(self) -> None:
        card = self.create_card()
        self.post_note(self.hamlet, card, f"{self.mention(self.cordelia)} first")
        self.post_note(self.hamlet, card, f"{self.mention(self.cordelia)} second")
        first_note = TaskNote.objects.filter(task=card).first()
        assert first_note is not None

        result = self.client_delete(f"/json/tasks/{card.id}/notes/{first_note.id}")
        self.assert_json_success(result)
        self.assertEqual(TaskNotification.objects.count(), 1)

        result = self.client_delete(f"/json/tasks/{card.id}")
        self.assert_json_success(result)
        self.assertFalse(TaskNotification.objects.exists())


class TaskReviewTest(TaskBoardTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.cordelia = self.example_user("cordelia")
        self.othello = self.example_user("othello")
        self.iago = self.example_user("iago")
        self.bot = get_system_bot(settings.NOTIFICATION_BOT, self.hamlet.realm_id)
        self.review = self.column_named("Awaiting review")
        self.in_progress = self.column_named("In progress")
        self.done = self.column_named("Done")

    def create_reviewed_card(
        self, *, column: TaskBoardColumn | None = None, reviewer: UserProfile | None = None
    ) -> Task:
        return do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=column or self.in_progress,
            title="Lock the October feature list",
            assignee=self.othello,
            reviewer=reviewer or self.cordelia,
        )

    def notification_messages(self, user: UserProfile) -> list[Message]:
        return list(
            Message.objects.filter(
                realm_id=user.realm_id, sender=self.bot, usermessage__user_profile_id=user.id
            )
            .exclude(content__contains="made you responsible")
            .order_by("id")
        )

    def move(self, actor: UserProfile, card: Task, column: TaskBoardColumn) -> None:
        self.login_user(actor)
        result = self.client_patch(f"/json/tasks/{card.id}", {"column_id": column.id})
        self.assert_json_success(result)

    def decide(
        self, actor: UserProfile, card: Task, decision: str, note: str | None = None
    ) -> "TestHttpResponse":
        self.login_user(actor)
        params = {"decision": decision}
        if note is not None:
            params["note"] = note
        return self.client_post(f"/json/tasks/{card.id}/review", params)

    def open_review_requests(self) -> list[TaskNotification]:
        return list(
            TaskNotification.objects.filter(kind=TaskNotification.REVIEW, resolved_at__isnull=True)
        )

    def review_needs(self, user: UserProfile) -> list[needs.NeedItem]:
        return needs.list_needs(user, kind="card_review", status="open", since=None)["items"]

    def test_card_entering_review_asks_the_reviewer(self) -> None:
        card = self.create_reviewed_card()

        with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
            self.move(self.othello, card, self.review)

        [notification] = self.open_review_requests()
        self.assertEqual(notification.user_id, self.cordelia.id)
        self.assertEqual(notification.actor_id, self.othello.id)
        self.assertEqual(notification.task_id, card.id)

        [message] = self.notification_messages(self.cordelia)
        self.assertIn(
            f"@_**{self.othello.full_name}|{self.othello.id}** asked for your review of",
            message.content,
        )
        self.assertIn("`GT-1 Lock the October feature list`", message.content)
        self.assertIn(f"[Open the card]({self.hamlet.realm.url}/#tasks/{card.id})", message.content)

        [call] = [c for c in send_event.call_args_list if c.args[1]["type"] == "task_notification"]
        check_task_notification_add("event", {**call.args[1], "id": 0})
        self.assertEqual(call.args[1]["kind"], "review")
        self.assertEqual(call.args[2], [self.cordelia.id])

        [item] = self.review_needs(self.cordelia)
        self.assertEqual(item["id"], f"card_review:{notification.id}")
        self.assertEqual(item["task"], {"id": card.id, "display_id": "GT-1", "title": card.title})
        self.assertFalse(item["expired"])
        counts = needs.list_needs(self.cordelia, kind=None, status="open", since=None)["counts"]
        self.assertEqual(counts["card_review"], 1)

    def test_card_created_in_review_asks_the_reviewer(self) -> None:
        self.create_reviewed_card(column=self.review)

        self.assert_length(self.open_review_requests(), 1)

    def test_nobody_is_asked_when_there_is_no_one_to_ask(self) -> None:
        card = do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.in_progress,
            title="No reviewer",
        )
        self.move(self.hamlet, card, self.review)

        # The reviewer moving the card themselves already knows about it.
        own_card = self.create_reviewed_card()
        self.move(self.cordelia, own_card, self.review)
        # A bot reviewer has no inbox.
        bot_card = self.create_reviewed_card(reviewer=self.example_user("default_bot"))
        self.move(self.hamlet, bot_card, self.review)

        self.assertEqual(self.open_review_requests(), [])

    def test_staying_in_review_asks_once(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        self.login_user(self.hamlet)
        result = self.client_patch(f"/json/tasks/{card.id}", {"position": 5.0})
        self.assert_json_success(result)
        self.move(self.hamlet, card, self.review)

        self.assert_length(TaskNotification.objects.filter(kind=TaskNotification.REVIEW), 1)
        self.assert_length(self.notification_messages(self.cordelia), 1)

    def test_opening_the_card_does_not_close_the_request(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        self.login_user(self.cordelia)
        result = self.client_post(f"/json/tasks/{card.id}/notifications/resolve")
        self.assert_json_success(result)

        self.assert_length(self.open_review_requests(), 1)
        self.assert_length(self.review_needs(self.cordelia), 1)

    def test_request_stays_listed_for_weeks_but_not_forever(self) -> None:
        card = self.create_reviewed_card(column=self.review)
        notification = TaskNotification.objects.get(task=card, kind=TaskNotification.REVIEW)

        notification.date_created = timezone_now() - timedelta(days=34)
        notification.save(update_fields=["date_created"])
        self.assert_length(self.review_needs(self.cordelia), 1)

        notification.date_created = timezone_now() - timedelta(days=100)
        notification.save(update_fields=["date_created"])
        self.assertEqual(self.review_needs(self.cordelia), [])

    def test_request_closes_when_the_card_leaves_review_by_any_path(self) -> None:
        for destination in (self.in_progress, self.done, self.columns[0]):
            card = self.create_reviewed_card(column=self.review)
            with mock.patch("zerver.actions.tasks.send_event_on_commit") as send_event:
                self.move(self.iago, card, destination)

            self.assertEqual(self.open_review_requests(), [])
            self.assertEqual(self.review_needs(self.cordelia), [])
            [call] = [
                c for c in send_event.call_args_list if c.args[1]["type"] == "task_notification"
            ]
            check_task_notification_resolve("event", {**call.args[1], "id": 0})
            self.assertEqual(call.args[2], [self.cordelia.id])
            Task.objects.filter(id=card.id).delete()

    def test_request_closes_when_the_card_is_moved_by_an_action(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        do_move_task(user_profile=self.hamlet, task=card, column=self.in_progress, position=None)

        self.assertEqual(self.open_review_requests(), [])

    def test_changing_the_reviewer_moves_the_request(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        self.login_user(self.hamlet)
        result = self.client_patch(f"/json/tasks/{card.id}", {"reviewer_id": self.iago.id})
        self.assert_json_success(result)

        [notification] = self.open_review_requests()
        self.assertEqual(notification.user_id, self.iago.id)
        self.assertEqual(self.review_needs(self.cordelia), [])

        result = self.client_patch(f"/json/tasks/{card.id}", {"clear_reviewer": "true"})
        self.assert_json_success(result)
        self.assertEqual(self.open_review_requests(), [])

    def test_reviewer_approves_and_the_assignee_is_told(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        result = self.decide(self.cordelia, card, "approve")
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.done.id)
        self.assertIsNotNone(card.completed_at)
        self.assertEqual(self.open_review_requests(), [])
        self.assertEqual(self.review_needs(self.cordelia), [])
        history = TaskHistory.objects.filter(task=card, kind=TaskHistory.MOVED).first()
        assert history is not None
        self.assertEqual(history.acting_user_id, self.cordelia.id)
        self.assertEqual(history.extra_data["to_column_name"], "Done")

        [message] = self.notification_messages(self.othello)
        self.assertIn(
            f"@_**{self.cordelia.full_name}|{self.cordelia.id}** approved", message.content
        )
        self.assertIn("`GT-1 Lock the October feature list`", message.content)
        self.assertIn(f"[Open the card]({self.hamlet.realm.url}/#tasks/{card.id})", message.content)

    def test_reviewer_asks_for_changes_with_a_note(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        result = self.decide(self.cordelia, card, "request_changes", "Please add the pricing table")
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.in_progress.id)
        self.assertIsNone(card.completed_at)
        self.assertEqual(self.open_review_requests(), [])
        note = TaskNote.objects.get(task=card)
        self.assertEqual(note.author_id, self.cordelia.id)
        self.assertEqual(note.content, "Please add the pricing table")

        [message] = self.notification_messages(self.othello)
        self.assertIn("asked for changes on", message.content)
        self.assertIn("Please add the pricing table", message.content)

    def test_a_failing_note_leaves_the_card_unmoved_and_the_request_open(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        with (
            mock.patch("zerver.actions.tasks.add_task_note", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self.decide(self.cordelia, card, "request_changes", "Please add the pricing table")

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.review.id)
        self.assertIsNone(card.completed_at)
        self.assert_length(self.open_review_requests(), 1)
        self.assertFalse(TaskNote.objects.filter(task=card).exists())
        self.assertFalse(TaskHistory.objects.filter(task=card, kind=TaskHistory.MOVED).exists())
        self.assertEqual(self.notification_messages(self.othello), [])

    def test_decision_is_checked_on_the_card_as_it_is_now(self) -> None:
        card = self.create_reviewed_card(column=self.review)
        stale_card = Task.objects.get(id=card.id)

        # Dragged out of review after the request loaded the card.
        do_move_task(user_profile=self.hamlet, task=card, column=self.in_progress, position=None)
        with self.assertRaisesRegex(JsonableError, "This card is not awaiting review."):
            do_review_task(user_profile=self.cordelia, task=stale_card, approved=True, note="x")

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.in_progress.id)
        self.assertFalse(TaskNote.objects.filter(task=card).exists())
        self.assertEqual(self.notification_messages(self.othello), [])

    def test_replaced_reviewer_can_no_longer_decide(self) -> None:
        card = self.create_reviewed_card(column=self.review)
        stale_card = Task.objects.get(id=card.id)

        do_update_task(user_profile=self.hamlet, task=card, changes={"reviewer": self.iago})
        with self.assertRaisesRegex(JsonableError, "Only the reviewer or an administrator"):
            do_review_task(user_profile=self.cordelia, task=stale_card, approved=True, note=None)

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.review.id)

    def test_second_decision_on_the_same_card_is_refused(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        result = self.decide(self.cordelia, card, "approve")
        self.assert_json_success(result)
        result = self.decide(self.iago, card, "request_changes", "too late")
        self.assert_json_error(result, "This card is not awaiting review.")

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.done.id)
        self.assertFalse(TaskNote.objects.filter(task=card).exists())
        self.assert_length(self.notification_messages(self.othello), 1)

    def test_setting_the_same_reviewer_again_asks_nobody_twice(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        self.login_user(self.hamlet)
        result = self.client_patch(f"/json/tasks/{card.id}", {"reviewer_id": self.cordelia.id})
        self.assert_json_success(result)

        self.assert_length(self.open_review_requests(), 1)
        self.assert_length(self.notification_messages(self.cordelia), 1)

    def test_reviewer_change_together_with_a_move_out_of_review_asks_nobody(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        self.login_user(self.hamlet)
        result = self.client_patch(
            f"/json/tasks/{card.id}",
            {"reviewer_id": self.iago.id, "column_id": self.in_progress.id},
        )
        self.assert_json_success(result)

        self.assertEqual(self.open_review_requests(), [])
        self.assertEqual(self.notification_messages(self.iago), [])

    def test_reviewer_change_together_with_a_move_into_review_asks_the_new_reviewer_once(
        self,
    ) -> None:
        card = self.create_reviewed_card()

        self.login_user(self.hamlet)
        result = self.client_patch(
            f"/json/tasks/{card.id}",
            {"reviewer_id": self.iago.id, "column_id": self.review.id},
        )
        self.assert_json_success(result)

        [notification] = self.open_review_requests()
        self.assertEqual(notification.user_id, self.iago.id)
        self.assert_length(self.notification_messages(self.iago), 1)
        self.assertEqual(self.notification_messages(self.cordelia), [])

    def test_deactivated_reviewer_is_not_asked(self) -> None:
        do_deactivate_user(self.cordelia, acting_user=None)

        self.create_reviewed_card(column=self.review)

        self.assertFalse(TaskNotification.objects.filter(kind=TaskNotification.REVIEW).exists())

    def test_asking_for_changes_without_a_note_adds_no_note(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        result = self.decide(self.cordelia, card, "request_changes")
        self.assert_json_success(result)

        self.assertFalse(TaskNote.objects.filter(task=card).exists())
        card.refresh_from_db()
        self.assertEqual(card.column_id, self.in_progress.id)
        [message] = self.notification_messages(self.othello)
        self.assertNotIn("```", message.content)

    def test_note_in_the_message_cannot_mention_anyone(self) -> None:
        card = self.create_reviewed_card(column=self.review)
        mention = f"@**{self.hamlet.full_name}|{self.hamlet.id}**"

        result = self.decide(self.cordelia, card, "request_changes", f"{mention} `x`")
        self.assert_json_success(result)

        [message] = self.notification_messages(self.othello)
        self.assertIn(f"```text\n{mention} 'x'\n```", message.content)

    def test_administrator_may_decide_for_the_reviewer(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        result = self.decide(self.iago, card, "approve")
        self.assert_json_success(result)

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.done.id)

    def test_nobody_else_may_decide(self) -> None:
        card = self.create_reviewed_card(column=self.review)

        # The creator and the assignee can move the card, but a review is
        # not theirs to decide.
        for user in (self.hamlet, self.othello, self.example_user("prospero")):
            result = self.decide(user, card, "approve")
            self.assert_json_error(
                result, "Only the reviewer or an administrator can review this card."
            )
            result = self.decide(user, card, "request_changes", "no")
            self.assert_json_error(
                result, "Only the reviewer or an administrator can review this card."
            )

        card.refresh_from_db()
        self.assertEqual(card.column_id, self.review.id)
        self.assert_length(self.open_review_requests(), 1)
        self.assertFalse(TaskNote.objects.exists())
        self.assertEqual(self.notification_messages(self.othello), [])

    def test_card_without_a_reviewer_or_outside_review_cannot_be_decided(self) -> None:
        no_reviewer = do_create_task(
            user_profile=self.hamlet, board=self.board, column=self.review, title="Unreviewed"
        )
        result = self.decide(self.iago, no_reviewer, "approve")
        self.assert_json_error(result, "This card has no reviewer.")

        in_progress = self.create_reviewed_card()
        result = self.decide(self.cordelia, in_progress, "approve")
        self.assert_json_error(result, "This card is not awaiting review.")
        in_progress.refresh_from_db()
        self.assertEqual(in_progress.column_id, self.in_progress.id)

    def test_unknown_decision_or_card_is_rejected(self) -> None:
        card = self.create_reviewed_card(column=self.review)
        self.login_user(self.cordelia)

        result = self.client_post(f"/json/tasks/{card.id}/review", {"decision": "maybe"})
        self.assert_json_error_contains(result, "Invalid")
        result = self.client_post("/json/tasks/99999/review", {"decision": "approve"})
        self.assert_json_error(result, "Task does not exist.")

    def test_nobody_is_told_when_the_assignee_is_the_reviewer_or_a_bot(self) -> None:
        bot = self.example_user("default_bot")
        own_card = do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.in_progress,
            title="Own card",
            assignee=self.iago,
            reviewer=self.iago,
        )
        self.move(self.iago, own_card, self.review)
        result = self.decide(self.iago, own_card, "approve")
        self.assert_json_success(result)
        self.assertEqual(self.notification_messages(self.iago), [])

        bot_card = do_create_task(
            user_profile=self.hamlet,
            board=self.board,
            column=self.review,
            title="Bot card",
            assignee=bot,
            reviewer=self.cordelia,
        )
        result = self.decide(self.cordelia, bot_card, "approve")
        self.assert_json_success(result)
        self.assertEqual(self.notification_messages(bot), [])
