"""Compact read-only lists of what is going on in Agira, for outside watchers (Jeeves).

Three lists, each small enough to poll every few minutes:

* ``open_items`` – items whose status is not Closed, newest change first.
* ``recently_closed_items`` – items closed within the last N days, taken from
  ``ItemStatusChange`` (the item must still be Closed today).
* ``active_queue_jobs`` – Agent Queue jobs in the board columns "Queued" and
  "Running"; the column comes from ``board.derive_board_state``, this module
  adds no second state logic.

Entries carry no descriptions or reports: only what a dashboard row needs
(id, title, status, project, type, links, times). Nothing here writes.
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone

from core.models import (
    ClaudeQueueJob,
    ClaudeQueueJobStatus,
    Item,
    ItemStatus,
    ItemStatusChange,
)
from core.services.claude_queue import board

DEFAULT_LIMIT = 200
MAX_LIMIT = 500
DEFAULT_CLOSED_DAYS = 7
MAX_CLOSED_DAYS = 90

ACTIVE_JOB_STATUSES = (
    ClaudeQueueJobStatus.BLOCKED,
    ClaudeQueueJobStatus.QUEUED,
    ClaudeQueueJobStatus.RUNNING,
    ClaudeQueueJobStatus.ORCHESTRATING,
    ClaudeQueueJobStatus.WAITING_LIMIT,
)
ACTIVE_COLUMNS = (board.QUEUED, board.RUNNING)

# Plain English status names (the choice labels carry an emoji).
STATUS_NAMES = {
    ItemStatus.INBOX: 'Inbox',
    ItemStatus.BACKLOG: 'Backlog',
    ItemStatus.WORKING: 'Working',
    ItemStatus.INTEGRATED: 'Integrated',
    ItemStatus.TESTING: 'Implemented',
    ItemStatus.REVIEW: 'Clarification',
    ItemStatus.READY_FOR_RELEASE: 'Ready for Release',
    ItemStatus.CLOSED: 'Closed',
}


def clamp(value, default, maximum):
    """A positive int from a query parameter, else ``default``; never above ``maximum``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return default if number < 1 else min(number, maximum)


def _absolute(path):
    return settings.APP_BASE_URL.rstrip('/') + path


def _iso(value):
    return value.isoformat() if value else None


def serialize_item(item, closed_at=None):
    return {
        'id': item.pk,
        'title': item.title,
        'status': item.status,
        'status_name': STATUS_NAMES.get(item.status, item.status),
        'project': {'id': item.project_id, 'name': item.project.name},
        'type': {'key': item.type.key, 'name': item.type.name},
        'parent_id': item.parent_id,
        'updated_at': _iso(item.updated_at),
        'closed_at': _iso(closed_at),
        'url': _absolute(reverse('item-detail', args=[item.pk])),
    }


def _page(rows, total, limit):
    return {'items': rows, 'total': total, 'truncated': total > limit}


def open_items(limit=DEFAULT_LIMIT):
    """Items not Closed, most recently changed first."""
    qs = (
        Item.objects.exclude(status=ItemStatus.CLOSED)
        .select_related('project', 'type')
        .order_by('-updated_at', '-id')
    )
    total = qs.count()
    return _page([serialize_item(i) for i in qs[:limit]], total, limit)


def recently_closed_items(days=DEFAULT_CLOSED_DAYS, limit=DEFAULT_LIMIT, now=None):
    """Items closed within the last ``days`` days and still Closed, newest first."""
    since = (now or timezone.now()) - timedelta(days=days)
    closed = (
        ItemStatusChange.objects.filter(to_status=ItemStatus.CLOSED, changed_at__gte=since)
        .values('item_id')
        .annotate(closed_at=Max('changed_at'))
    )
    closed_at = {row['item_id']: row['closed_at'] for row in closed}
    items = list(
        Item.objects.filter(pk__in=closed_at, status=ItemStatus.CLOSED).select_related(
            'project', 'type'
        )
    )
    items.sort(key=lambda i: (closed_at[i.pk], i.pk), reverse=True)
    return _page(
        [serialize_item(i, closed_at[i.pk]) for i in items[:limit]], len(items), limit
    )


def serialize_job(job, state):
    return {
        'job_id': job.pk,
        'kind': job.kind,
        'status': job.status,
        'state': state,
        'column': board.column_for_state(state),
        'provider': job.provider,
        'model': job.model,
        'long_running': job.is_long_running,
        'item': {
            'id': job.item_id,
            'title': job.item.title,
            'status': job.item.status,
            'url': _absolute(reverse('item-detail', args=[job.item_id])),
        },
        'project': {'id': job.project_id, 'name': job.project.name},
        'parent_job_id': job.parent_job_id,
        'pr_number': job.pr_number,
        'pr_url': job.pr_url or None,
        'job_url': _absolute(reverse('claude-queue-job-detail', args=[job.pk])),
        'created_at': _iso(job.created_at),
        'started_at': _iso(job.started_at),
        'limit_reset_at': _iso(job.limit_reset_at),
    }


def active_queue_jobs():
    """Jobs in "Queued" or "Running" on the Agent Queue board, running ones first."""
    jobs = (
        ClaudeQueueJob.objects.filter(status__in=ACTIVE_JOB_STATUSES)
        .select_related('item', 'project')
        .order_by('created_at', 'id')
    )
    rows = []
    for job in jobs:
        state = board.derive_board_state(job)
        if board.column_for_state(state) in ACTIVE_COLUMNS:
            rows.append(serialize_job(job, state))
    rows.sort(key=lambda r: r['column'] != board.RUNNING)
    return rows
