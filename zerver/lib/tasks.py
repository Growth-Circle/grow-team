"""Read-side helpers for the task board.

A card inherits the access of the conversation it came from. A card whose
origin channel the user cannot read never reaches that user, neither in a
fetch nor in an event.
"""

from datetime import timedelta
from typing import Any

from django.db.models import Count, Q, QuerySet
from django.utils.timezone import now as timezone_now
from django.utils.translation import gettext as _

from zerver.lib.agent_context import require_job_access
from zerver.lib.exceptions import JsonableError
from zerver.lib.stream_subscription import get_active_subscriptions_for_stream_id
from zerver.lib.streams import get_content_access_streams, is_user_in_can_administer_channel_group
from zerver.lib.user_groups import UserGroupMembershipDetails, get_recursive_membership_groups
from zerver.models import Realm, Stream, Task, TaskBoard, TaskBoardColumn, TaskNote, UserProfile
from zerver.models.agents import AgentJob, AgentRealmSettings
from zerver.models.tasks import TASK_ID_PREFIX
from zerver.models.users import active_non_guest_user_ids, active_user_ids

# The default board every realm starts with. The guide leaves the final
# column names to each team, so these are only the starting point.
DEFAULT_BOARD_NAME = "Task board"
# T-27: the column shapes, in order, and their names for an English and
# an Indonesian workspace. The language names the columns of a new board
# only; a board that exists keeps its names.
_DEFAULT_COLUMN_SHAPE: list[dict[str, Any]] = [
    {"work_limit": None, "done_window_days": None, "is_review": False},
    {"work_limit": 3, "done_window_days": None, "is_review": False},
    {"work_limit": None, "done_window_days": None, "is_review": True},
    {"work_limit": None, "done_window_days": 7, "is_review": False},
]
_DEFAULT_COLUMN_NAMES_EN = ["Inbox", "In progress", "Awaiting review", "Done"]
_DEFAULT_COLUMN_NAMES_ID = ["Belum", "Dikerjakan", "Review", "Selesai"]


def _default_columns(realm: Realm) -> list[dict[str, Any]]:
    settings = (
        AgentRealmSettings.objects.filter(realm=realm)
        .values_list("agent_language", flat=True)
        .first()
    )
    names = _DEFAULT_COLUMN_NAMES_ID if settings == "id" else _DEFAULT_COLUMN_NAMES_EN
    return [
        {"name": name, **shape} for name, shape in zip(names, _DEFAULT_COLUMN_SHAPE, strict=True)
    ]


def get_or_create_default_board(realm: Realm) -> TaskBoard:
    board = TaskBoard.objects.filter(realm=realm).order_by("id").first()
    if board is not None:
        return board

    board = TaskBoard.objects.create(realm=realm, name=DEFAULT_BOARD_NAME)
    TaskBoardColumn.objects.bulk_create(
        TaskBoardColumn(
            board=board,
            name=column["name"],
            order=order,
            work_limit=column["work_limit"],
            done_window_days=column["done_window_days"],
            is_review=column["is_review"],
        )
        for order, column in enumerate(_default_columns(realm))
    )
    return board


def realm_task_id_prefix(realm: Realm) -> str:
    """T-26: the organization's task ID prefix, or "GT" when it has none."""
    prefix = (
        AgentRealmSettings.objects.filter(realm=realm)
        .values_list("task_id_prefix", flat=True)
        .first()
    )
    return prefix or TASK_ID_PREFIX


def task_note_counts(task_ids: list[int]) -> dict[int, int]:
    """Notes per card, for a caller that sends many cards in one response."""
    return dict(
        TaskNote.objects.filter(task_id__in=task_ids)
        .values_list("task_id")
        .annotate(count=Count("id"))
    )


def task_api_dict(task: Task, *, task_id_prefix: str, note_count: int) -> dict[str, Any]:
    """`Task.to_api_dict()`, with the organization's task ID prefix in
    `display_id` (T-26). A caller that sends many cards reads the prefix
    and the note counts once and passes them in."""
    data = task.to_api_dict()
    data["display_id"] = f"{task_id_prefix}-{task.counter}"
    # 05-D6: Task.to_api_dict() does not send the card's source.
    data["source"] = task.source
    data["note_count"] = note_count
    return data


