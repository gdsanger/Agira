"""Read-only readiness check of Backlog items (``readiness`` queue jobs).

A readiness agent (Claude, read-only checkout of the project's trunk) checks a
Backlog item against the code: is the task implementable without questions? It
answers with one JSON object::

    {
      "result": "ready" | "questions",
      "summary": "short reasoning",
      "questions": ["..."],
      "affected_files": ["core/models.py"]
    }

``unclear`` is never produced by the agent: it is the parser's own result for
anything it cannot trust. The parser never raises. The agent only produces the
answer; :func:`apply_readiness_result` — run by the worker — writes the item
marker and comment and, depending on the result, the open questions and the
status change or the implementation job.

Applying is idempotent per job: a marker in the report comment guards against
duplicates on retry / re-claim.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

from django.db import transaction
from django.utils import timezone

from core.models import (
    CommentKind,
    CommentVisibility,
    ExternalIssueKind,
    IssueOpenQuestion,
    ItemComment,
    ItemReadinessResult,
    ItemStatus,
    OpenQuestionSource,
    OpenQuestionStatus,
)
from core.services.activity import ActivityService
from core.services.claude_queue.review import (
    _FENCE_RE,
    _iter_json_objects,
    strip_git_workflow_hint,
)
from core.services.claude_queue.triage import _string_list

logger = logging.getLogger(__name__)

RESULT_READY = 'ready'
RESULT_QUESTIONS = 'questions'
RESULT_UNCLEAR = 'unclear'

AGENT_RESULTS = (RESULT_READY, RESULT_QUESTIONS)

MARKER_TEMPLATE = '<!-- claude-queue:readiness-report job={job_id} -->'

_RESULT_LABELS = {
    RESULT_READY: 'Bereit für die Umsetzung',
    RESULT_QUESTIONS: 'Fragen offen',
    RESULT_UNCLEAR: 'Prüfung unklar',
}

# Shown to the agent in the readiness prompt.
READINESS_SCHEMA_EXAMPLE = """{
  "result": "ready | questions",
  "summary": "short reasoning",
  "questions": ["only for result=questions: one open question per entry"],
  "affected_files": ["core/models.py"]
}"""

# JSON Schema of the answer (strict structured-output mode demands every
# property in ``required`` and ``additionalProperties: false``).
READINESS_JSON_SCHEMA = {
    'type': 'object',
    'properties': {
        'result': {'type': 'string', 'enum': list(AGENT_RESULTS)},
        'summary': {'type': 'string'},
        'questions': {'type': 'array', 'items': {'type': 'string'}},
        'affected_files': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['result', 'summary', 'questions', 'affected_files'],
    'additionalProperties': False,
}


@dataclass
class ReadinessVerdict:
    result: str
    summary: str = ''
    questions: List[str] = field(default_factory=list)
    affected_files: List[str] = field(default_factory=list)
    # Why the result is ``unclear``; empty for a valid answer.
    error: str = ''

    @property
    def is_unclear(self) -> bool:
        return self.result == RESULT_UNCLEAR


def _unclear(reason: str) -> ReadinessVerdict:
    return ReadinessVerdict(result=RESULT_UNCLEAR, error=reason)


def _validate(data: dict) -> ReadinessVerdict:
    result = data.get('result')
    if result not in AGENT_RESULTS:
        return _unclear(f'Ungültiges result: {result!r}')
    summary = data.get('summary')
    if not isinstance(summary, str) or not summary.strip():
        return _unclear('summary fehlt oder ist kein Text')
    questions, err = _string_list(data.get('questions'), 'questions')
    if err:
        return _unclear(err)
    files, err = _string_list(data.get('affected_files'), 'affected_files')
    if err:
        return _unclear(err)
    if result == RESULT_QUESTIONS and not questions:
        return _unclear('result=questions ohne Fragen')
    if result != RESULT_QUESTIONS:
        questions = []
    return ReadinessVerdict(
        result=result, summary=summary.strip(), questions=questions, affected_files=files,
    )


def parse_readiness_verdict(raw: Any) -> ReadinessVerdict:
    """Parse the agent's answer into a :class:`ReadinessVerdict`; never raises."""
    if not isinstance(raw, str) or not raw.strip():
        return _unclear('Leere Antwort')
    try:
        sources = [raw]
        sources.extend(m.group(1) for m in _FENCE_RE.finditer(raw))
        candidates = [
            obj for src in sources for obj in _iter_json_objects(src) if 'result' in obj
        ]
        if not candidates:
            return _unclear('Kein JSON-Objekt mit „result“ in der Antwort gefunden')
        # The last valid candidate wins: a final answer follows quoted examples.
        verdict = None
        for cand in reversed(candidates):
            verdict = _validate(cand)
            if not verdict.is_unclear:
                return verdict
        return verdict
    except Exception as exc:  # defensive: the contract is "no exception"
        return _unclear(f'Antwort nicht lesbar: {exc}')


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #

