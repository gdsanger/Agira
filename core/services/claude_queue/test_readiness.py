import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus, CommentKind,
    CommentVisibility, ExternalIssueKind, ExternalIssueMapping, IssueOpenQuestion,
    Item, ItemComment, ItemStatus, ItemType, OpenQuestionSource, OpenQuestionStatus,
    Project, User,
)
from core.services.claude_queue.credentials import MissingClaudeCredential
from core.services.claude_queue.enqueue import enqueue_item_for_claude, enqueue_readiness
from core.services.claude_queue.readiness import (
    MARKER_TEMPLATE, apply_readiness_result, build_readiness_prompt,
    parse_readiness_verdict,
)


def _answer(**over):
    data = {
        'result': 'ready', 'summary': 'Umsetzbar.', 'questions': [],
        'affected_files': ['core/models.py'],
    }
    data.update(over)
    return json.dumps(data)


class ParseReadinessVerdictTests(TestCase):
    def test_valid_answer(self):
        v = parse_readiness_verdict(_answer())
        self.assertEqual(v.result, 'ready')
        self.assertEqual(v.affected_files, ['core/models.py'])
        self.assertFalse(v.is_unclear)

    def test_fenced_and_surrounded_by_text(self):
        raw = 'Ergebnis:\n```json\n' + _answer(result='questions', questions=['A?']) + '\n```'
        self.assertEqual(parse_readiness_verdict(raw).result, 'questions')

    def test_questions_kept_only_for_questions_result(self):
        self.assertEqual(
            parse_readiness_verdict(_answer(result='questions', questions=[' A? '])).questions,
            ['A?'],
        )
        self.assertEqual(parse_readiness_verdict(_answer(questions=['A?'])).questions, [])

    def test_unreadable_answers_are_unclear(self):
        for raw in (None, '', 'kein json', '{"result": "ready"', _answer(result='solved'),
                    _answer(summary=''), _answer(result='questions', questions=[]),
                    _answer(questions='nope'), _answer(affected_files=[1])):
            v = parse_readiness_verdict(raw)
            self.assertTrue(v.is_unclear, raw)
            self.assertTrue(v.error)

    def test_agent_cannot_answer_unclear(self):
        self.assertTrue(parse_readiness_verdict(_answer(result='unclear')).is_unclear)


class ReadinessBase(TestCase):
    def setUp(self):
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(
            name='P', github_owner='acme', github_repo='repo-a', auto_readiness=True,
        )
        self.item = self._item()

    def _item(self, **kw):
        kw.setdefault('status', ItemStatus.BACKLOG)
        return Item.objects.create(
            project=self.project, title='Neu', type=self.type, description='Mach X', **kw,
        )

    def _job(self, raw, item=None, **kw):
        return ClaudeQueueJob.objects.create(
            item=item or self.item, project=self.project, kind=ClaudeQueueJobKind.READINESS,
            status=ClaudeQueueJobStatus.RUNNING, assessment_report=raw, **kw,
        )

    def _enable_auto(self):
        self.project.auto_implement_ready = True
        self.project.save()


class ApplyReadinessResultTests(ReadinessBase):
    def test_ready_sets_marker_and_comment_only(self):
        result = apply_readiness_result(self._job(_answer()))

        self.item.refresh_from_db()
        self.assertEqual(result.outcome, 'ready')
        self.assertEqual(self.item.status, ItemStatus.BACKLOG)
        self.assertIsNotNone(self.item.readiness_checked_at)
        self.assertEqual(self.item.readiness_result, 'ready')
        comment = ItemComment.objects.get(item=self.item)
        self.assertEqual(comment.visibility, CommentVisibility.INTERNAL)
        self.assertEqual(comment.kind, CommentKind.AI_GENERATED)
        self.assertIn('Umsetzbar.', comment.body)
        self.assertIn('core/models.py', comment.body)
        self.assertFalse(ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).exists())

    def test_questions_create_open_questions_and_move_to_review(self):
        job = self._job(_answer(result='questions', questions=['Wer?', 'Wann?']))
        result = apply_readiness_result(job)

        self.item.refresh_from_db()
        self.assertEqual(result.outcome, 'questions')
        self.assertEqual(self.item.status, ItemStatus.REVIEW)
        self.assertEqual(self.item.readiness_result, 'questions')
        questions = IssueOpenQuestion.objects.filter(issue=self.item).order_by('id')
        self.assertEqual([q.question for q in questions], ['Wer?', 'Wann?'])
        self.assertTrue(all(q.source == OpenQuestionSource.AI_AGENT for q in questions))
        self.assertTrue(all(q.status == OpenQuestionStatus.OPEN for q in questions))
        self.assertIn('Wer?', ItemComment.objects.get(item=self.item).body)

    def test_questions_do_not_override_a_moved_item(self):
        self.item.status = ItemStatus.WORKING
        self.item.save()
        apply_readiness_result(self._job(_answer(result='questions', questions=['Wer?'])))
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_questions_never_enqueue_even_with_auto_implement(self):
        self._enable_auto()
        apply_readiness_result(self._job(_answer(result='questions', questions=['Wer?'])))
        self.assertFalse(ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).exists())

    def test_unclear_sets_marker_and_flags_job(self):
        self._enable_auto()
        job = self._job('Murks')
        result = apply_readiness_result(job)

        self.item.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(result.outcome, 'unclear')
        self.assertIsNotNone(self.item.readiness_checked_at)
        self.assertEqual(self.item.readiness_result, 'unclear')
        self.assertEqual(self.item.status, ItemStatus.BACKLOG)
        self.assertTrue(job.completion_uncertain)
        self.assertIn('nicht lesbar', job.completion_uncertain_reason)
        self.assertFalse(ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).exists())

    def test_apply_is_idempotent(self):
        self._enable_auto()
        job = self._job(_answer())
        apply_readiness_result(job)
        again = apply_readiness_result(job)

        self.assertEqual(again.outcome, 'already_applied')
        self.assertEqual(ItemComment.objects.filter(item=self.item).count(), 1)
        self.assertEqual(
            ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).count(), 1)
        self.assertTrue(ItemComment.objects.get(item=self.item).body.startswith(
            MARKER_TEMPLATE.format(job_id=job.pk)))


