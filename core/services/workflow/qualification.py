"""
Triage marker of an item: reset ("Neu bewerten") so the next triage run
assesses it again.
"""
import logging

from django.db import transaction

from core.models import Item, ItemStatus
from core.services.activity import ActivityService
from core.services.workflow.item_workflow_guard import ItemWorkflowGuard

logger = logging.getLogger(__name__)


@transaction.atomic
def reset_qualification(item: Item, actor=None) -> Item:
    """Clear the triage marker and send the item back to Inbox.

    Open questions stay untouched. The status change goes through the
    workflow guard, so ItemStatusChange and the status activity are written.
    """
    was_inbox = item.status == ItemStatus.INBOX
    item.qualified_at = None
    item.qualification_result = ''
    item.qualification_summary = ''
    # Persists the reset fields together with the status change.
    ItemWorkflowGuard().transition(item, ItemStatus.INBOX, actor)
    if was_inbox:
        # transition() skips the save when the item is already in Inbox.
        item.save(update_fields=['qualified_at', 'qualification_result', 'qualification_summary'])

    ActivityService().log(
        verb='item.qualification_reset',
        target=item,
        actor=actor,
        summary='Triage-Bewertung zurückgesetzt (Neu bewerten)',
    )
    return item
