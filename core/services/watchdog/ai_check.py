"""AI watchdog (#1474): an LLM reads open items for content problems.

Complements the rule based watchdog (``service.py``). No code is read, so one
``AgentService`` call with RAG context per item is enough, no queue job. Findings
are stored as :class:`LifecycleFinding` with ``source='ai'`` and ``rule='ai_<kind>'``.
"""

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from core.models import (
    CommentKind,
    CommentVisibility,
    FindingSource,
    Item,
    ItemComment,
    ItemStatus,
    ItemStatusChange,
    IssueOpenQuestion,
    LifecycleFinding,
    OpenQuestionStatus,
)
from core.services.agents.agent_service import AgentService
from core.services.rag import build_extended_context

from . import config

logger = logging.getLogger(__name__)

AGENT_FILE = 'item-watchdog-agent.yml'
CHECKED_STATUSES = [ItemStatus.INBOX, ItemStatus.BACKLOG, ItemStatus.REVIEW, ItemStatus.WORKING]
COMMENT_LIMIT = 10


@dataclass
class AIWatchdogResult:
    checked: int = 0
    created: int = 0
    refreshed: int = 0
    resolved: int = 0
    unreadable: int = 0


def select_items(now: datetime, limit: int) -> List[Item]:
    """Never checked, or changed since the last check but not within 7 days of it."""
    due = Q(ai_watchdog_checked_at__isnull=True) | (
        Q(updated_at__gt=F('ai_watchdog_checked_at'))
        & Q(ai_watchdog_checked_at__lte=now - config.AI_CHECK_INTERVAL)
    )
    return list(
        Item.objects.filter(status__in=CHECKED_STATUSES, project__ai_watchdog=True)
        .filter(due)
        .select_related('project')
        .order_by(F('ai_watchdog_checked_at').asc(nulls_first=True), 'id')[:limit]
    )


def _status_since(item: Item, now: datetime) -> str:
    change = (
        ItemStatusChange.objects.filter(item=item, to_status=item.status)
        .order_by('-changed_at').values_list('changed_at', flat=True).first()
    )
    days = (now - (change or item.created_at)).days
    return f'{item.get_status_display()} (seit {days} Tagen)'


def build_input(item: Item, now: datetime) -> str:
    questions = IssueOpenQuestion.objects.filter(issue=item).order_by('id')
    open_q = [f'- {q.question}' for q in questions if q.status == OpenQuestionStatus.OPEN]
    answered_q = [
        f'- {q.question}\n  Antwort: {q.answer_text or "(ohne Text)"}'
        for q in questions if q.status == OpenQuestionStatus.ANSWERED
    ]
    comments = list(item.comments.order_by('-created_at', '-id')[:COMMENT_LIMIT])[::-1]
    comment_lines = [
        f'[{c.created_at:%d.%m.%Y}] {c.author.get_username() if c.author else "System"}: {c.body}'
        for c in comments
    ]
    try:
        rag = build_extended_context(
            query=f'{item.title}\n{item.description}',
            project_id=str(item.project_id),
            item_id=str(item.id),
            current_item_id=str(item.id),
            user=None,
            client_ip=None,
        )
        context = rag.to_context_text() if rag.all_items else ''
    except Exception as exc:  # RAG is optional context, never a reason to skip the check
        logger.warning('AI watchdog: no RAG context for item #%s: %s', item.id, exc)
        context = ''
    return '\n\n'.join([
        f'Item #{item.id}: {item.title}',
        f'Status: {_status_since(item, now)}',
        f'Beschreibung:\n{item.description or "(leer)"}',
        'Offene Fragen:\n' + ('\n'.join(open_q) or '(keine)'),
        'Beantwortete Fragen:\n' + ('\n'.join(answered_q) or '(keine)'),
        f'Letzte Kommentare:\n' + ('\n'.join(comment_lines) or '(keine)'),
        'Kontext ähnlicher Items:\n' + (context or '(kein Kontext gefunden)'),
    ])


