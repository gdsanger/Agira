"""Read-only triage of new Inbox items (``triage`` queue jobs).

A triage agent (Claude, read-only checkout of the project's trunk) assesses an
Inbox item against the code and the known context and answers with one JSON
object::

    {
      "result": "ready" | "questions" | "solved" | "duplicate" | "not_sensible",
      "summary": "short reasoning",
      "questions": ["..."],
      "references": ["#123", "core/models.py"]
    }

``unclear`` is never produced by the agent: it is the parser's own result for
anything it cannot trust. The parser never raises. Like the review, the agent
only produces the answer; :func:`apply_triage_result` — run by the worker —
writes the item marker, the comment and, for ``questions``, the open questions
and the status change. Nothing is ever closed automatically.

Applying is idempotent per job: a marker in the report comment guards against
duplicates on retry / re-claim.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

from django.db import transaction
from django.utils import timezone

from core.models import (
    CommentKind,
    CommentVisibility,
    IssueOpenQuestion,
    ItemComment,
    ItemQualificationResult,
    ItemStatus,
    OpenQuestionSource,
    OpenQuestionStatus,
)
from core.services.activity import ActivityService
from core.services.claude_queue.prompt_context import build_clarifications_section
from core.services.claude_queue.review import (
    _FENCE_RE,
    _iter_json_objects,
    strip_git_workflow_hint,
)

logger = logging.getLogger(__name__)

RESULT_READY = 'ready'
RESULT_QUESTIONS = 'questions'
RESULT_SOLVED = 'solved'
RESULT_DUPLICATE = 'duplicate'
RESULT_NOT_SENSIBLE = 'not_sensible'
RESULT_UNCLEAR = 'unclear'

AGENT_RESULTS = (
    RESULT_READY, RESULT_QUESTIONS, RESULT_SOLVED, RESULT_DUPLICATE, RESULT_NOT_SENSIBLE,
)

MARKER_TEMPLATE = '<!-- claude-queue:triage-report job={job_id} -->'

_RESULT_LABELS = {
    RESULT_READY: 'Bereit für die Umsetzung',
    RESULT_QUESTIONS: 'Fragen offen',
    RESULT_SOLVED: 'Vermutlich bereits gelöst',
    RESULT_DUPLICATE: 'Vermutlich Dublette',
    RESULT_NOT_SENSIBLE: 'Vermutlich nicht sinnvoll',
    RESULT_UNCLEAR: 'Bewertung unklar',
}

_RECOMMENDATIONS = {
    RESULT_READY: 'Das Item enthält genug Informationen für ein umsetzbares Issue. '
                  'Ob und wann es ins Backlog kommt, entscheidet ein Mensch.',
    RESULT_QUESTIONS: 'Die offenen Fragen wurden am Item angelegt, das Item steht auf '
                      '„Clarification“. Bitte beantworten.',
    RESULT_SOLVED: 'Empfehlung: Anhand der Verweise prüfen und das Item ggf. schließen. '
                   'Es wurde nicht automatisch geschlossen.',
    RESULT_DUPLICATE: 'Empfehlung: Anhand der Verweise prüfen und das Item ggf. als Dublette '
                      'schließen. Es wurde nicht automatisch geschlossen.',
    RESULT_NOT_SENSIBLE: 'Empfehlung: Begründung prüfen und das Item ggf. verwerfen. '
                         'Es wurde nicht automatisch geschlossen.',
    RESULT_UNCLEAR: 'Die Antwort des Agenten war nicht lesbar – manuelle Prüfung nötig.',
}

# Shown to the agent in the triage prompt.
TRIAGE_SCHEMA_EXAMPLE = """{
  "result": "ready | questions | solved | duplicate | not_sensible",
  "summary": "short reasoning",
  "questions": ["only for result=questions: one open question per entry"],
  "references": ["#123", "core/models.py"]
}"""

# JSON Schema of the answer (strict structured-output mode demands every
# property in ``required`` and ``additionalProperties: false``).
TRIAGE_JSON_SCHEMA = {
    'type': 'object',
    'properties': {
        'result': {'type': 'string', 'enum': list(AGENT_RESULTS)},
        'summary': {'type': 'string'},
        'questions': {'type': 'array', 'items': {'type': 'string'}},
        'references': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['result', 'summary', 'questions', 'references'],
    'additionalProperties': False,
}


@dataclass
class TriageVerdict:
    result: str
    summary: str = ''
    questions: List[str] = field(default_factory=list)
    references: List[str] = field(default_factory=list)
    # Why the result is ``unclear``; empty for a valid answer.
    error: str = ''

    @property
    def is_unclear(self) -> bool:
        return self.result == RESULT_UNCLEAR


def _unclear(reason: str) -> TriageVerdict:
    return TriageVerdict(result=RESULT_UNCLEAR, error=reason)


def _string_list(value: Any, name: str):
    """``(list, error)``: a list of non-empty stripped strings; ``None`` is empty."""
    if value is None:
        return [], ''
    if not isinstance(value, list):
        return [], f'{name} ist keine Liste'
    out: List[str] = []
    for i, entry in enumerate(value):
        if not isinstance(entry, str):
            return [], f'{name}[{i}] ist kein Text'
        if entry.strip():
            out.append(entry.strip())
    return out, ''


def _validate(data: dict) -> TriageVerdict:
    result = data.get('result')
    if result not in AGENT_RESULTS:
        return _unclear(f'Ungültiges result: {result!r}')
    summary = data.get('summary')
    if not isinstance(summary, str) or not summary.strip():
        return _unclear('summary fehlt oder ist kein Text')
    questions, err = _string_list(data.get('questions'), 'questions')
    if err:
        return _unclear(err)
    references, err = _string_list(data.get('references'), 'references')
    if err:
        return _unclear(err)
    if result == RESULT_QUESTIONS and not questions:
        return _unclear('result=questions ohne Fragen')
    if result != RESULT_QUESTIONS:
        questions = []
    return TriageVerdict(
        result=result, summary=summary.strip(), questions=questions, references=references,
    )


def parse_triage_verdict(raw: Any) -> TriageVerdict:
    """Parse the agent's answer into a :class:`TriageVerdict`; never raises."""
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

