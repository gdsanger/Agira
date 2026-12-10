"""Run the lifecycle agent steps; meant to be called from cron.

Currently one step, ``triage``: unassessed Inbox items of projects with
``auto_triage`` get a read-only ``triage`` job in the Agent Queue. The worker
(``run_claude_worker``) runs the jobs; this command only enqueues them.

    python manage.py run_lifecycle_agents --limit 5
    python manage.py run_lifecycle_agents --dry-run --project-id 3
"""
import logging

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef

from core.models import ClaudeQueueJob, ClaudeQueueJobStatus, Item, ItemStatus
from core.services.claude_queue.enqueue import enqueue_triage

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 5

# A job in any of these states is "active": the item is already being handled.
ACTIVE_JOB_STATUSES = (
    ClaudeQueueJobStatus.BLOCKED,
    ClaudeQueueJobStatus.QUEUED,
    ClaudeQueueJobStatus.RUNNING,
    ClaudeQueueJobStatus.ORCHESTRATING,
    ClaudeQueueJobStatus.WAITING_LIMIT,
)


def select_triage_candidates(project_id=None):
    """Inbox items that still need a triage, oldest first."""
    active_job = ClaudeQueueJob.objects.filter(
        item=OuterRef('pk'), status__in=ACTIVE_JOB_STATUSES,
    )
    qs = (
        Item.objects.filter(
            status=ItemStatus.INBOX,
            qualified_at__isnull=True,
            project__auto_triage=True,
        )
        .exclude(project__github_owner='')
        .exclude(project__github_repo='')
        .annotate(has_active_job=Exists(active_job))
        .filter(has_active_job=False)
        .select_related('project')
        .order_by('created_at', 'id')
    )
    if project_id is not None:
        qs = qs.filter(project_id=project_id)
    return qs


class Command(BaseCommand):
    help = 'Run the lifecycle agent steps (triage of new Inbox items).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=DEFAULT_LIMIT,
            help=f'Maximum number of jobs per run (default {DEFAULT_LIMIT}).',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Only list the items that would be enqueued.',
        )
        parser.add_argument(
            '--project-id', type=int, default=None,
            help='Restrict the run to one project.',
        )

    def handle(self, *args, **options):
        self.run_triage(
            limit=max(options['limit'], 0),
            dry_run=options['dry_run'],
            project_id=options['project_id'],
        )

    def run_triage(self, limit, dry_run, project_id):
        enqueued = 0
        for item in select_triage_candidates(project_id):
            if enqueued >= limit:
                break
            if dry_run:
                self.stdout.write(f'[dry-run] Triage für Item #{item.pk}: {item.title}')
                enqueued += 1
                continue
            try:
                job, created = enqueue_triage(item)
            except Exception as exc:  # noqa: BLE001 — one broken item must not stop the run
                logger.warning('Triage of item #%s not enqueued: %s', item.pk, exc)
                self.stdout.write(self.style.WARNING(
                    f'Item #{item.pk} übersprungen: {exc}'
                ))
                continue
            if created:
                enqueued += 1
                self.stdout.write(f'Triage-Job #{job.pk} für Item #{item.pk} angelegt')
        verb = 'würden angelegt' if dry_run else 'angelegt'
        self.stdout.write(self.style.SUCCESS(f'triage: {enqueued} Job(s) {verb}'))
        return enqueued