def user_can_modify_task(user_profile: UserProfile, task: Task) -> bool:
    """spec 05-R3: only the card's PIC, its creator, its reviewer, the
    room's owner, or an Admin may change or delete a card. The reviewer
    moves a card from review to done."""
    if user_profile.is_realm_admin:
        return True
    if user_profile.id in (task.creator_id, task.assignee_id, task.reviewer_id):
        return True
    if task.stream_id is None or user_profile.is_guest:
        return False
    stream = Stream.objects.filter(id=task.stream_id, realm=user_profile.realm).first()
    if stream is None:
        return False
    group_ids = set(get_recursive_membership_groups(user_profile).values_list("id", flat=True))
    return is_user_in_can_administer_channel_group(stream, group_ids)


def user_can_move_task(user_profile: UserProfile, task: Task) -> bool:
    """Any member who can see a card may change its column and position;
    a guest only can when a card role already lets them modify it. Callers
    reach this after access_task_by_id has proven the card is visible."""
    return not user_profile.is_guest or user_can_modify_task(user_profile, task)


def check_can_modify_task(user_profile: UserProfile, task: Task) -> None:
    if not user_can_modify_task(user_profile, task):
        raise JsonableError(_("You do not have permission to change this task."))


def check_can_move_task(user_profile: UserProfile, task: Task) -> None:
    if not user_can_move_task(user_profile, task):
        raise JsonableError(_("You do not have permission to change this task."))


def check_can_review_task(user_profile: UserProfile, task: Task) -> None:
    """Only the card's reviewer or an organization administrator decides
    a review, and only while the card is in a review column. Callers reach
    this after access_task_by_id has proven the card is visible."""
    if task.reviewer_id is None:
        raise JsonableError(_("This card has no reviewer."))
    if user_profile.id != task.reviewer_id and not user_profile.is_realm_admin:
        raise JsonableError(_("Only the reviewer or an administrator can review this card."))
    if not task.column.is_review:
        raise JsonableError(_("This card is not awaiting review."))


def access_task_note(task: Task, note_id: int) -> TaskNote:
    try:
        return TaskNote.objects.get(id=note_id, task=task)
    except TaskNote.DoesNotExist:
        raise JsonableError(_("Note does not exist."))


def check_can_delete_task_note(user_profile: UserProfile, note: TaskNote) -> None:
    if not user_profile.is_realm_admin and user_profile.id != note.author_id:
        raise JsonableError(_("Only the author or an administrator can delete a note."))


def access_board_by_id(realm: Realm, board_id: int) -> TaskBoard:
    try:
        return TaskBoard.objects.get(id=board_id, realm=realm)
    except TaskBoard.DoesNotExist:
        raise JsonableError(_("Task board does not exist."))


def readable_stream_ids(user_profile: UserProfile, stream_ids: set[int]) -> set[int]:
    """Return the subset of stream_ids whose content this user may read."""
    if not stream_ids:
        return set()

    streams = list(Stream.objects.filter(id__in=stream_ids, realm=user_profile.realm))
    readable = get_content_access_streams(
        user_profile, streams, UserGroupMembershipDetails(user_recursive_group_ids=None)
    )
    return {stream.id for stream in readable}


def visible_tasks(user_profile: UserProfile, board: TaskBoard) -> list[Task]:
    """Cards on this board that the user may read, newest activity first."""
    tasks: QuerySet[Task] = Task.objects.filter(board=board, realm=user_profile.realm)
    candidates = list(tasks.order_by("column__order", "position", "id"))

    origin_stream_ids = {task.stream_id for task in candidates if task.stream_id is not None}
    allowed = readable_stream_ids(user_profile, origin_stream_ids)
    return [task for task in candidates if task.stream_id is None or task.stream_id in allowed]


def hidden_done_task_ids(columns: list[TaskBoardColumn], tasks: list[Task]) -> set[int]:
    """Cards a column's done window folds away behind one row."""
    windows = {
        column.id: column.done_window_days
        for column in columns
        if column.done_window_days is not None
    }
    if not windows:
        return set()

    now = timezone_now()
    hidden = set()
    for task in tasks:
        window_days = windows.get(task.column_id)
        if window_days is None:
            continue
        finished_at = task.completed_at or task.last_updated
        if finished_at < now - timedelta(days=window_days):
            hidden.add(task.id)
    return hidden


def user_can_access_task(user_profile: UserProfile, task: Task) -> bool:
    if task.realm_id != user_profile.realm_id:
        return False
    if task.stream_id is None:
        return True
    return task.stream_id in readable_stream_ids(user_profile, {task.stream_id})