TRIAGE_RULES = """\
## Aufgabe
Bewerte dieses neue Issue gegen den Code im Checkout (aktueller Stand des Default-Branches) und den Kontext oben. Beantworte:
- `ready`: Die Informationen reichen für ein umsetzbares Issue, und es ist weder gelöst noch Dublette noch unsinnig.
- `questions`: Es fehlen Informationen. Stelle in `questions` jede Frage einzeln, konkret und beantwortbar. Frage nichts, was sich aus Code oder Kontext selbst klären lässt.
- `solved`: Das Anliegen ist im Code bereits umgesetzt. Nenne die Dateien in `references`.
- `duplicate`: Ein anderes Item deckt dasselbe ab. Nenne es als `#<id>` in `references`.
- `not_sensible`: Das Anliegen ist nicht sinnvoll (z. B. widersprüchlich, nicht umsetzbar oder ohne Nutzen). Begründe es.

## Regeln
- Nur lesen: Verändere nichts – kein Schreiben, kein Commit, kein Push, kein PR, keine Änderung in Agira.
- Prüfe gegen den Code im Checkout, nicht nur gegen den Text.
- Bereits gestellte und beantwortete Fragen nicht erneut stellen. Offene Fragen nur wiederholen, wenn sie weiterhin nötig sind.
- Im Zweifel zwischen `ready` und `questions`: `questions`, aber nur bei echten Lücken.
- `summary` begründet das Ergebnis knapp (Deutsch). `references` enthält Items (`#123`) und Dateien (`pfad/datei.py`), auf die sich die Begründung stützt.
- Du läufst headless: Führe alle Befehle im Vordergrund aus; plane keine Wakeups.
- Antworte ausschließlich mit **genau einem** JSON-Objekt nach diesem Schema, ohne Text davor oder danach:

"""


def build_triage_prompt(item, rag_context_text: str = '') -> str:
    """Build the read-only triage prompt for ``item``."""
    parts = [f'# Triage: {item.title}', '',
             'Bewerte dieses neue Issue (Checkout im aktuellen Verzeichnis).', '']
    description = strip_git_workflow_hint(item.description)
    parts += ['## Beschreibung', description or '(keine Beschreibung)', '']

    clarifications = build_clarifications_section(item)
    if clarifications:
        parts += [clarifications, '']
    open_questions = item.open_questions.filter(
        status=OpenQuestionStatus.OPEN,
    ).order_by('sort_order', 'created_at', 'id')
    if open_questions:
        parts += ['## Noch offene Fragen']
        parts += [f'- {q.question.strip()}' for q in open_questions]
        parts += ['']

    parts += ['## Kontext aus anderen Items und PR-Beschreibungen',
              (rag_context_text or '').strip() or '(kein zusätzlicher Kontext gefunden)', '']
    parts += [TRIAGE_RULES + TRIAGE_SCHEMA_EXAMPLE]
    return '\n'.join(parts)


