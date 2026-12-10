"""Rule checks of the lifecycle watchdog (#1473).

Each rule returns the hits for *now*; persistence and comments are the
service's job. At most one hit per ``(item, rule)``. Closed items are never
checked.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List

from django.db.models import Max, OuterRef, Subquery

from core.models import (
    ClaudeQueueJob,
    ClaudeQueueJobKind,
    ClaudeQueueJobStatus,
    ExternalIssueKind,
    ExternalIssueMapping,
    IssueOpenQuestion,
    Item,
    ItemStatus,
    ItemStatusChange,
    OpenQuestionStatus,
)

from . import config

ACTIVE_JOB_STATUSES = [
    ClaudeQueueJobStatus.BLOCKED,
    ClaudeQueueJobStatus.QUEUED,
    ClaudeQueueJobStatus.RUNNING,
    ClaudeQueueJobStatus.ORCHESTRATING,
    ClaudeQueueJobStatus.WAITING_LIMIT,
]


@dataclass
class Hit:
    item: Item
    rule: str
    summary: str
    recommendation: str


def _days(delta) -> int:
    return delta.days


def _in_status(statuses, project_ids=None):
    """Non-closed items in ``statuses``, annotated with ``entered_at``.

    ``entered_at`` is the newest status change into the current status, with
    ``created_at`` as fallback.
    """
    latest = (
        ItemStatusChange.objects.filter(item=OuterRef('pk'), to_status=OuterRef('status'))
        .order_by('-changed_at').values('changed_at')[:1]
    )
    items = (
        Item.objects.filter(status__in=statuses).exclude(status=ItemStatus.CLOSED)
        .annotate(_entered=Subquery(latest))
    )
    if project_ids is not None:
        items = items.filter(project_id__in=project_ids)
    result = list(items)
    for item in result:
        item.entered_at = item._entered or item.created_at
    return result


def inbox_stale(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    for item in _in_status([ItemStatus.INBOX], project_ids):
        age = now - item.entered_at
        if age > config.INBOX_STALE_AFTER:
            hits.append(Hit(
                item, config.RULE_INBOX_STALE,
                f'Das Item liegt seit {_days(age)} Tagen in der Inbox.',
                'Bewerten und ins Backlog übernehmen, klären oder schließen.',
            ))
    return hits


def clarification_stale(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    for item in _in_status([ItemStatus.REVIEW], project_ids):
        age = now - item.entered_at
        if age <= config.CLARIFICATION_STALE_AFTER:
            continue
        open_count = IssueOpenQuestion.objects.filter(
            issue=item, status=OpenQuestionStatus.OPEN,
        ).count()
        if open_count:
            hits.append(Hit(
                item, config.RULE_CLARIFICATION_STALE,
                f'Das Item steht seit {_days(age)} Tagen in Clarification, '
                f'{open_count} Rückfrage(n) sind noch offen.',
                'Die offenen Fragen beantworten oder das Item schließen.',
            ))
    return hits


def pr_open_stale(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    mappings = (
        ExternalIssueMapping.objects.filter(kind=ExternalIssueKind.PR, state='open')
        .exclude(item__status=ItemStatus.CLOSED).select_related('item')
        .order_by('item_id', 'number')
    )
    if project_ids is not None:
        mappings = mappings.filter(item__project_id__in=project_ids)
    seen = set()
    for mapping in mappings:
        item = mapping.item
        if item.id in seen:
            continue
        job = (
            ClaudeQueueJob.objects.filter(
                item=item, pr_number=mapping.number, kind=ClaudeQueueJobKind.ISSUE,
            ).order_by('-created_at', '-id').first()
        )
        if job is not None:
            if job.finished_at is None:
                continue  # still being worked on
            since = job.finished_at
        else:
            entered = ItemStatusChange.objects.filter(
                item=item, to_status=ItemStatus.WORKING,
            ).aggregate(t=Max('changed_at'))['t']
            since = entered or item.created_at
        age = now - since
        if age > config.PR_OPEN_STALE_AFTER:
            seen.add(item.id)
            hits.append(Hit(
                item, config.RULE_PR_OPEN_STALE,
                f'PR #{mapping.number} ist seit {_days(age)} Tagen offen und wartet auf den Merge.',
                'PR reviewen und mergen oder schließen.',
            ))
    return hits


def testing_without_review(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    for item in _in_status([ItemStatus.TESTING], project_ids):
        age = now - item.entered_at
        if age <= config.TESTING_WITHOUT_REVIEW_AFTER:
            continue
        if not item.external_mappings.filter(kind=ExternalIssueKind.PR).exists():
            continue
        if item.claude_queue_jobs.filter(
            kind=ClaudeQueueJobKind.REVIEW, status=ClaudeQueueJobStatus.DONE,
        ).exists():
            continue
        hits.append(Hit(
            item, config.RULE_TESTING_WITHOUT_REVIEW,
            f'Das Item steht seit {_days(age)} Tagen in Implemented, ein Review ist nicht erfolgt.',
            'Review anstoßen oder das Item manuell schließen.',
        ))
    return hits


def _has_active_job(item) -> bool:
    return item.claude_queue_jobs.filter(status__in=ACTIVE_JOB_STATUSES).exists()


def working_orphan(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    for item in _in_status([ItemStatus.WORKING], project_ids):
        age = now - item.entered_at
        if age <= config.WORKING_ORPHAN_AFTER:
            continue
        if _has_active_job(item):
            continue
        if item.external_mappings.filter(kind=ExternalIssueKind.PR, state='open').exists():
            continue
        hits.append(Hit(
            item, config.RULE_WORKING_ORPHAN,
            f'Das Item steht seit {_days(age)} Tagen in Working, hat aber weder einen '
            'aktiven Job noch einen offenen PR.',
            'Erneut einreihen oder den Status korrigieren.',
        ))
    return hits


def job_failed_item_working(now: datetime, project_ids=None) -> List[Hit]:
    hits = []
    for item in _in_status([ItemStatus.WORKING], project_ids):
        job = item.claude_queue_jobs.order_by('-created_at', '-id').first()
        if job and job.status in (ClaudeQueueJobStatus.FAILED, ClaudeQueueJobStatus.CANCELLED):
            hits.append(Hit(
                item, config.RULE_JOB_FAILED_ITEM_WORKING,
                f'Das Item steht in Working, der neueste Job #{job.id} ist '
                f'{job.get_status_display().lower()}.',
                'Fehler prüfen und den Job neu anstoßen.',
            ))
    return hits


def pr_state_mismatch(now: datetime, project_ids=None) -> List[Hit]:
    jobs = (
        ClaudeQueueJob.objects.filter(pr_number__isnull=False)
        .exclude(pr_state='').exclude(item__status=ItemStatus.CLOSED)
        .select_related('item').order_by('item_id', '-created_at', '-id')
    )
    if project_ids is not None:
        jobs = jobs.filter(item__project_id__in=project_ids)
    found: Dict[int, tuple] = {}
    for job in jobs:
        mapping = ExternalIssueMapping.objects.filter(
            item=job.item, kind=ExternalIssueKind.PR, number=job.pr_number,
        ).first()
        if mapping is None or mapping.state == job.pr_state:
            continue
        found.setdefault(job.item_id, (job.item, []))[1].append(
            f'PR #{job.pr_number}: Job #{job.id} „{job.pr_state}“, GitHub-Mapping „{mapping.state}“'
        )
    return [
        Hit(
            item, config.RULE_PR_STATE_MISMATCH,
            'PR-Status weicht ab – ' + '; '.join(details) + '.',
            'Merge am Item hinterlegen bzw. den GitHub-Sync prüfen.',
        )
        for item, details in found.values()
    ]


RULES: Dict[str, Callable[..., List[Hit]]] = {
    config.RULE_INBOX_STALE: inbox_stale,
    config.RULE_CLARIFICATION_STALE: clarification_stale,
    config.RULE_PR_OPEN_STALE: pr_open_stale,
    config.RULE_TESTING_WITHOUT_REVIEW: testing_without_review,
    config.RULE_WORKING_ORPHAN: working_orphan,
    config.RULE_JOB_FAILED_ITEM_WORKING: job_failed_item_working,
    config.RULE_PR_STATE_MISMATCH: pr_state_mismatch,
}


def evaluate_rules(now: datetime, project_ids=None) -> List[Hit]:
    hits: List[Hit] = []
    for check in RULES.values():
        hits.extend(check(now, project_ids))
    return hits
