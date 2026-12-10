from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus, ExternalIssueKind,
    ExternalIssueMapping, Item, ItemStatus, ItemStatusChange, ItemType, Project,
)


class RunLifecycleAgentsTriageTests(TestCase):
    def setUp(self):
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(
            name='P', github_owner='acme', github_repo='repo-a', auto_triage=True,
        )

    def _item(self, project=None, **kw):
        kw.setdefault('status', ItemStatus.INBOX)
        return Item.objects.create(
            project=project or self.project, title='Item', type=self.type, **kw,
        )

    def _run(self, *args):
        out = StringIO()
        call_command('run_lifecycle_agents', *args, stdout=out)
        return out.getvalue()

    def _triage_item_ids(self):
        return set(ClaudeQueueJob.objects.filter(
            kind=ClaudeQueueJobKind.TRIAGE).values_list('item_id', flat=True))

    def test_enqueues_unassessed_inbox_items(self):
        a, b = self._item(), self._item()
        self._run()
        self.assertEqual(self._triage_item_ids(), {a.pk, b.pk})

    def test_second_run_creates_no_duplicates(self):
        self._item()
        self._run()
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 1)

    def test_limit_and_oldest_first(self):
        items = [self._item() for _ in range(4)]
        for i, item in enumerate(items):
            Item.objects.filter(pk=item.pk).update(
                created_at=timezone.now() - timedelta(days=10 - i))
        # Reverse the id order of the creation dates: the oldest is the last one.
        Item.objects.filter(pk=items[3].pk).update(
            created_at=timezone.now() - timedelta(days=30))
        self._run('--limit', '2')
        self.assertEqual(self._triage_item_ids(), {items[3].pk, items[0].pk})

    def test_default_limit_is_five(self):
        for _ in range(7):
            self._item()
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 5)

    def test_auto_triage_off_is_never_assessed(self):
        off = Project.objects.create(name='Off', github_owner='a', github_repo='b')
        self._item(project=off)
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)

    def test_skips_wrong_status_assessed_and_repo_less(self):
        self._item(status=ItemStatus.BACKLOG)
        self._item(qualified_at=timezone.now())
        no_repo = Project.objects.create(name='NoRepo', auto_triage=True)
        self._item(project=no_repo)
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)

    def test_skips_items_with_any_active_job(self):
        item = self._item()
        ClaudeQueueJob.objects.create(
            item=item, project=self.project, kind=ClaudeQueueJobKind.ISSUE,
            status=ClaudeQueueJobStatus.RUNNING,
        )
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 1)

    def test_finished_job_does_not_block(self):
        item = self._item()
        ClaudeQueueJob.objects.create(
            item=item, project=self.project, kind=ClaudeQueueJobKind.TRIAGE,
            status=ClaudeQueueJobStatus.FAILED,
        )
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.filter(status=ClaudeQueueJobStatus.QUEUED).count(), 1)

    def test_dry_run_creates_nothing(self):
        item = self._item()
        out = self._run('--dry-run')
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)
        self.assertIn(f'#{item.pk}', out)

    def test_project_filter(self):
        other = Project.objects.create(
            name='O', github_owner='a', github_repo='o', auto_triage=True)
        mine, theirs = self._item(), self._item(project=other)
        self._run('--project-id', str(other.pk))
        self.assertEqual(self._triage_item_ids(), {theirs.pk})
        self.assertNotIn(mine.pk, self._triage_item_ids())


