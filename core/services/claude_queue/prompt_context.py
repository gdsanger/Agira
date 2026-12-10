"""Prompt sections derived from an item's open questions.

Answered questions are part of the specification for the implementation and
review prompts; still-open ones tell the agent to decide and justify.
"""
from __future__ import annotations

from core.models import OpenQuestionStatus


def _indent(text: str) -> str:
    return text.strip().replace('\n', '\n    ')


def build_clarifications_section(item) -> str:
    """Return the "Geklärte Fragen" Markdown section, or '' if none answered."""
    questions = item.open_questions.filter(
        status=OpenQuestionStatus.ANSWERED,
    ).select_related('standard_answer').order_by('sort_order', 'created_at', 'id')
    entries = []
    for q in questions:
        answer = (q.get_answer_display_text() or q.answer_text or '').strip()
        if not answer:
            continue
        entries.append(
            f"- **Frage:** {_indent(q.question)}\n"
            f"  **Antwort:** {_indent(answer)}"
        )
    if not entries:
        return ''
    return '\n'.join(['## Geklärte Fragen', *entries])


def build_open_questions_section(item) -> str:
    """Return the "Noch offene Fragen" section, or '' if none are open."""
    questions = item.open_questions.filter(
        status=OpenQuestionStatus.OPEN,
    ).order_by('sort_order', 'created_at', 'id')
    lines = [f"- {_indent(q.question)}" for q in questions]
    if not lines:
        return ''
    return '\n'.join([
        '## Noch offene Fragen',
        *lines,
        '',
        'Entscheide diese Fragen nach bestem Wissen anhand des Codes und '
        'begründe jede Entscheidung im PR-Text unter „## Warum / Entscheidungen“.',
    ])
