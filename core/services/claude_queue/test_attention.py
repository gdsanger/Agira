"""Tests for the read-only attention list of the Agent Queue (for Jeeves)."""

import os
from datetime import timedelta
from unittest.mock import PropertyMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus as S, Item,
    ItemStatus, ItemType, Project,
)
from core.services.claude_queue import attention, board


@override_settings(APP_BASE_URL='https://agira.example.com/')
class AttentionCasesTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='P')
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.item = Item.objects.create(
            title='Fix it', description='d', project=self.project, type=self.type)

    def job(self, **kw):
        kw.setdefault('status', S.DONE)
        kw.setdefault('finished_at', timezone.now())
        return ClaudeQueueJob.objects.create(item=self.item, project=self.project, **kw)

    def ids(self):
        return [c['job_id'] for c in attention.attention_cases()]

    def test_merge_missing_is_listed_with_links(self):
        job = self.job(pr_number=43, pr_state='open',
                       pr_url='https://github.com/o/r/pull/43')
        [case] = attention.attention_cases()
        self.assertEqual(case['job_id'], job.pk)
        self.assertEqual(case['state'], board.MERGE_MISSING)
        self.assertEqual(case['column'], board.MERGE_MISSING)
        self.assertEqual(case['reason'], 'Merge fehlt')
        self.assertEqual(case['pr_url'], 'https://github.com/o/r/pull/43')
        self.assertEqual(case['job_url'],
                         f'https://agira.example.com/claude-queue/{job.pk}/')
        self.assertEqual(case['item']['url'],
                         f'https://agira.example.com/items/{self.item.pk}/')
        self.assertEqual(case['item']['title'], 'Fix it')
        self.assertEqual(case['project']['name'], 'P')

    def test_merged_closed_and_plain_done_are_not_listed(self):
        self.job(pr_number=1, pr_state='merged')
        self.job(pr_number=2, pr_state='closed')
        self.job()
        self.job(status=S.RUNNING, pr_number=3, pr_state='open')
        self.assertEqual(self.ids(), [])

    def test_review_findings_are_listed_until_resolved(self):
        rv = dict(kind=ClaudeQueueJobKind.REVIEW)
        deviation = self.job(review_verdict='deviations', **rv)
        unclear = self.job(review_verdict='unclear', **rv)
        self.job(review_verdict='deviations', review_overridden_at=timezone.now(), **rv)
        self.assertCountEqual(self.ids(), [deviation.pk, unclear.pk])
        reasons = {c['job_id']: c['reason'] for c in attention.attention_cases()}
        self.assertEqual(reasons[deviation.pk], 'Abweichung')
        self.assertEqual(reasons[unclear.pk], 'Unklar / ggf. unvollständig')

        # Closing the item resolves the finding (board logic, not repeated here).
        self.item.status = ItemStatus.CLOSED
        self.item.save()
        self.assertEqual(self.ids(), [])

    def test_uncertain_run_is_listed_until_confirmed(self):
        job = self.job(completion_uncertain=True, pr_number=5, pr_state='open')
        [case] = attention.attention_cases()
        self.assertEqual(case['state'], board.UNCERTAIN)
        self.assertEqual(case['column'], board.TO_CHECK)
        job.completion_confirmed_at = timezone.now()
        job.save()
        [case] = attention.attention_cases()
        self.assertEqual(case['state'], board.MERGE_MISSING)

    def test_pass_with_hints_is_listed_until_acknowledged_and_only_recently(self):
        rv = dict(kind=ClaudeQueueJobKind.REVIEW, review_verdict='pass')
        with patch.object(ClaudeQueueJob, 'review_hint_count', new_callable=PropertyMock,
                          return_value=1):
            recent = self.job(**rv)
            old = self.job(**rv)
            ClaudeQueueJob.objects.filter(pk=old.pk).update(
                created_at=timezone.now() - timedelta(days=30),
                finished_at=timezone.now() - timedelta(days=30))
            self.job(review_hints_acknowledged_at=timezone.now(), **rv)
            [case] = attention.attention_cases()
            self.assertEqual(case['job_id'], recent.pk)
            self.assertEqual(case['reason'], 'Passed mit Hinweisen')
            self.assertEqual(case['hint_count'], 1)

    def test_pass_without_hints_is_not_listed(self):
        with patch.object(ClaudeQueueJob, 'review_hint_count', new_callable=PropertyMock,
                          return_value=0):
            self.job(kind=ClaudeQueueJobKind.REVIEW, review_verdict='pass')
            self.assertEqual(self.ids(), [])


@override_settings(APP_BASE_URL='https://agira.example.com')
class AttentionApiTests(TestCase):
    def setUp(self):
        os.environ['CUSTOMGPT_API_SECRET'] = 'test-secret-123'
        project = Project.objects.create(name='P')
        item = Item.objects.create(title='I', description='d', project=project,
                                   type=ItemType.objects.create(key='bug', name='Bug'))
        self.job = ClaudeQueueJob.objects.create(
            item=item, project=project, status=S.DONE, pr_number=7, pr_state='open')

    def tearDown(self):
        os.environ.pop('CUSTOMGPT_API_SECRET', None)

    def test_requires_secret(self):
        response = self.client.get('/api/customgpt/agent-queue/attention')
        self.assertEqual(response.status_code, 401)

    def test_lists_cases(self):
        response = self.client.get('/api/customgpt/agent-queue/attention',
                                   HTTP_X_API_SECRET='test-secret-123')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c['job_id'] for c in response.json()], [self.job.pk])

    def test_is_read_only(self):
        response = self.client.post('/api/customgpt/agent-queue/attention',
                                    HTTP_X_API_SECRET='test-secret-123')
        self.assertEqual(response.status_code, 405)
