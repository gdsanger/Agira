"""Lifecycle watchdog service (#1473).

Turns rule hits into :class:`LifecycleFinding` rows. A new hit opens a finding
and writes exactly one internal comment; a repeated hit only touches
``last_seen_at``; a finding without a hit is resolved. A later hit opens a new
finding (and comment).
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from django.db import transaction
from django.utils import timezone

from core.models import (
    CommentKind,
    CommentVisibility,
    FindingSource,
    ItemComment,
    LifecycleFinding,
)

from .config import RULE_LABELS
from .rules import Hit, evaluate_rules

logger = logging.getLogger(__name__)


@dataclass
class WatchdogResult:
    created: int = 0
    refreshed: int = 0
    resolved: int = 0


def comment_body(hit: Hit) -> str:
    return f"Befund: {hit.summary}\n\nEmpfehlung: {hit.recommendation}"


def _open_comment(hit: Hit) -> ItemComment:
    return ItemComment.objects.create(
        item=hit.item,
        author=None,
        visibility=CommentVisibility.INTERNAL,
        kind=CommentKind.NOTE,
        subject=f"Watchdog: {RULE_LABELS.get(hit.rule, hit.rule)}",
        body=comment_body(hit),
    )


def run_watchdog(now: Optional[datetime] = None, dry_run: bool = False, project_ids=None) -> WatchdogResult:
    """Evaluate all rules and sync findings; ``dry_run`` writes nothing."""
    now = now or timezone.now()
    result = WatchdogResult()
    hits = {(h.item.id, h.rule): h for h in evaluate_rules(now, project_ids)}

    open_findings = LifecycleFinding.objects.filter(
        resolved_at__isnull=True, source=FindingSource.RULE,
    )
    if project_ids is not None:
        open_findings = open_findings.filter(item__project_id__in=project_ids)
    open_by_key = {(f.item_id, f.rule): f for f in open_findings}

    for key, hit in hits.items():
        finding = open_by_key.get(key)
        if finding is not None:
            result.refreshed += 1
            if not dry_run:
                finding.last_seen_at = now
                finding.save(update_fields=['last_seen_at'])
            continue
        result.created += 1
        if dry_run:
            continue
        with transaction.atomic():
            comment = _open_comment(hit)
            LifecycleFinding.objects.create(
                item=hit.item, rule=hit.rule, source=FindingSource.RULE,
                summary=hit.summary, recommendation=hit.recommendation,
                first_seen_at=now, last_seen_at=now, comment=comment,
            )

    for key, finding in open_by_key.items():
        if key in hits:
            continue
        result.resolved += 1
        if not dry_run:
            finding.resolved_at = now
            finding.save(update_fields=['resolved_at'])

    logger.info(
        'Watchdog: %d new, %d refreshed, %d resolved%s',
        result.created, result.refreshed, result.resolved, ' (dry run)' if dry_run else '',
    )
    return result