READINESS_RULES = """\
## Aufgabe
Prüfe gegen den Code im Checkout (aktueller Stand des Default-Branches), ob dieses Issue ohne Rückfragen umsetzbar ist:
- `ready`: Alle nötigen Informationen liegen vor, die Aufgabe ist umsetzbar. Nenne die voraussichtlich betroffenen Dateien in `affected_files`.
- `questions`: Es fehlt etwas, das die Umsetzung tatsächlich blockiert. Stelle in `questions` jede Frage einzeln, konkret und beantwortbar.

## Regeln
- Nur lesen: Verändere nichts – kein Schreiben, kein Commit, kein Push, kein PR, keine Änderung in Agira.
- Stelle Fragen nur, wenn sie die Umsetzung tatsächlich blockieren. Was sich aus Code oder Kontext selbst klären lässt oder eine vertretbare Entscheidung des Umsetzers ist, ist keine Frage.
- Bereits gestellte und beantwortete Fragen nicht erneut stellen. Offene Fragen nur wiederholen, wenn sie weiterhin nötig sind.
- `summary` begründet das Ergebnis knapp (Deutsch).
- Du läufst headless: Führe alle Befehle im Vordergrund aus; plane keine Wakeups.
- Antworte ausschließlich mit **genau einem** JSON-Objekt nach diesem Schema, ohne Text davor oder danach:

"""


def build_readiness_prompt(item) -> str:
    """Build the read-only readiness prompt for ``item``."""
    parts = [f'# Readiness-Prüfung: {item.title}', '',
             'Prüfe dieses Backlog-Issue (Checkout im aktuellen Verzeichnis).', '']
    description = strip_git_workflow_hint(item.description)
    parts += ['## Beschreibung', description or '(keine Beschreibung)', '']
    solution = (item.solution_description or '').strip()
    if solution:
        parts += ['## Lösungsbeschreibung', solution, '']

    questions = list(item.open_questions.order_by('sort_order', 'created_at', 'id'))
    open_questions = [q for q in questions if q.status == OpenQuestionStatus.OPEN]
    answered = [q for q in questions if q.status == OpenQuestionStatus.ANSWERED]
    if answered:
        parts += ['## Beantwortete Fragen']
        for q in answered:
            answer = (q.get_answer_display_text() or q.answer_text or '').strip()
            parts += [f'- **Frage:** {q.question.strip()}',
                      f'  **Antwort:** {answer or "(ohne Antworttext)"}']
        parts += ['']
    if open_questions:
        parts += ['## Offene Fragen']
        parts += [f'- {q.question.strip()}' for q in open_questions]
        parts += ['']

    parts += [READINESS_RULES + READINESS_SCHEMA_EXAMPLE]
    return '\n'.join(parts)


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #

@dataclass
class ReadinessApplyResult:
    # 'ready' | 'questions' | 'unclear' | 'already_applied'
    outcome: str
    comment: Optional[ItemComment] = None
    # Set when ``ready`` led to an implementation job.
    enqueued_job: Any = None
    enqueue_error: str = ''


def build_report(job, verdict: ReadinessVerdict, status_changed: bool) -> str:
    """Markdown comment body (starts with the idempotency marker)."""
    when = (job.finished_at or job.created_at).strftime('%Y-%m-%d %H:%M')
    lines = [MARKER_TEMPLATE.format(job_id=job.pk),
             f'## Readiness-Prüfung – Job #{job.pk} ({when})', '',
             f'**Ergebnis:** {_RESULT_LABELS[verdict.result]}', '']
    if verdict.summary:
        lines += ['**Begründung:** ' + verdict.summary, '']
    if verdict.is_unclear and verdict.error:
        lines += [f'**Grund:** {verdict.error}', '']
    if verdict.questions:
        lines += ['### Fragen'] + [f'- {q}' for q in verdict.questions] + ['']
    if verdict.affected_files:
        lines += ['### Betroffene Dateien'] + [f'- `{f}`' for f in verdict.affected_files] + ['']
    if verdict.result == RESULT_QUESTIONS:
        lines += ['**Empfehlung:** Die offenen Fragen wurden am Item angelegt'
                  + (', das Item steht auf „Clarification“. Bitte beantworten.'
                     if status_changed else ' (Status unverändert). Bitte beantworten.')]
    elif verdict.result == RESULT_READY:
        lines += ['**Empfehlung:** Das Item ist ohne Rückfragen umsetzbar.']
    else:
        lines += ['**Empfehlung:** Die Antwort des Agenten war nicht lesbar – '
                  'manuelle Prüfung nötig.']
    return '\n'.join(lines).strip() + '\n'


