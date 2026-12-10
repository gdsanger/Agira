"""Agent state of an item, derived from its newest queue job.

Lists, Kanban and the item header show one small badge so it is visible at a
glance whether an item waits in the queue, is running, has an open PR or a
review finding. Like ``derive_board_state`` this is never stored: it is
recomputed from the newest job on every access and cannot go stale.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, Optional, Set

from django.db.models import OuterRef, Prefetch, Subquery

from core.models import ClaudeQueueJob, ClaudeQueueJobStatus
from core.services.claude_queue import board

# Agent state keys.
IN_QUEUE = 'in_queue'
RUNNING = 'running'
WAITING_LIMIT = 'waiting_limit'
REVIEW_RUNNING = 'review_running'
FAILED = 'failed'
UNCERTAIN = 'uncertain'
PR_OPEN = 'pr_open'
REVIEW_FINDING = 'review_finding'
REVIEW_HINTS = 'review_hints'
REVIEW_PASS = 'review_pass'
PR_MERGED = 'pr_merged'

# Name of the attribute the newest job is prefetched into.
PREFETCH_ATTR = 'agent_state_jobs'

# Filter groups ("Agent-Status" in the item list).
FILTER_ACTIVE = 'active'
FILTER_PR_OPEN = 'pr_open'
FILTER_REVIEW_FINDING = 'review_finding'
FILTER_CHOICES = [
    (FILTER_ACTIVE, 'hat aktiven Agent-Job'),
    (FILTER_PR_OPEN, 'PR offen'),
    (FILTER_REVIEW_FINDING, 'Review-Befund'),
]
_FILTER_KEYS: Dict[str, Set[str]] = {
    FILTER_ACTIVE: {IN_QUEUE, RUNNING, WAITING_LIMIT, REVIEW_RUNNING},
    FILTER_PR_OPEN: {PR_OPEN},
    FILTER_REVIEW_FINDING: {REVIEW_FINDING},
}


@dataclass(frozen=True)
class ItemAgentState:
    key: str
    label: str
    css: str  # bootstrap badge classes
    icon: str
    job_id: int


# key -> (label, badge css, icon)
_PRESENTATION = {
    IN_QUEUE: ('In Queue', 'bg-secondary', 'bi-hourglass-split'),
    RUNNING: ('Läuft', 'bg-primary', 'bi-play-circle'),
    WAITING_LIMIT: ('Wartet auf Kontingent', 'bg-info text-dark', 'bi-hourglass-split'),
    REVIEW_RUNNING: ('Review läuft', 'bg-primary', 'bi-search'),
    FAILED: ('Fehlgeschlagen', 'bg-danger', 'bi-exclamation-triangle'),
    UNCERTAIN: ('Ggf. unvollständig', 'bg-warning text-dark', 'bi-question-circle'),
    PR_OPEN: ('PR offen', 'bg-info text-dark', 'bi-git'),
    REVIEW_FINDING: ('Review-Befund', 'bg-danger', 'bi-exclamation-diamond'),
    REVIEW_HINTS: ('Review: Hinweise', 'bg-success', 'bi-lightbulb'),
    REVIEW_PASS: ('Review bestanden', 'bg-success', 'bi-patch-check'),
    PR_MERGED: ('PR gemergt', 'bg-success', 'bi-check-lg'),
}


def _key_for_job(job: ClaudeQueueJob) -> Optional[str]:
    state = board.derive_board_state(job)
    if state == board.QUEUED:
        return REVIEW_RUNNING if job.is_review else IN_QUEUE
    if state == board.RUNNING:
        if job.is_review:
            return REVIEW_RUNNING
        return WAITING_LIMIT if job.status == ClaudeQueueJobStatus.WAITING_LIMIT else RUNNING
    if state == board.FAILED:
        return FAILED
    if state == board.UNCERTAIN:
        return UNCERTAIN
    if state == board.MERGE_MISSING:
        return PR_OPEN
    if state in (board.REVIEW_DEVIATION, board.REVIEW_DEVIATION_FOLLOWUP):
        return REVIEW_FINDING
    if state == board.REVIEW_PASS_HINTS:
        return REVIEW_HINTS
    if state == board.REVIEW_PASS:
        return REVIEW_PASS
    # DONE: only an implementation with a merged PR earns a badge.
    if not job.is_review and job.pr_number and job.pr_state == 'merged':
        return PR_MERGED
    return None


def _newest_job(item) -> Optional[ClaudeQueueJob]:
    prefetched = getattr(item, PREFETCH_ATTR, None)
    if prefetched is not None:
        return prefetched[0] if prefetched else None
    return (
        item.claude_queue_jobs.select_related('review_followup_item')
        .order_by('-created_at', '-id')
        .first()
    )


def derive_item_agent_state(item) -> Optional[ItemAgentState]:
    """Return the agent state badge of ``item``, or ``None`` for no badge."""
    job = _newest_job(item)
    if job is None:
        return None
    job.item = item  # derive_board_state reads job.item.status
    key = _key_for_job(job)
    if key is None:
        return None
    label, css, icon = _PRESENTATION[key]
    return ItemAgentState(key=key, label=label, css=css, icon=icon, job_id=job.pk)


def prefetch_agent_state() -> Prefetch:
    """``Prefetch`` loading only the newest job per item (no N+1 in lists)."""
    newest = ClaudeQueueJob.objects.filter(
        pk=Subquery(
            ClaudeQueueJob.objects.filter(item=OuterRef('item'))
            .order_by('-created_at', '-id')
            .values('pk')[:1]
        )
    ).select_related('review_followup_item')
    return Prefetch('claude_queue_jobs', queryset=newest, to_attr=PREFETCH_ATTR)


def item_ids_for_filter(group: str) -> Iterable[int]:
    """IDs of items whose newest job falls into the filter ``group``.

    The state is derived in Python (not SQL) so the filter can never disagree
    with the badge; the SQL only narrows the candidates.
    """
    keys = _FILTER_KEYS.get(group)
    if not keys:
        return []
    newest = ClaudeQueueJob.objects.filter(
        pk=Subquery(
            ClaudeQueueJob.objects.filter(item=OuterRef('item'))
            .order_by('-created_at', '-id')
            .values('pk')[:1]
        )
    )
    if group == FILTER_ACTIVE:
        newest = newest.exclude(status__in=board._FAILED_STATUSES + (ClaudeQueueJobStatus.DONE,))
    else:
        newest = newest.filter(status=ClaudeQueueJobStatus.DONE)
    newest = newest.select_related('item', 'review_followup_item')
    return [job.item_id for job in newest if _key_for_job(job) in keys]