def build_triage_rag_context(item, user=None) -> str:
    """RAG context text for ``item``; ``''`` when unavailable (never raises)."""
    from core.services.rag import build_extended_context

    query = f'{item.title}\n\n{strip_git_workflow_hint(item.description)}'.strip()
    try:
        context = build_extended_context(
            query=query,
            project_id=str(item.project_id),
            item_id=str(item.id),
            current_item_id=str(item.id),
            user=user,
        )
        return context.to_context_text() if context.all_items else ''
    except Exception:  # noqa: BLE001 — optional context only
        logger.warning('RAG context for triage of item #%s unavailable', item.pk, exc_info=True)
        return ''


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #

@dataclass
class TriageApplyResult:
    outcome: str  # 'ready' | 'questions' | 'noted' | 'unclear' | 'already_applied'
    comment: Optional[ItemComment] = None


def build_report(job, verdict: TriageVerdict, status_changed: bool) -> str:
    """Markdown comment body (starts with the idempotency marker)."""
    when = (job.finished_at or job.created_at).strftime('%Y-%m-%d %H:%M')
    lines = [MARKER_TEMPLATE.format(job_id=job.pk),
             f'## Triage – Job #{job.pk} ({when})', '',
             f'**Ergebnis:** {_RESULT_LABELS[verdict.result]}', '']
    if verdict.summary:
        lines += ['**Begründung:** ' + verdict.summary, '']
    if verdict.is_unclear and verdict.error:
        lines += [f'**Grund:** {verdict.error}', '']
    if verdict.questions:
        lines += ['### Fragen'] + [f'- {q}' for q in verdict.questions] + ['']
    if verdict.references:
        lines += ['### Verweise'] + [f'- {r}' for r in verdict.references] + ['']
    recommendation = _RECOMMENDATIONS[verdict.result]
    if verdict.result == RESULT_QUESTIONS and not status_changed:
        recommendation = ('Die offenen Fragen wurden am Item angelegt (Status unverändert, '
                          'da das Item nicht mehr in der Inbox war). Bitte beantworten.')
    lines += [f'**Empfehlung:** {recommendation}']
    return '\n'.join(lines).strip() + '\n'


def apply_triage_result(job) -> TriageApplyResult:
    """Apply ``job``'s stored answer to its item; safe to call repeatedly."""
    from core.services.workflow.item_workflow_guard import ItemWorkflowGuard

    item = job.item
    marker = MARKER_TEMPLATE.format(job_id=job.pk)
    existing = ItemComment.objects.filter(item=item, body__startswith=marker).first()
    if existing is not None:
        return TriageApplyResult(outcome='already_applied', comment=existing)

    verdict = parse_triage_verdict(job.assessment_report)
    # The item may have been moved on while the job ran; never override that.
    move_to_review = verdict.result == RESULT_QUESTIONS and item.status == ItemStatus.INBOX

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
            subject='Triage',
            body=build_report(job, verdict, status_changed=move_to_review),
        )
        # ``unclear`` sets the marker too: otherwise the item would be picked
        # up again and again.
        item.qualified_at = timezone.now()
        item.qualification_result = ItemQualificationResult(verdict.result).value
        item.qualification_summary = verdict.summary or verdict.error
        item.save(update_fields=['qualified_at', 'qualification_result', 'qualification_summary'])

    if move_to_review:
        ItemWorkflowGuard().transition(item, ItemStatus.REVIEW, actor=None)

    if verdict.is_unclear:
        outcome = 'unclear'
        if not job.completion_uncertain:
            job.completion_uncertain = True
            job.completion_uncertain_reason = f'Triage-Antwort nicht lesbar: {verdict.error}'
            job.save(update_fields=['completion_uncertain', 'completion_uncertain_reason'])
    elif verdict.result == RESULT_QUESTIONS:
        outcome = 'questions'
    elif verdict.result == RESULT_READY:
        outcome = 'ready'
    else:
        outcome = 'noted'

    ActivityService().log(
        verb='claudequeuejob.triage_applied',
        target=item,
        summary=f'Triage-Job #{job.pk} angewendet: {verdict.result}',
    )
    return TriageApplyResult(outcome=outcome, comment=comment)