def _has_open_pr(item) -> bool:
    return item.external_mappings.filter(kind=ExternalIssueKind.PR, state='open').exists()


def _is_epic_sub_issue(item) -> bool:
    return item.parent_id is not None and item.parent.children.exists()


def _auto_implement(item):
    """Enqueue ``item`` for implementation; ``(job, error)``, never raises."""
    from core.services.claude_queue.enqueue import (
        enqueue_epic_for_claude,
        enqueue_item_for_claude,
    )
    from core.services.claude_queue.epic import is_epic

    try:
        if is_epic(item):
            job, _created = enqueue_epic_for_claude(item, actor=None)
        else:
            job, _created = enqueue_item_for_claude(item, actor=None)
        return job, ''
    except Exception as exc:  # noqa: BLE001 — recorded, never thrown (e.g. missing credential)
        logger.warning('Auto-implementation of item #%s not enqueued: %s', item.pk, exc)
        return None, str(exc)


def apply_readiness_result(job) -> ReadinessApplyResult:
    """Apply ``job``'s stored answer to its item; safe to call repeatedly."""
    from core.services.workflow.item_workflow_guard import ItemWorkflowGuard

    item = job.item
    marker = MARKER_TEMPLATE.format(job_id=job.pk)
    existing = ItemComment.objects.filter(item=item, body__startswith=marker).first()
    if existing is not None:
        return ReadinessApplyResult(outcome='already_applied', comment=existing)

    verdict = parse_readiness_verdict(job.assessment_report)
    # The item may have been moved on while the job ran; never override that.
    move_to_review = verdict.result == RESULT_QUESTIONS and item.status == ItemStatus.BACKLOG

    with transaction.atomic():
        if verdict.result == RESULT_QUESTIONS:
            for question in verdict.questions:
                IssueOpenQuestion.objects.create(
                    issue=item, question=question, source=OpenQuestionSource.AI_AGENT,
                )
        comment = ItemComment.objects.create(
            item=item,
            author=None,
            visibility=CommentVisibility.INTERNAL,
            kind=CommentKind.AI_GENERATED,
            subject='Readiness',
            body=build_report(job, verdict, status_changed=move_to_review),
        )
        # ``unclear`` sets the marker too: otherwise the item would be picked
        # up again and again.
        item.readiness_checked_at = timezone.now()
        item.readiness_result = ItemReadinessResult(verdict.result).value
        item.save(update_fields=['readiness_checked_at', 'readiness_result'])

    if move_to_review:
        ItemWorkflowGuard().transition(item, ItemStatus.REVIEW, actor=None)

    result = ReadinessApplyResult(outcome=verdict.result, comment=comment)

    if verdict.is_unclear:
        if not job.completion_uncertain:
            job.completion_uncertain = True
            job.completion_uncertain_reason = f'Readiness-Antwort nicht lesbar: {verdict.error}'
            job.save(update_fields=['completion_uncertain', 'completion_uncertain_reason'])
    elif verdict.result == RESULT_READY:
        _maybe_auto_implement(item, comment, result)

    ActivityService().log(
        verb='claudequeuejob.readiness_applied',
        target=item,
        summary=f'Readiness-Job #{job.pk} angewendet: {verdict.result}',
    )
    return result


def _maybe_auto_implement(item, comment, result: ReadinessApplyResult) -> None:
    """Enqueue a ready item when the project opted in; note the outcome."""
    if not item.project.auto_implement_ready:
        return
    # A sub-issue is only ever run by its epic's chain, never on its own.
    if _is_epic_sub_issue(item):
        return
    if item.status != ItemStatus.BACKLOG or _has_open_pr(item):
        return

    job, error = _auto_implement(item)
    if job is not None:
        note = f'**Automatische Umsetzung:** Agent-Queue-Job #{job.pk} angelegt.'
        result.enqueued_job = job
        verb, summary = 'item.readiness_auto_implement', f'Automatische Umsetzung eingereiht (Job #{job.pk})'
    else:
        note = f'**Automatische Umsetzung fehlgeschlagen:** {error}'
        result.enqueue_error = error
        verb, summary = (
            'item.readiness_auto_implement_failed',
            f'Automatische Umsetzung nicht eingereiht: {error}',
        )
    comment.body = comment.body.rstrip('\n') + '\n\n' + note + '\n'
    comment.save(update_fields=['body'])
    ActivityService().log(verb=verb, target=item, summary=summary)
