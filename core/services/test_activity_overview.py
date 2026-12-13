"""Tests for the compact read-only overview lists (items, active queue jobs) for Jeeves."""

import os
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobStatus as S, Item, ItemStatus, ItemStatusChange,
    ItemType, Project,
)
from core.services import activity_overview as overview


@override_settings(APP_BASE_URL='https://agira.example.com/')
class OverviewTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='Jeeves')
        self.type = ItemType.objects.create(key='feature', name='Feature')

    def item(self, title, status=ItemStatus.BACKLOG):
        return Item.objects.create(
            title=title, description='long text', project=self.project, type=self.type,
            status=status)

    def test_open_items_are_compact_and_exclude_closed(self):
        working = self.item('Kachel', ItemStatus.WORKING)
        self.item('Done', ItemStatus.CLOSED)
        page = overview.open_items()
        self.assertEqual(page['total'], 1)
        self.assertFalse(page['truncated'])
        [entry] = page['items']
        self.assertEqual(entry['id'], working.pk)
        self.assertEqual(entry['status'], 'Working')
        self.assertEqual(entry['status_name'], 'Working')
        self.assertEqual(entry['project'], {'id': self.project.pk, 'name': 'Jeeves'})
        self.assertEqual(entry['type'], {'key': 'feature', 'name': 'Feature'})
        self.assertEqual(entry['url'], f'https://agira.example.com/items/{working.pk}/')
        self.assertNotIn('description', entry)

    def test_open_items_limit_marks_truncated(self):
        for n in range(3):
            self.item(f'I{n}')
        page = overview.open_items(limit=2)
        self.assertEqual(len(page['items']), 2)
        self.assertEqual(page['total'], 3)
        self.assertTrue(page['truncated'])

    def test_recently_closed_uses_status_changes_within_window(self):
        recent = self.item('Recent')
        recent.status = ItemStatus.CLOSED
        recent.save()
        old = self.item('Old', ItemStatus.CLOSED)
        ItemStatusChange.objects.filter(item=old).update(
            changed_at=timezone.now() - timedelta(days=10))
        reopened = self.item('Reopened')
        reopened.status = ItemStatus.CLOSED
        reopened.save()
        reopened.status = ItemStatus.WORKING
        reopened.save()
        page = overview.recently_closed_items(days=7)
        self.assertEqual([e['id'] for e in page['items']], [recent.pk])
        self.assertIsNotNone(page['items'][0]['closed_at'])

    def test_active_queue_jobs_running_first(self):
        item = self.item('Run me', ItemStatus.WORKING)
        queued = ClaudeQueueJob.objects.create(item=item, project=self.project, status=S.QUEUED)
        running = ClaudeQueueJob.objects.create(
            item=item, project=self.project, status=S.RUNNING, started_at=timezone.now())
        waiting = ClaudeQueueJob.objects.create(
            item=item, project=self.project, status=S.WAITING_LIMIT)
        ClaudeQueueJob.objects.create(item=item, project=self.project, status=S.DONE)
        ClaudeQueueJob.objects.create(item=item, project=self.project, status=S.FAILED)
        jobs = overview.active_queue_jobs()
        self.assertEqual([j['job_id'] for j in jobs], [running.pk, waiting.pk, queued.pk])
        self.assertEqual(jobs[0]['column'], 'running')
        self.assertEqual(jobs[2]['column'], 'queued')
        self.assertEqual(jobs[0]['job_url'],
                         f'https://agira.example.com/claude-queue/{running.pk}/')
        self.assertEqual(jobs[0]['item']['title'], 'Run me')
        self.assertFalse(jobs[0]['long_running'])

    def test_clamp(self):
        self.assertEqual(overview.clamp(None, 7, 90), 7)
        self.assertEqual(overview.clamp('x', 7, 90), 7)
        self.assertEqual(overview.clamp('0', 7, 90), 7)
        self.assertEqual(overview.clamp('500', 7, 90), 90)
        self.assertEqual(overview.clamp('3', 7, 90), 3)


@override_settings(APP_BASE_URL='https://agira.example.com')
class OverviewApiTests(TestCase):
    H = {'HTTP_X_API_SECRET': 'test-secret-123'}

    def setUp(self):
        os.environ['CUSTOMGPT_API_SECRET'] = 'test-secret-123'
        project = Project.objects.create(name='P')
        self.item = Item.objects.create(
            title='I', description='d', project=project,
            type=ItemType.objects.create(key='bug', name='Bug'))
        self.job = ClaudeQueueJob.objects.create(
            item=self.item, project=project, status=S.QUEUED)

    def tearDown(self):
        os.environ.pop('CUSTOMGPT_API_SECRET', None)

    def test_requires_secret(self):
        self.assertEqual(self.client.get('/api/customgpt/items/overview').status_code, 401)
        self.assertEqual(self.client.get('/api/customgpt/agent-queue/active').status_code, 401)

    def test_items_overview_open_and_closed(self):
        response = self.client.get('/api/customgpt/items/overview', **self.H)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([e['id'] for e in response.json()['items']], [self.item.pk])
        response = self.client.get('/api/customgpt/items/overview?state=closed&days=7', **self.H)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'], [])

    def test_items_overview_rejects_unknown_state(self):
        response = self.client.get('/api/customgpt/items/overview?state=all', **self.H)
        self.assertEqual(response.status_code, 400)

    def test_active_jobs(self):
        response = self.client.get('/api/customgpt/agent-queue/active', **self.H)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([j['job_id'] for j in response.json()], [self.job.pk])

    def test_is_read_only(self):
        for url in ('/api/customgpt/items/overview', '/api/customgpt/agent-queue/active'):
            self.assertEqual(self.client.post(url, **self.H).status_code, 405)
