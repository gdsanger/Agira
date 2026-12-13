"""Record PR merges of queue jobs from GitHub's own answer (for the UI and for Jeeves).

``check_merges`` is read-only: it asks GitHub for the PR of every job in "Merge fehlt"
and reports the state, nothing is applied. ``record_merge`` applies a merge exactly like
the webhook would (``GitHubService.apply_pr_state_from_github``) and refuses unless GitHub
reports the PR as merged, so nothing is recorded that did not happen. Neither merges a PR.
"""

import logging

from core.services.claude_queue import attention, board

logger = logging.getLogger(__name__)


def failure_text(exc, pr_number):
    """A fixed, user-facing reason for a failed GitHub lookup, chosen by exception type only.

    Never the exception text, so no internals are echoed; details stay in the server log.
    """
    from core.services.integrations.errors import (
        IntegrationAuthError,
        IntegrationDisabled,
        IntegrationNotConfigured,
        IntegrationPermanentError,
        IntegrationRateLimited,
        IntegrationTemporaryError,
    )

    if isinstance(exc, IntegrationDisabled):
        return "GitHub-Integration ist deaktiviert."
    if isinstance(exc, IntegrationNotConfigured):
        return "GitHub ist nicht konfiguriert (Token fehlt)."
    if isinstance(exc, IntegrationAuthError):
        return "GitHub verweigert den Zugriff – Token und Berechtigungen prüfen."
    if isinstance(exc, IntegrationRateLimited):
        return "GitHub-Rate-Limit erreicht – später erneut versuchen."
    if isinstance(exc, IntegrationPermanentError):
        return (
            f"GitHub kennt PR #{pr_number} nicht – Repository-Angabe am Projekt "
            "und PR-Nummer prüfen."
        )
    if isinstance(exc, IntegrationTemporaryError):
        return "GitHub ist nicht erreichbar – später erneut versuchen."
    if isinstance(exc, ValueError):
        return "Am Projekt ist kein GitHub-Repository hinterlegt."
    return "Merge-Abgleich fehlgeschlagen – Details stehen im Server-Log."


def record_merge(job):
    """Apply the PR state GitHub reports for ``job``; ``recorded`` only for a merged PR.

    Returns ``{'job_id', 'pr_number', 'recorded', 'outcome', 'message'}`` with outcome one of
    ``recorded``, ``no_pr``, ``no_mapping``, ``not_merged``, ``github_error``.
    """
    from core.services.github.service import GitHubService

    answer = {'job_id': job.pk, 'pr_number': job.pr_number, 'recorded': False}
    if not job.pr_number:
        return {**answer, 'outcome': 'no_pr', 'message': f"Job #{job.pk} has no PR."}
    try:
        result = GitHubService().apply_pr_state_from_github(job.item, job.pr_number)
    except Exception as exc:  # noqa: BLE001 — details stay in the log, not in the answer
        logger.exception("Merge record failed for job #%s", job.pk)
        return {**answer, 'outcome': 'github_error', 'message': failure_text(exc, job.pr_number)}
    if not result.get('matched'):
        logger.warning("Record merge refused for job #%s: no PR mapping for PR #%s",
                       job.pk, job.pr_number)
        return {
            **answer,
            'outcome': 'no_mapping',
            'message': f"Kein PR-Mapping für PR #{job.pr_number} gefunden – Merge nicht hinterlegt.",
        }
    state = result.get('new_state')
    if state != 'merged':
        logger.warning("Record merge refused for job #%s: PR #%s is '%s' on GitHub, not merged",
                       job.pk, job.pr_number, state)
        return {
            **answer,
            'outcome': 'not_merged',
            'github_state': state,
            'message': f"PR #{job.pr_number} ist auf GitHub nicht gemergt (Status: {state}).",
        }
    return {**answer, 'recorded': True, 'outcome': 'recorded', 'github_state': 'merged',
            'message': f"Merge von PR #{job.pr_number} hinterlegt."}


def _github_state(pr):
    if pr.get('merged') or pr.get('merged_at'):
        return 'merged'
    return pr.get('state') or None


def check_merges():
    """Read-only: GitHub's state of the PR of every job in "Merge fehlt".

    Returns ``[{'job_id', 'pr_number', 'pr_url', 'item_id', 'github_state', 'error'}]``;
    ``github_state`` is ``merged``, ``open``, ``closed`` or None when GitHub could not answer.
    """
    from core.services.github.service import GitHubService

    service = GitHubService()
    client = None
    answers = []
    for job in attention._candidates():
        if board.derive_board_state(job) != board.MERGE_MISSING:
            continue
        entry = {
            'job_id': job.pk,
            'pr_number': job.pr_number,
            'pr_url': job.pr_url or None,
            'item_id': job.item_id,
            'github_state': None,
            'error': None,
        }
        try:
            client = client or service._get_client()
            owner, repo = service._get_repo_info(job.item)
            entry['github_state'] = _github_state(client.get_pr(owner, repo, job.pr_number))
        except Exception as exc:  # noqa: BLE001 — one job's failure does not stop the others
            logger.warning("Merge check failed for job #%s: %s", job.pk, type(exc).__name__)
            entry['error'] = failure_text(exc, job.pr_number)
        answers.append(entry)
    return answers
