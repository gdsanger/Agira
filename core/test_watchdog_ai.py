"""Tests for the AI watchdog (#1474); the AgentService and RAG are mocked."""
import json
from datetime import timedelta
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from core.models import (
    CommentKind,
    CommentVisibility,
    FindingSource,
    Item,
    ItemStatus,
    ItemType,
    LifecycleFinding,
    Project,
)
from core.services.watchdog.ai_check import parse_findings, run_ai_watchdog

AGENT = 'core.services.watchdog.ai_check.AgentService'
RAG = 'core.services.watchdog.ai_check.build_extended_context'


def answer(*findings):
    return json.dumps({'findings': list(findings)})


def finding(kind='unclear', related=()):
    return {'kind': kind, 'summary': 'Unklar.', 'recommendation': 'Klären.', 'related_items': list(related)}


class AIWatchdogTests(TestCase):
    def setUp(self):
        self.now = timezone.now() + timedelta(hours=1)  # after all rows created in the test
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(name='Agira', ai_watchdog=True)
        self.item = Item.objects.create(project=self.project, title='A', description='x', type=self.type)
        rag = patch(RAG, return_value=MagicMock(all_items=[], to_context_text=lambda: ''))
        rag.start()
        self.addCleanup(rag.stop)

    def run_with(self, *responses, **kwargs):
        with patch(AGENT) as agent:
            agent.return_value.execute_agent.side_effect = list(responses)
            result = run_ai_watchdog(**kwargs)
        return result, agent.return_value.execute_agent

    def test_switch_off_checks_nothing(self):
        Project.objects.update(ai_watchdog=False)
        result, call = self.run_with(now=self.now)
        self.assertEqual(result.checked, 0)
        call.assert_not_called()

    def test_closed_status_not_checked(self):
        Item.objects.filter(pk=self.item.pk).update(status=ItemStatus.CLOSED)
        result, _ = self.run_with(now=self.now)
        self.assertEqual(result.checked, 0)

    def test_one_finding_one_comment_and_no_recheck(self):
        other = Item.objects.create(project=self.project, title='B', type=self.type)
        Item.objects.filter(pk=other.pk).update(ai_watchdog_checked_at=self.now)
        result, _ = self.run_with(answer(finding(related=[other.id])), now=self.now)
        self.assertEqual(result.created, 1)
        f = LifecycleFinding.objects.get()
        self.assertEqual((f.source, f.rule), (FindingSource.AI, 'ai_unclear'))
        c = f.comment
        self.assertEqual(c.visibility, CommentVisibility.INTERNAL)
        self.assertEqual(c.kind, CommentKind.AI_GENERATED)
        self.assertTrue(c.subject.startswith('Watchdog (KI): '))
        self.assertIn(f'#{other.id}', c.body)
        result, call = self.run_with(now=self.now + timedelta(days=30))
        self.assertEqual(result.checked, 0)
        call.assert_not_called()
        self.assertEqual(LifecycleFinding.objects.count(), 1)

    def test_changed_item_rechecked_and_vanished_finding_resolved(self):
        self.run_with(answer(finding()), now=self.now)
        later = self.now + timedelta(days=8)
        Item.objects.get(pk=self.item.pk).save()  # bumps updated_at
        Item.objects.filter(pk=self.item.pk).update(updated_at=self.now + timedelta(days=1))
        result, _ = self.run_with(answer(), now=later)
        self.assertEqual(result.resolved, 1)
        self.assertIsNotNone(LifecycleFinding.objects.get().resolved_at)

    def test_changed_item_not_rechecked_within_seven_days(self):
        self.run_with(answer(), now=self.now)
        Item.objects.filter(pk=self.item.pk).update(updated_at=self.now + timedelta(days=1))
        result, _ = self.run_with(now=self.now + timedelta(days=3))
        self.assertEqual(result.checked, 0)

    def test_repeated_finding_refreshes_without_second_comment(self):
        self.run_with(answer(finding()), now=self.now)
        Item.objects.filter(pk=self.item.pk).update(updated_at=self.now + timedelta(days=1))
        result, _ = self.run_with(answer(finding()), now=self.now + timedelta(days=8))
        self.assertEqual(result.refreshed, 1)
        self.assertEqual(LifecycleFinding.objects.count(), 1)
        self.assertEqual(self.item.comments.count(), 1)

    def test_unreadable_answer_creates_nothing_but_marks_checked(self):
        result, _ = self.run_with('das ist kein JSON', now=self.now)
        self.assertEqual(result.unreadable, 1)
        self.assertFalse(LifecycleFinding.objects.exists())
        self.item.refresh_from_db()
        self.assertEqual(self.item.ai_watchdog_checked_at, self.now)

    def test_checked_at_does_not_touch_updated_at(self):
        before = Item.objects.get(pk=self.item.pk).updated_at
        self.run_with(answer(), now=self.now)
        self.item.refresh_from_db()
        self.assertEqual(self.item.updated_at, before)
        self.assertIsNotNone(self.item.ai_watchdog_checked_at)

    def test_oldest_check_first_and_limit(self):
        second = Item.objects.create(project=self.project, title='B', type=self.type)
        Item.objects.filter(pk=self.item.pk).update(ai_watchdog_checked_at=self.now - timedelta(days=20), updated_at=self.now)
        Item.objects.filter(pk=second.pk).update(ai_watchdog_checked_at=self.now - timedelta(days=30), updated_at=self.now)
        result, call = self.run_with(answer(), now=self.now, limit=1)
        self.assertEqual(result.checked, 1)
        self.assertIn(f'#{second.id}', call.call_args.kwargs['input_text'])

    def test_agent_error_is_retried_next_run(self):
        result, _ = self.run_with(RuntimeError('boom'), now=self.now)
        self.assertEqual(result.checked, 0)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.ai_watchdog_checked_at)

    def test_parse_findings(self):
        self.assertIsNone(parse_findings('nope'))
        self.assertIsNone(parse_findings('{"x": 1}'))
        self.assertEqual(parse_findings('```json\n{"findings": []}\n```'), [])
        parsed = parse_findings(answer(finding(), finding(), {'kind': 'bogus', 'summary': 's'}))
        self.assertEqual([p['kind'] for p in parsed], ['unclear'])

    def test_command_ai(self):
        out = StringIO()
        with patch(AGENT) as agent:
            agent.return_value.execute_agent.return_value = answer(finding('duplicate_suspect'))
            call_command('run_watchdog', '--ai', '--limit', '5', stdout=out)
        self.assertIn('1 geprüft', out.getvalue())
        self.assertEqual(LifecycleFinding.objects.get().rule, 'ai_duplicate_suspect')
