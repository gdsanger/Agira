"""Thresholds and labels of the lifecycle watchdog (#1473)."""

from datetime import timedelta

INBOX_STALE_AFTER = timedelta(days=3)
CLARIFICATION_STALE_AFTER = timedelta(days=7)
PR_OPEN_STALE_AFTER = timedelta(days=3)
TESTING_WITHOUT_REVIEW_AFTER = timedelta(days=14)
WORKING_ORPHAN_AFTER = timedelta(days=1)

RULE_INBOX_STALE = 'inbox_stale'
RULE_CLARIFICATION_STALE = 'clarification_stale'
RULE_PR_OPEN_STALE = 'pr_open_stale'
RULE_TESTING_WITHOUT_REVIEW = 'testing_without_review'
RULE_WORKING_ORPHAN = 'working_orphan'
RULE_JOB_FAILED_ITEM_WORKING = 'job_failed_item_working'
RULE_PR_STATE_MISMATCH = 'pr_state_mismatch'

# AI watchdog (#1474): rule key is ``ai_<kind>``.
AI_CHECK_INTERVAL = timedelta(days=7)
AI_KINDS = {
    'unclear': 'KI: Unklare Beschreibung',
    'contradictory': 'KI: Widersprüchlich',
    'illogical': 'KI: Unlogisch',
    'duplicate_suspect': 'KI: Verdacht auf Dublette',
}

# Display order of the rules (report, item detail) and their human labels.
RULE_LABELS = {
    RULE_INBOX_STALE: 'Inbox liegt zu lange',
    RULE_CLARIFICATION_STALE: 'Offene Rückfragen ohne Antwort',
    RULE_PR_OPEN_STALE: 'PR wartet auf Merge',
    RULE_TESTING_WITHOUT_REVIEW: 'Implemented ohne Review',
    RULE_WORKING_ORPHAN: 'Working ohne Job und PR',
    RULE_JOB_FAILED_ITEM_WORKING: 'Job fehlgeschlagen, Item in Working',
    RULE_PR_STATE_MISMATCH: 'PR-Status von Job und GitHub weicht ab',
    **{f'ai_{kind}': label for kind, label in AI_KINDS.items()},
}