def access_task_by_id(user_profile: UserProfile, task_id: int) -> Task:
    try:
        task = Task.objects.get(id=task_id, realm=user_profile.realm)
    except Task.DoesNotExist:
        raise JsonableError(_("Task does not exist."))

    if not user_can_access_task(user_profile, task):
        raise JsonableError(_("Task does not exist."))
    return task


def task_event_audience(realm: Realm, task: Task) -> list[int]:
    """User ids allowed to see this card's events.

    A manual card reaches the whole realm. A card from a channel reaches
    the people who can read that channel.
    """
    if task.stream_id is None:
        return active_user_ids(realm.id)

    stream = Stream.objects.filter(id=task.stream_id).first()
    if stream is None:
        return active_user_ids(realm.id)
    return channel_reader_user_ids(realm, stream)


def channel_reader_user_ids(realm: Realm, stream: Stream) -> list[int]:
    """User ids who can read this channel's content, for sending events."""
    subscriber_ids = set(
        get_active_subscriptions_for_stream_id(
            stream.id, include_deactivated_users=False
        ).values_list("user_profile_id", flat=True)
    )
    if stream.invite_only:
        return sorted(subscriber_ids)

    # A public channel is readable by every non-guest member, plus any
    # guest who is actually subscribed to it.
    return sorted(set(active_non_guest_user_ids(realm.id)) | subscriber_ids)


# Agent jobs that are executing right now. Queued jobs and jobs waiting
# on a person are not running, so the Work row does not count them.
RUNNING_AGENT_JOB_STATES = ("running", "verifying")


def running_agent_job_count(user_profile: UserProfile) -> int:
    # The agent subsystem decides job access. The sidebar only counts the
    # jobs that check lets this user see. It runs without the agent
    # transaction lock: a count may be a moment stale, and taking that
    # lock on every page load would contend with the runner.
    #
    # select_related loads every relation require_job_access dereferences
    # (profile, its provider, runner, repository, conversation) in one
    # join per page load, instead of a separate query for each relation
    # of each job. require_job_access still runs per candidate below (its
    # own cost is not yet constant; see map-backend R1's grant checks),
    # but the SQL filter here drops every job this user structurally
    # cannot see before that cost is paid, mirroring require_job_access's
    # own final check so it only narrows candidates, never the decision.
    count = 0
    jobs = (
        AgentJob.objects.filter(realm=user_profile.realm, status__in=RUNNING_AGENT_JOB_STATES)
        .filter(
            Q(
                source_message__isnull=False,
                conversation__audience_binding__audience_user_ids__contains=[user_profile.id],
            )
            | Q(source_message__isnull=True, requester=user_profile)
            | Q(source_message__isnull=True, profile__owner=user_profile)
        )
        .select_related("profile", "profile__provider", "runner", "repository", "conversation")
    )
    for job in jobs:
        try:
            require_job_access(user_profile, job)
        except JsonableError:
            continue
        count += 1
    return count


def work_counts(user_profile: UserProfile) -> dict[str, int]:
    """Totals for the Work group in the left sidebar."""
    counts = {
        "task_board": 0,
        "my_tasks": 0,
        "awaiting_my_review": 0,
        "agent_running": running_agent_job_count(user_profile),
    }

    # Reading the counts never creates the board; an organization without
    # one simply has nothing to count yet.
    board = TaskBoard.objects.filter(realm=user_profile.realm).order_by("id").first()
    if board is None:
        return counts

    # Grouping by stream_id in one query, instead of listing origin stream
    # ids and then aggregating the visible rows as two more queries, folds
    # both into this one: readable_stream_ids only screens the handful of
    # distinct stream ids below, not one row per task.
    open_task = Q(completed_at__isnull=True)
    rows = list(
        Task.objects.filter(board=board, realm=user_profile.realm)
        .values("stream_id")
        .annotate(
            task_board=Count("id"),
            my_tasks=Count("id", filter=open_task & Q(assignee_id=user_profile.id)),
            awaiting_my_review=Count(
                "id",
                filter=open_task & Q(reviewer_id=user_profile.id, column__is_review=True),
            ),
        )
    )
    allowed = readable_stream_ids(
        user_profile, {row["stream_id"] for row in rows if row["stream_id"] is not None}
    )
    for row in rows:
        if row["stream_id"] is None or row["stream_id"] in allowed:
            for key in ("task_board", "my_tasks", "awaiting_my_review"):
                counts[key] += row[key]
    return counts
