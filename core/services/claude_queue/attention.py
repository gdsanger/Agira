"""Agent Queue cases that wait for a human, for outside watchers (Jeeves).

Read-only view of the two attention columns of the Agent Queue board:
"Überprüfen" (unclear run, review deviation, review passed with hints) and
"Merge fehlt" (finished run whose PR is not merged yet). The state comes from
``board.derive_board_state`` – this module adds no second state logic, it only
selects the candidate jobs and serialises the result.

Nothing here writes: confirming a review or merging a PR stays a human action
in Agira or on GitHub.
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.models import ClaudeQueueJob, ClaudeQueueJobStatus, ClaudeQueueReviewVerdict
from core.services.claude_queue import board

# "Passed mit Hinweisen" piles up over time; like the board, only recent ones count.
PASS_HINTS_WINDOW_DAYS = 14

ATTENTION_COLUMNS = (board.TO_CHECK, board.MERGE_MISSING)


def _candidates(now=None):
    """Jobs that may sit in an attention column (the board state decides)."""
    since = (now or timezone.now()) - timedelta(days=PASS_HINTS_WINDOW_DAYS)
    done = Q(status=ClaudeQueueJobStatus.DONE)
    uncertain = Q(completion_uncertain=True, completion_confirmed_at__isnull=True)
    open_pr = Q(pr_number__isnull=False) & ~Q(pr_state__in=['merged', 'closed'])
    finding = Q(
        kind='review',
        review_verdict__in=[
            ClaudeQueueReviewVerdict.DEVIATIONS,
            ClaudeQueueReviewVerdict.UNCLEAR,
        ],
        review_overridden_at__isnull=True,
    )
    review_without_verdict = Q(kind='review', review_verdict='')
    pass_hints = Q(
        kind='review',
        review_verdict=ClaudeQueueReviewVerdict.PASS,
        review_hints_acknowledged_at__isnull=True,
    ) & (Q(created_at__gte=since) | Q(finished_at__gte=since))
    return (
        ClaudeQueueJob.objects.filter(
            done & (uncertain | open_pr | finding | review_without_verdict | pass_hints)
        )
        .select_related('item', 'project', 'review_followup_item')
        .order_by('-finished_at', '-created_at', '-id')
    )


def _absolute(path):
    return settings.APP_BASE_URL.rstrip('/') + path


def serialize(job, state):
    reason = board.REVIEW_REASONS.get(state)
    column = board.column_for_state(state)
    return {
        'job_id': job.pk,
        'kind': job.kind,
        'state': state,
        'column': column,
        'column_label': board.COLUMNS[column].label,
        'reason': reason.label if reason else board.COLUMNS[column].label,
        'item': {
            'id': job.item_id,
            'title': job.item.title,
            'url': _absolute(reverse('item-detail', args=[job.item_id])),
        },
        'project': {'id': job.project_id, 'name': job.project.name},
        'pr_number': job.pr_number,
        'pr_url': job.pr_url or None,
        'job_url': _absolute(reverse('claude-queue-job-detail', args=[job.pk])),
        'hint_count': job.review_hint_count,
        'followup_item_id': job.review_followup_item_id,
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
    }


def attention_cases(now=None):
    """All jobs in "Überprüfen" or "Merge fehlt", newest first, serialised."""
    cases = []
    for job in _candidates(now):
        state = board.derive_board_state(job)
        if board.column_for_state(state) in ATTENTION_COLUMNS:
            cases.append(serialize(job, state))
    return cases