class RunLifecycleAgentsReadinessTests(TestCase):
    def setUp(self):
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(
            name='P', github_owner='acme', github_repo='repo-a', auto_readiness=True,
        )

    def _item(self, project=None, **kw):
        kw.setdefault('status', ItemStatus.BACKLOG)
        return Item.objects.create(
            project=project or self.project, title='Item', type=self.type, **kw,
        )

    def _run(self, *args):
        out = StringIO()
        call_command('run_lifecycle_agents', *args, stdout=out)
        return out.getvalue()

    def _readiness_item_ids(self):
        return set(ClaudeQueueJob.objects.filter(
            kind=ClaudeQueueJobKind.READINESS).values_list('item_id', flat=True))

    def test_enqueues_unchecked_backlog_items(self):
        a, b = self._item(), self._item()
        self._run()
        self.assertEqual(self._readiness_item_ids(), {a.pk, b.pk})

    def test_auto_readiness_off_is_never_enqueued(self):
        off = Project.objects.create(name='Off', github_owner='a', github_repo='b')
        self._item(project=off)
        self._run()
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)

    def test_skips_other_status_repo_less_checked_open_pr_and_active_job(self):
        self._item(status=ItemStatus.INBOX)
        no_repo = Project.objects.create(name='NoRepo', auto_readiness=True)
        self._item(project=no_repo)
        self._item(readiness_checked_at=timezone.now() + timedelta(minutes=5))
        with_pr = self._item()
        ExternalIssueMapping.objects.create(
            item=with_pr, github_id=1, number=3, kind=ExternalIssueKind.PR,
            state='open', html_url='https://example.com/pr/3',
        )
        busy = self._item()
        ClaudeQueueJob.objects.create(
            item=busy, project=self.project, kind=ClaudeQueueJobKind.ISSUE,
            status=ClaudeQueueJobStatus.RUNNING,
        )
        self._run()
        self.assertEqual(self._readiness_item_ids(), set())

    def test_merged_pr_does_not_block(self):
        item = self._item()
        ExternalIssueMapping.objects.create(
            item=item, github_id=2, number=4, kind=ExternalIssueKind.PR,
            state='closed', html_url='https://example.com/pr/4',
        )
        self._run()
        self.assertEqual(self._readiness_item_ids(), {item.pk})

    def test_item_returning_to_backlog_is_checked_again(self):
        item = self._item()
        checked = timezone.now()
        Item.objects.filter(pk=item.pk).update(readiness_checked_at=checked)
        self._run()
        self.assertEqual(self._readiness_item_ids(), set())

        ItemStatusChange.objects.create(
            item=item, from_status=ItemStatus.REVIEW, to_status=ItemStatus.BACKLOG,
            changed_at=checked + timedelta(hours=1),
        )
        self._run()
        self.assertEqual(self._readiness_item_ids(), {item.pk})

    def test_limit_and_oldest_first(self):
        items = [self._item() for _ in range(3)]
        for i, item in enumerate(items):
            Item.objects.filter(pk=item.pk).update(
                created_at=timezone.now() - timedelta(days=10 - i))
        Item.objects.filter(pk=items[2].pk).update(
            created_at=timezone.now() - timedelta(days=30))
        self._run('--limit', '2')
        self.assertEqual(self._readiness_item_ids(), {items[2].pk, items[0].pk})

    def test_dry_run_creates_nothing(self):
        item = self._item()
        out = self._run('--dry-run')
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)
        self.assertIn(f'#{item.pk}', out)

    def test_project_filter(self):
        other = Project.objects.create(
            name='O', github_owner='a', github_repo='o', auto_readiness=True)
        self._item()
        theirs = self._item(project=other)
        self._run('--project-id', str(other.pk))
        self.assertEqual(self._readiness_item_ids(), {theirs.pk})

    def test_no_step_runs_all_and_step_selects_one(self):
        self.project.auto_triage = True
        self.project.save()
        inbox = self._item(status=ItemStatus.INBOX)
        backlog = self._item()
        self._run('--step', 'readiness')
        self.assertEqual(ClaudeQueueJob.objects.count(), 1)
        self.assertEqual(self._readiness_item_ids(), {backlog.pk})
        ClaudeQueueJob.objects.all().delete()
        self._run()
        self.assertEqual(self._readiness_item_ids(), {backlog.pk})
        self.assertTrue(ClaudeQueueJob.objects.filter(
            kind=ClaudeQueueJobKind.TRIAGE, item=inbox).exists())
