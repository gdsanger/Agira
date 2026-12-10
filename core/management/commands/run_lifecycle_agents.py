"""Run the lifecycle agent steps; meant to be called from cron.

Steps (all run when none is selected with ``--step``):

* ``triage``: unassessed Inbox items of projects with ``auto_triage`` get a
  read-only ``triage`` job in the Agent Queue.
* ``readiness``: Backlog items of projects with ``auto_readiness`` that were
  not checked since they entered the Backlog get a read-only ``readiness`` job.

The worker (``run_claude_worker``) runs the jobs; this command only enqueues them.

    python manage.py run_lifecycle_agents --limit 5
    python manage.py run_lifecycle_agents --dry-run --project-id 3
"""
import logging

from django.core.management.base import BaseCommand
from django.db.models import Exists, F, OuterRef, Q, Subquery

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobStatus, ExternalIssueKind, ExternalIssueMapping, Item, ItemStatus,
    ItemStatusChange,
)
from core.services.claude_queue.enqueue import enqueue_readiness, enqueue_triage

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 5
STEPS = ('triage', 'readiness')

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


def select_readiness_candidates(project_id=None):
    """Backlog items that still need a readiness check, oldest first.

    A check is outdated once the item entered the Backlog again afterwards
    (newest ``ItemStatusChange`` to ``Backlog``), e.g. back from Clarification.
    """
    active_job = ClaudeQueueJob.objects.filter(
        item=OuterRef('pk'), status__in=ACTIVE_JOB_STATUSES,
    )
    open_pr = ExternalIssueMapping.objects.filter(
        item=OuterRef('pk'), kind=ExternalIssueKind.PR, state='open',
    )
    last_backlog_entry = (
        ItemStatusChange.objects.filter(item=OuterRef('pk'), to_status=ItemStatus.BACKLOG)
        .order_by('-changed_at', '-id')
        .values('changed_at')[:1]
    )
    qs = (
        Item.objects.filter(
            status=ItemStatus.BACKLOG,
            project__auto_readiness=True,
        )
        .exclude(project__github_owner='')
        .exclude(project__github_repo='')
        .annotate(
            has_active_job=Exists(active_job),
            has_open_pr=Exists(open_pr),
            last_backlog_entry=Subquery(last_backlog_entry),
        )
        .filter(has_active_job=False, has_open_pr=False)
        .filter(
            Q(readiness_checked_at__isnull=True)
            | Q(last_backlog_entry__gt=F('readiness_checked_at'))
        )
        .select_related('project')
        .order_by('created_at', 'id')
    )
    if project_id is not None:
        qs = qs.filter(project_id=project_id)
    return qs


class Command(BaseCommand):
    help = 'Run the lifecycle agent steps (triage of Inbox items, readiness of Backlog items).'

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
        parser.add_argument(
            '--step', action='append', choices=STEPS, dest='steps',
            help='Run only this step (repeatable); default: all steps.',
        )

    def handle(self, *args, **options):
        steps = options.get('steps') or STEPS
        for step in STEPS:
            if step in steps:
                getattr(self, f'run_{step}')(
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

    def run_readiness(self, limit, dry_run, project_id):
        enqueued = 0
        for item in select_readiness_candidates(project_id):
            if enqueued >= limit:
                break
            if dry_run:
                self.stdout.write(f'[dry-run] Readiness für Item #{item.pk}: {item.title}')
                enqueued += 1
                continue
            try:
                job, created = enqueue_readiness(item)
            except Exception as exc:  # noqa: BLE001 — one broken item must not stop the run
                logger.warning('Readiness of item #%s not enqueued: %s', item.pk, exc)
                self.stdout.write(self.style.WARNING(
                    f'Item #{item.pk} übersprungen: {exc}'
                ))
                continue
            if created:
                enqueued += 1
                self.stdout.write(f'Readiness-Job #{job.pk} für Item #{item.pk} angelegt')
        verb = 'würden angelegt' if dry_run else 'angelegt'
        self.stdout.write(self.style.SUCCESS(f'readiness: {enqueued} Job(s) {verb}'))
        return enqueued