class AutoImplementTests(ReadinessBase):
    def setUp(self):
        super().setUp()
        self._enable_auto()

    def test_ready_with_auto_implement_enqueues_and_sets_working(self):
        result = apply_readiness_result(self._job(_answer()))

        self.item.refresh_from_db()
        impl = ClaudeQueueJob.objects.get(kind=ClaudeQueueJobKind.ISSUE)
        self.assertEqual(result.enqueued_job, impl)
        self.assertEqual(impl.item, self.item)
        self.assertEqual(self.item.status, ItemStatus.WORKING)
        self.assertIn(f'#{impl.pk}', ItemComment.objects.get(item=self.item).body)

    def test_ready_without_auto_implement_does_not_enqueue(self):
        self.project.auto_implement_ready = False
        self.project.save()
        apply_readiness_result(self._job(_answer()))
        self.assertFalse(ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).exists())

    def test_open_pr_blocks_enqueue(self):
        ExternalIssueMapping.objects.create(
            item=self.item, github_id=1, number=7, kind=ExternalIssueKind.PR,
            state='open', html_url='https://example.com/pr/7',
        )
        apply_readiness_result(self._job(_answer()))
        self.assertFalse(ClaudeQueueJob.objects.filter(kind=ClaudeQueueJobKind.ISSUE).exists())

    def test_epic_is_enqueued_as_epic_node(self):
        self._item(parent=self.item)
        apply_readiness_result(self._job(_answer()))
        job = ClaudeQueueJob.objects.get(item=self.item, kind=ClaudeQueueJobKind.EPIC)
        self.assertEqual(job.item, self.item)

    def test_sub_issue_is_checked_but_never_enqueued(self):
        epic = self.item
        sub = self._item(parent=epic)
        apply_readiness_result(self._job(_answer(), item=sub))

        sub.refresh_from_db()
        self.assertEqual(sub.readiness_result, 'ready')
        self.assertEqual(sub.status, ItemStatus.BACKLOG)
        self.assertFalse(ClaudeQueueJob.objects.exclude(
            kind=ClaudeQueueJobKind.READINESS).exists())

    def test_enqueue_failure_is_noted_not_raised(self):
        with patch('core.services.claude_queue.enqueue.enqueue_item_for_claude',
                   side_effect=MissingClaudeCredential('kein Credential')):
            result = apply_readiness_result(self._job(_answer()))

        self.item.refresh_from_db()
        self.assertEqual(result.outcome, 'ready')
        self.assertEqual(result.enqueue_error, 'kein Credential')
        self.assertEqual(self.item.status, ItemStatus.BACKLOG)
        self.assertEqual(self.item.readiness_result, 'ready')
        self.assertIn('kein Credential', ItemComment.objects.get(item=self.item).body)


class BuildReadinessPromptTests(ReadinessBase):
    def test_prompt_contains_all_inputs_and_rules(self):
        self.item.description = 'Mach X\n\n<!-- claude-queue:git-workflow-hint -->\n---\nHINT'
        self.item.solution_description = 'So wird es gelöst'
        self.item.save()
        IssueOpenQuestion.objects.create(issue=self.item, question='Offene Frage?')
        IssueOpenQuestion.objects.create(
            issue=self.item, question='Geklärt?', status=OpenQuestionStatus.ANSWERED,
            answer_text='Ja.',
        )
        prompt = build_readiness_prompt(self.item)

        for text in ('Neu', 'Mach X', 'So wird es gelöst', 'Offene Frage?', 'Geklärt?',
                     'Ja.', 'Nur lesen', 'tatsächlich blockieren', 'affected_files'):
            self.assertIn(text, prompt)
        self.assertNotIn('HINT', prompt)


class EnqueueReadinessTests(ReadinessBase):
    def test_creates_job_without_touching_item(self):
        before = self.item.description
        job, created = enqueue_readiness(self.item)

        self.item.refresh_from_db()
        self.assertTrue(created)
        self.assertEqual(job.kind, ClaudeQueueJobKind.READINESS)
        self.assertEqual(job.provider, 'claude')
        self.assertEqual(job.status, ClaudeQueueJobStatus.QUEUED)
        self.assertEqual(self.item.status, ItemStatus.BACKLOG)
        self.assertEqual(self.item.description, before)

    def test_no_duplicate_for_active_job(self):
        first, _ = enqueue_readiness(self.item)
        second, created = enqueue_readiness(self.item)
        self.assertFalse(created)
        self.assertEqual(first.pk, second.pk)

    @override_settings(CLAUDE_REQUIRE_USER_CREDENTIALS=True)
    def test_missing_credential_raises_before_creating(self):
        user = User.objects.create_user(
            username='nocred', password='pw12345', email='nocred@example.com', name='No Cred',
        )
        with self.assertRaises(MissingClaudeCredential):
            enqueue_readiness(self.item, actor=user)
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)

    def test_active_readiness_job_does_not_block_implementation_enqueue(self):
        enqueue_readiness(self.item)
        job, created = enqueue_item_for_claude(self.item)
        self.assertTrue(created)
        self.assertEqual(job.kind, ClaudeQueueJobKind.ISSUE)