def parse_findings(raw: str) -> Optional[List[dict]]:
    """Findings of the agent answer, or ``None`` if it is not readable."""
    if not isinstance(raw, str):
        return None
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip())
    start = text.find('{')
    if start < 0:
        return None
    try:
        data, _end = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('findings'), list):
        return None
    findings = {}
    for entry in data['findings']:
        if not isinstance(entry, dict) or entry.get('kind') not in config.AI_KINDS:
            continue
        summary = str(entry.get('summary') or '').strip()
        recommendation = str(entry.get('recommendation') or '').strip()
        if not summary:
            continue
        related = [
            r for r in (entry.get('related_items') or [])
            if isinstance(r, int) and not isinstance(r, bool)
        ] if isinstance(entry.get('related_items'), list) else []
        findings.setdefault(entry['kind'], {
            'kind': entry['kind'], 'summary': summary,
            'recommendation': recommendation, 'related_items': related,
        })
    return list(findings.values())


def _comment_body(finding: dict, item: Item) -> str:
    body = f"Befund: {finding['summary']}\n\nEmpfehlung: {finding['recommendation']}"
    related = Item.objects.filter(
        id__in=finding['related_items'], project=item.project,
    ).exclude(id=item.id).order_by('id')
    if related:
        links = ', '.join(f"[#{r.id}]({reverse('item-detail', args=[r.id])})" for r in related)
        body += f'\n\nVerwandte Items: {links}'
    return body


def _open_comment(item: Item, finding: dict) -> ItemComment:
    return ItemComment.objects.create(
        item=item,
        author=None,
        visibility=CommentVisibility.INTERNAL,
        kind=CommentKind.AI_GENERATED,
        subject=f"Watchdog (KI): {config.AI_KINDS[finding['kind']]}",
        body=_comment_body(finding, item),
    )


def _apply(item: Item, findings: List[dict], now: datetime, result: AIWatchdogResult) -> None:
    open_by_rule = {
        f.rule: f for f in LifecycleFinding.objects.filter(
            item=item, source=FindingSource.AI, resolved_at__isnull=True,
        )
    }
    seen = set()
    for finding in findings:
        rule = f"ai_{finding['kind']}"
        seen.add(rule)
        existing = open_by_rule.get(rule)
        if existing is not None:
            existing.summary = finding['summary']
            existing.recommendation = finding['recommendation']
            existing.last_seen_at = now
            existing.save(update_fields=['summary', 'recommendation', 'last_seen_at'])
            result.refreshed += 1
            continue
        with transaction.atomic():
            comment = _open_comment(item, finding)
            LifecycleFinding.objects.create(
                item=item, rule=rule, source=FindingSource.AI,
                summary=finding['summary'], recommendation=finding['recommendation'],
                first_seen_at=now, last_seen_at=now, comment=comment,
            )
        result.created += 1
    for rule, existing in open_by_rule.items():
        if rule not in seen:
            existing.resolved_at = now
            existing.save(update_fields=['resolved_at'])
            result.resolved += 1


def run_ai_watchdog(limit: int = 20, now: Optional[datetime] = None) -> AIWatchdogResult:
    """Check up to ``limit`` due items with the watchdog agent and sync the findings."""
    now = now or timezone.now()
    result = AIWatchdogResult()
    agent = AgentService()
    for item in select_items(now, limit):
        try:
            raw = agent.execute_agent(filename=AGENT_FILE, input_text=build_input(item, now))
        except Exception:
            # Not marked as checked, so the next run retries the item.
            logger.exception('AI watchdog: agent call failed for item #%s', item.id)
            continue
        result.checked += 1
        findings = parse_findings(raw)
        if findings is None:
            result.unreadable += 1
            logger.warning('AI watchdog: unreadable answer for item #%s', item.id)
        else:
            _apply(item, findings, now, result)
        # ``update`` instead of ``save``: ``updated_at`` must stay untouched, otherwise
        # every checked item would count as changed at the next run.
        Item.objects.filter(pk=item.pk).update(ai_watchdog_checked_at=now)
    logger.info(
        'AI watchdog: %d checked, %d new, %d refreshed, %d resolved, %d unreadable',
        result.checked, result.created, result.refreshed, result.resolved, result.unreadable,
    )
    return result
