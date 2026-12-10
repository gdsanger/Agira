"""Which agent provider reviews an item (#1300, #1472).

One rule, one place: the UI, the enqueue guards and the tests all ask
:func:`effective_review_provider`.

* ``item.review_provider`` set → that provider (manual override).
* otherwise Claude. The former "other provider than the implementation" rule
  made hardly any implementation pass its review, so it was dropped.
"""

from core.models import AgentProvider


def effective_review_provider(item) -> str:
    """Resolve the provider that reviews ``item`` (see module docstring)."""
    explicit = getattr(item, 'review_provider', '') or ''
    if explicit in AgentProvider.values:
        return explicit
    return AgentProvider.CLAUDE
