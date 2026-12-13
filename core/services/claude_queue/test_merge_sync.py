"""Tests for recording PR merges from GitHub's answer (UI button and Jeeves)."""

import os
from unittest import mock

from django.test import TestCase

from core.models import ClaudeQueueJob, ClaudeQueueJobStatus as S, Item, ItemType, Project
from core.services.claude_queue import merge_sync
from core.services.integrations.errors import IntegrationAuthError

APPLY = 'core.services.github.service.GitHubService.apply_pr_state_from_github'


class MergeSyncBase(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='P', github_owner='o', github_repo='r')
        self.item = Item.objects.create(title='I', description='d', project=self.project,
                                        type=ItemType.objects.create(key='bug', name='Bug'))

    def job(self, **kw):
        kw.setdefault('status', S.DONE)
        return ClaudeQueueJob.objects.create(item=self.item, project=self.project, **kw)


class RecordMergeTests(MergeSyncBase):
    def test_records_only_a_merge_github_confirms(self):
        job = self.job(pr_number=43, pr_state='open')
        with mock.patch(APPLY, return_value={'matched': True, 'new_state': 'merged'}) as apply:
            answer = merge_sync.record_merge(job)
        apply.assert_called_once_with(job.item, 43)
        self.assertTrue(answer['recorded'])
        self.assertEqual(answer['outcome'], 'recorded')

    def test_refuses_unmerged_unmapped_and_missing_pr(self):
        job = self.job(pr_number=43, pr_state='open')
        with mock.patch(APPLY, return_value={'matched': True, 'new_state': 'open'}):
            self.assertEqual(merge_sync.record_merge(job)['outcome'], 'not_merged')
        with mock.patch(APPLY, return_value={'matched': False}):
            self.assertEqual(merge_sync.record_merge(job)['outcome'], 'no_mapping')
        self.assertEqual(merge_sync.record_merge(self.job())['outcome'], 'no_pr')

    def test_github_error_has_a_fixed_text(self):
        job = self.job(pr_number=43, pr_state='open')
        with mock.patch(APPLY, side_effect=IntegrationAuthError('secret-detail')):
            answer = merge_sync.record_merge(job)
        self.assertEqual(answer['outcome'], 'github_error')
        self.assertNotIn('secret-detail', answer['message'])


class CheckMergesTests(MergeSyncBase):
    def test_reports_github_state_for_merge_missing_jobs_only(self):
        merged = self.job(pr_number=43, pr_state='open')
        still_open = self.job(pr_number=44, pr_state='open')
        self.job(pr_number=45, pr_state='merged')  # already recorded
        prs = {43: {'state': 'closed', 'merged': True}, 44: {'state': 'open', 'merged': False}}
        client = mock.Mock()
        client.get_pr.side_effect = lambda owner, repo, number: prs[number]
        with mock.patch('core.services.github.service.GitHubService._get_client',
                        return_value=client):
            answers = {a['job_id']: a for a in merge_sync.check_merges()}
        self.assertEqual(set(answers), {merged.pk, still_open.pk})
        self.assertEqual(answers[merged.pk]['github_state'], 'merged')
        self.assertEqual(answers[still_open.pk]['github_state'], 'open')
        # Read-only: nothing changed.
        merged.refresh_from_db()
        self.assertEqual(merged.pr_state, 'open')

    def test_one_failure_does_not_stop_the_others(self):
        self.job(pr_number=43, pr_state='open')
        with mock.patch('core.services.github.service.GitHubService._get_client',
                        side_effect=IntegrationAuthError('x')):
            [answer] = merge_sync.check_merges()
        self.assertIsNone(answer['github_state'])
        self.assertIn('verweigert', answer['error'])


class MergeApiTests(MergeSyncBase):
    def setUp(self):
        super().setUp()
        os.environ['CUSTOMGPT_API_SECRET'] = 'test-secret-123'
        self.headers = {'HTTP_X_API_SECRET': 'test-secret-123'}

    def tearDown(self):
        os.environ.pop('CUSTOMGPT_API_SECRET', None)

    def test_record_merge_endpoint(self):
        job = self.job(pr_number=43, pr_state='open')
        url = f'/api/customgpt/agent-queue/jobs/{job.pk}/record-merge'
        self.assertEqual(self.client.post(url).status_code, 401)
        self.assertEqual(self.client.get(url, **self.headers).status_code, 405)
        with mock.patch(APPLY, return_value={'matched': True, 'new_state': 'open'}):
            self.assertEqual(self.client.post(url, **self.headers).status_code, 409)
        with mock.patch(APPLY, return_value={'matched': True, 'new_state': 'merged'}):
            response = self.client.post(url, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['recorded'])
        missing = self.client.post('/api/customgpt/agent-queue/jobs/99999/record-merge',
                                   **self.headers)
        self.assertEqual(missing.status_code, 404)

    def test_merge_check_endpoint_is_get_only(self):
        url = '/api/customgpt/agent-queue/merge-check'
        self.assertEqual(self.client.post(url, **self.headers).status_code, 405)
        self.assertEqual(self.client.get(url, **self.headers).json(), [])
