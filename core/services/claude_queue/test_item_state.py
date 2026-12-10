"""Tests for the derived agent state of an item (badge in lists/kanban/detail)."""

from unittest.mock import PropertyMock, patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus as S, Item,
    ItemStatus, ItemType, Project, User,
)
from core.services.claude_queue import item_state as st


class DeriveItemAgentStateTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='P')
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.item = Item.objects.create(
            title='I', description='d', project=self.project, type=self.type)

    def job(self, **kw):
        kw.setdefault('status', S.DONE)
        return ClaudeQueueJob.objects.create(item=self.item, project=self.project, **kw)

    def state(self):
        return st.derive_item_agent_state(Item.objects.get(pk=self.item.pk))

    def assertState(self, key, label):
        s = self.state()
        self.assertIsNotNone(s)
        self.assertEqual((s.key, s.label), (key, label))
        return s

    def test_no_job_no_badge(self):
        self.assertIsNone(self.state())

    def test_queue_lifecycle(self):
        self.job(status=S.QUEUED)
        self.assertState(st.IN_QUEUE, 'In Queue')

    def test_blocked_counts_as_queued(self):
        self.job(status=S.BLOCKED)
        self.assertState(st.IN_QUEUE, 'In Queue')

    def test_running(self):
        self.job(status=S.RUNNING)
        self.assertState(st.RUNNING, 'Läuft')

    def test_waiting_limit(self):
        self.job(status=S.WAITING_LIMIT)
        self.assertState(st.WAITING_LIMIT, 'Wartet auf Kontingent')

    def test_failed_and_cancelled(self):
        self.job(status=S.FAILED)
        self.assertState(st.FAILED, 'Fehlgeschlagen')
        self.job(status=S.CANCELLED)
        self.assertState(st.FAILED, 'Fehlgeschlagen')

    def test_uncertain(self):
        self.job(completion_uncertain=True)
        self.assertState(st.UNCERTAIN, 'Ggf. unvollständig')

    def test_pr_open(self):
        job = self.job(pr_number=3, pr_state='open')
        s = self.assertState(st.PR_OPEN, 'PR offen')
        self.assertEqual(s.job_id, job.pk)

    def test_pr_merged(self):
        self.job(pr_number=3, pr_state='merged')
        self.assertState(st.PR_MERGED, 'PR gemergt')

    def test_done_without_pr_or_closed_pr_has_no_badge(self):
        self.job()
        self.assertIsNone(self.state())
        self.job(pr_number=3, pr_state='closed')
        self.assertIsNone(self.state())

    def test_review_running_and_waiting(self):
        for status in (S.QUEUED, S.RUNNING, S.WAITING_LIMIT):
            ClaudeQueueJob.objects.all().delete()
            self.job(kind=ClaudeQueueJobKind.REVIEW, status=status)
            self.assertState(st.REVIEW_RUNNING, 'Review läuft')

    def test_review_deviation(self):
        self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='deviations')
        self.assertState(st.REVIEW_FINDING, 'Review-Befund')

    def test_review_deviation_with_followup(self):
        followup = Item.objects.create(
            title='F', description='d', project=self.project, type=self.type)
        self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='deviations',
                 review_followup_item=followup)
        self.assertState(st.REVIEW_FINDING, 'Review-Befund')

    def test_review_pass(self):
        self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='pass')
        self.assertState(st.REVIEW_PASS, 'Review bestanden')

    def test_review_pass_with_hints(self):
        self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='pass')
        with patch.object(ClaudeQueueJob, 'review_hint_count',
                          new_callable=PropertyMock, return_value=2):
            self.assertState(st.REVIEW_HINTS, 'Review: Hinweise')

    def test_newest_job_wins_and_state_follows_job(self):
        self.job(status=S.FAILED)
        newest = self.job(status=S.QUEUED)
        self.assertState(st.IN_QUEUE, 'In Queue')
        newest.status = S.RUNNING
        newest.save()
        self.assertState(st.RUNNING, 'Läuft')

    def test_prefetched_state_matches(self):
        self.job(status=S.FAILED)
        self.job(status=S.QUEUED)
        item = Item.objects.prefetch_related(st.prefetch_agent_state()).get(pk=self.item.pk)
        self.assertEqual(len(item.agent_state_jobs), 1)
        self.assertEqual(st.derive_item_agent_state(item).key, st.IN_QUEUE)

    def test_filter_ids(self):
        self.job(status=S.RUNNING)
        self.assertEqual(list(st.item_ids_for_filter(st.FILTER_ACTIVE)), [self.item.pk])
        self.assertEqual(list(st.item_ids_for_filter(st.FILTER_PR_OPEN)), [])
        self.job(pr_number=1, pr_state='open')
        self.assertEqual(list(st.item_ids_for_filter(st.FILTER_ACTIVE)), [])
        self.assertEqual(list(st.item_ids_for_filter(st.FILTER_PR_OPEN)), [self.item.pk])
        self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='deviations')
        self.assertEqual(list(st.item_ids_for_filter(st.FILTER_REVIEW_FINDING)), [self.item.pk])


class ItemAgentBadgeViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u', password='pw', email='u@e.com')
        self.user.name = 'U'
        self.user.active = True
        self.user.role = 'Agent'
        self.user.save()
        self.client.login(username='u', password='pw')
        self.project = Project.objects.create(name='P')
        self.project.members.add(self.user)
        self.type = ItemType.objects.create(key='bug', name='Bug')

    def make_item(self, n, status=ItemStatus.WORKING, job_status=S.QUEUED):
        item = Item.objects.create(
            title=f'Item {n}', description='d', project=self.project,
            type=self.type, status=status)
        if job_status:
            ClaudeQueueJob.objects.create(item=item, project=self.project, status=job_status)
        return item

    def test_badge_in_list_kanban_detail(self):
        item = self.make_item(1)
        for url in (reverse('items-working'), reverse('items-kanban'),
                    reverse('item-detail', args=[item.pk])):
            self.assertContains(self.client.get(url), 'In Queue', msg_prefix=url)

    def test_no_badge_without_job(self):
        self.make_item(1, job_status=None)
        for url in (reverse('items-working'), reverse('items-kanban')):
            self.assertNotContains(self.client.get(url), 'item-agent-state', msg_prefix=url)

    def test_badge_follows_job_state(self):
        item = self.make_item(1)
        job = item.claude_queue_jobs.get()
        job.status = S.RUNNING
        job.save()
        self.assertContains(self.client.get(reverse('items-working')), 'Läuft')

    def test_query_count_independent_of_item_count(self):
        def count(url):
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(url).status_code, 200)
            return len(ctx)

        self.make_item(0)
        urls = [reverse('items-working'), reverse('items-kanban')]
        before = [count(u) for u in urls]
        for n in range(1, 6):
            self.make_item(n)
        self.assertEqual([count(u) for u in urls], before)

    def test_agent_status_filter(self):
        self.make_item(1, job_status=S.RUNNING)
        self.make_item(2, job_status=None)
        r = self.client.get(reverse('items-working') + '?agent_status=active')
        self.assertContains(r, 'Item 1')
        self.assertNotContains(r, 'Item 2')
