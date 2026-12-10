"""Tests for the lifecycle watchdog (#1473)."""
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from core.models import (
    ClaudeQueueJob,
    ClaudeQueueJobKind,
    ClaudeQueueJobStatus,
    CommentVisibility,
    ExternalIssueKind,
    ExternalIssueMapping,
    IssueOpenQuestion,
    Item,
    ItemComment,
    ItemStatus,
    ItemStatusChange,
    ItemType,
    LifecycleFinding,
    OpenQuestionStatus,
    Project,
)
from core.services.daily_report import build_report, render_html, render_text
from core.services.daily_report.report import local_today
from core.services.watchdog import config
from core.services.watchdog.rules import RULES
from core.services.watchdog.service import run_watchdog


class WatchdogBase(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(name='Agira')
        self._gh = 1000

    def make_item(self, status=ItemStatus.INBOX, days=0.0, title='Item'):
        item = Item.objects.create(project=self.project, title=title, type=self.type)
        if status != ItemStatus.INBOX:
            item.status = status
            item.save()
        entered = self.now - timedelta(days=days)
        ItemStatusChange.objects.filter(item=item, to_status=status).update(changed_at=entered)
        Item.objects.filter(pk=item.pk).update(created_at=entered)
        item.refresh_from_db()
        return item

    def make_job(self, item, status=ClaudeQueueJobStatus.DONE, kind=ClaudeQueueJobKind.ISSUE,
                 pr_number=None, pr_state='', finished_days=None):
        return ClaudeQueueJob.objects.create(
            item=item, project=item.project, status=status, kind=kind, pr_number=pr_number, pr_state=pr_state,
            finished_at=None if finished_days is None else self.now - timedelta(days=finished_days),
        )

    def make_pr(self, item, number=7, state='open'):
        self._gh += 1
        return ExternalIssueMapping.objects.create(
            item=item, github_id=self._gh, number=number, kind=ExternalIssueKind.PR, state=state,
            html_url=f'https://github.com/o/r/pull/{number}',
        )

    def hits(self, rule):
        return RULES[rule](self.now)


class RuleTests(WatchdogBase):
    def test_inbox_stale(self):
        old = self.make_item(days=4)
        self.make_item(days=2)
        self.assertEqual([h.item for h in self.hits(config.RULE_INBOX_STALE)], [old])

    def test_clarification_stale(self):
        item = self.make_item(ItemStatus.REVIEW, days=8)
        IssueOpenQuestion.objects.create(issue=item, question='?')
        no_question = self.make_item(ItemStatus.REVIEW, days=8)
        IssueOpenQuestion.objects.create(issue=no_question, question='?', status=OpenQuestionStatus.ANSWERED)
        young = self.make_item(ItemStatus.REVIEW, days=2)
        IssueOpenQuestion.objects.create(issue=young, question='?')
        self.assertEqual([h.item for h in self.hits(config.RULE_CLARIFICATION_STALE)], [item])

    def test_pr_open_stale(self):
        stale = self.make_item(ItemStatus.WORKING, days=10)
        self.make_pr(stale, 7)
        self.make_job(stale, pr_number=7, finished_days=4)
        fresh = self.make_item(ItemStatus.WORKING, days=10)
        self.make_pr(fresh, 8)
        self.make_job(fresh, pr_number=8, finished_days=1)
        merged = self.make_item(ItemStatus.WORKING, days=10)
        self.make_pr(merged, 9, state='merged')
        self.make_job(merged, pr_number=9, finished_days=9)
        self.assertEqual([h.item for h in self.hits(config.RULE_PR_OPEN_STALE)], [stale])

    def test_pr_open_stale_without_job_uses_working_entry(self):
        stale = self.make_item(ItemStatus.WORKING, days=4)
        self.make_pr(stale)
        fresh = self.make_item(ItemStatus.WORKING, days=2)
        self.make_pr(fresh, 8)
        self.assertEqual([h.item for h in self.hits(config.RULE_PR_OPEN_STALE)], [stale])

    def test_testing_without_review(self):
        item = self.make_item(ItemStatus.TESTING, days=15)
        self.make_pr(item, state='merged')
        reviewed = self.make_item(ItemStatus.TESTING, days=15)
        self.make_pr(reviewed, 8, state='merged')
        self.make_job(reviewed, kind=ClaudeQueueJobKind.REVIEW)
        no_pr = self.make_item(ItemStatus.TESTING, days=15)
        young = self.make_item(ItemStatus.TESTING, days=5)
        self.make_pr(young, 9, state='merged')
        self.assertEqual([h.item for h in self.hits(config.RULE_TESTING_WITHOUT_REVIEW)], [item])
        self.assertNotIn(no_pr, [h.item for h in self.hits(config.RULE_TESTING_WITHOUT_REVIEW)])

    def test_working_orphan(self):
        orphan = self.make_item(ItemStatus.WORKING, days=2)
        with_job = self.make_item(ItemStatus.WORKING, days=2)
        self.make_job(with_job, status=ClaudeQueueJobStatus.RUNNING)
        with_pr = self.make_item(ItemStatus.WORKING, days=2)
        self.make_pr(with_pr)
        young = self.make_item(ItemStatus.WORKING, days=0.5)
        self.assertEqual([h.item for h in self.hits(config.RULE_WORKING_ORPHAN)], [orphan])
        self.assertNotIn(young, [h.item for h in self.hits(config.RULE_WORKING_ORPHAN)])

    def test_job_failed_item_working(self):
        failed = self.make_item(ItemStatus.WORKING, days=1)
        self.make_job(failed, status=ClaudeQueueJobStatus.FAILED)
        cancelled = self.make_item(ItemStatus.WORKING, days=1)
        self.make_job(cancelled, status=ClaudeQueueJobStatus.CANCELLED)
        retried = self.make_item(ItemStatus.WORKING, days=1)
        self.make_job(retried, status=ClaudeQueueJobStatus.FAILED)
        self.make_job(retried, status=ClaudeQueueJobStatus.RUNNING)
        other_status = self.make_item(ItemStatus.BACKLOG, days=1)
        self.make_job(other_status, status=ClaudeQueueJobStatus.FAILED)
        self.assertEqual(
            {h.item for h in self.hits(config.RULE_JOB_FAILED_ITEM_WORKING)}, {failed, cancelled},
        )

    def test_pr_state_mismatch(self):
        bad = self.make_item(ItemStatus.WORKING, days=1)
        self.make_pr(bad, 7, state='merged')
        self.make_job(bad, pr_number=7, pr_state='open')
        good = self.make_item(ItemStatus.WORKING, days=1)
        self.make_pr(good, 8, state='merged')
        self.make_job(good, pr_number=8, pr_state='merged')
        self.assertEqual([h.item for h in self.hits(config.RULE_PR_STATE_MISMATCH)], [bad])

    def test_closed_items_are_ignored(self):
        item = self.make_item(days=10)
        item.status = ItemStatus.CLOSED
        item.save()
        self.assertEqual(self.hits(config.RULE_INBOX_STALE), [])


class ServiceTests(WatchdogBase):
    def test_two_runs_create_one_finding_and_one_comment(self):
        item = self.make_item(days=4)
        first = run_watchdog(self.now)
        second = run_watchdog(self.now + timedelta(hours=1))
        self.assertEqual((first.created, second.created, second.refreshed), (1, 0, 1))
        finding = LifecycleFinding.objects.get()
        self.assertEqual(finding.last_seen_at, self.now + timedelta(hours=1))
        self.assertEqual(finding.first_seen_at, self.now)
        comments = ItemComment.objects.filter(item=item)
        self.assertEqual(comments.count(), 1)
        comment = comments.get()
        self.assertEqual(comment.visibility, CommentVisibility.INTERNAL)
        self.assertEqual(comment.kind, 'Note')
        self.assertTrue(comment.subject.startswith('Watchdog: '))
        self.assertIn(finding.recommendation, comment.body)
        self.assertEqual(finding.comment, comment)

    def test_resolved_and_recurring_finding(self):
        item = self.make_item(days=4)
        run_watchdog(self.now)
        item.status = ItemStatus.BACKLOG
        item.save()
        result = run_watchdog(self.now + timedelta(days=1))
        self.assertEqual(result.resolved, 1)
        self.assertIsNotNone(LifecycleFinding.objects.get().resolved_at)
        # Back in the inbox for long enough: new finding, new comment.
        item.status = ItemStatus.INBOX
        item.save()
        ItemStatusChange.objects.filter(item=item, to_status=ItemStatus.INBOX).update(
            changed_at=self.now - timedelta(days=10),
        )
        run_watchdog(self.now + timedelta(days=2))
        self.assertEqual(LifecycleFinding.objects.count(), 2)
        self.assertEqual(LifecycleFinding.objects.filter(resolved_at__isnull=True).count(), 1)
        self.assertEqual(ItemComment.objects.filter(item=item).count(), 2)

    def test_closing_item_resolves_finding(self):
        item = self.make_item(days=4)
        run_watchdog(self.now)
        item.status = ItemStatus.CLOSED
        item.save()
        run_watchdog(self.now)
        self.assertEqual(LifecycleFinding.objects.filter(resolved_at__isnull=True).count(), 0)

    def test_dry_run_writes_nothing(self):
        item = self.make_item(days=4)
        result = run_watchdog(self.now, dry_run=True)
        self.assertEqual(result.created, 1)
        self.assertEqual(LifecycleFinding.objects.count(), 0)
        self.assertEqual(ItemComment.objects.filter(item=item).count(), 0)
        run_watchdog(self.now)
        Item.objects.filter(pk=item.pk).update(status=ItemStatus.BACKLOG)
        run_watchdog(self.now, dry_run=True)
        self.assertIsNone(LifecycleFinding.objects.get().resolved_at)

    def test_project_filter(self):
        other = Project.objects.create(name='Other')
        self.make_item(days=4)
        item2 = Item.objects.create(project=other, title='x', type=self.type)
        ItemStatusChange.objects.filter(item=item2).update(changed_at=self.now - timedelta(days=9))
        run_watchdog(self.now, project_ids=[other.id])
        self.assertEqual(list(LifecycleFinding.objects.values_list('item_id', flat=True)), [item2.id])

    def test_command(self):
        self.make_item(days=4)
        out = StringIO()
        call_command('run_watchdog', '--dry-run', stdout=out)
        self.assertEqual(LifecycleFinding.objects.count(), 0)
        call_command('run_watchdog', '--project-id', str(self.project.id), stdout=out)
        self.assertEqual(LifecycleFinding.objects.count(), 1)


class ReportAndDetailTests(WatchdogBase):
    def test_report_section_only_with_findings(self):
        report = build_report(local_today())
        self.assertEqual(report.watchdog_findings, [])
        self.assertNotIn('Watchdog-Befunde', render_html(report))
        self.assertNotIn('Watchdog-Befunde', render_text(report))

        item = self.make_item(days=4, title='Liegt rum')
        run_watchdog(self.now)
        report = build_report(local_today())
        html, text = render_html(report), render_text(report)
        for output in (html, text):
            self.assertIn('Watchdog-Befunde', output)
            self.assertIn('Liegt rum', output)
            self.assertIn('Bewerten und ins Backlog', output)
            self.assertIn(f'/items/{item.id}', output)
        self.assertEqual(build_report(local_today(), project_ids=[]).watchdog_findings, [])

    def test_item_detail_shows_open_findings(self):
        from core.models import User, UserRole
        user = User.objects.create_user(
            username='u', email='u@example.com', password='x', name='U', role=UserRole.AGENT,
        )
        item = self.make_item(days=4)
        self.client.force_login(user)
        url = f'/items/{item.id}/'
        run_watchdog(self.now)
        response = self.client.get(url)
        self.assertContains(response, 'watchdog-findings')
        LifecycleFinding.objects.update(resolved_at=self.now)
        self.assertNotContains(self.client.get(url), 'watchdog-findings')
