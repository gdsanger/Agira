import json
from unittest.mock import patch

from django.test import TestCase, override_settings

from core.models import (
    ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus, CommentKind,
    CommentVisibility, IssueOpenQuestion, Item, ItemComment, ItemStatus,
    ItemType, OpenQuestionSource, OpenQuestionStatus, Project, User,
)
from core.services.claude_queue.credentials import MissingClaudeCredential
from core.services.claude_queue.enqueue import enqueue_item_for_claude, enqueue_triage
from core.services.claude_queue.triage import (
    MARKER_TEMPLATE, apply_triage_result, build_triage_prompt, parse_triage_verdict,
)


def _answer(**over):
    data = {
        'result': 'ready', 'summary': 'Reicht.', 'questions': [], 'references': [],
    }
    data.update(over)
    return json.dumps(data)


class ParseTriageVerdictTests(TestCase):
    def test_valid_answer(self):
        v = parse_triage_verdict(_answer(references=['#5', 'core/x.py']))
        self.assertEqual(v.result, 'ready')
        self.assertEqual(v.references, ['#5', 'core/x.py'])
        self.assertFalse(v.is_unclear)

    def test_fenced_and_surrounded_by_text(self):
        raw = 'Hier mein Ergebnis:\n```json\n' + _answer(result='duplicate') + '\n```\nFertig.'
        self.assertEqual(parse_triage_verdict(raw).result, 'duplicate')

    def test_last_valid_candidate_wins(self):
        raw = _answer(result='solved') + '\n' + _answer(result='not_sensible')
        self.assertEqual(parse_triage_verdict(raw).result, 'not_sensible')

    def test_questions_are_kept_only_for_questions_result(self):
        self.assertEqual(
            parse_triage_verdict(_answer(result='questions', questions=['A?', ' B? '])).questions,
            ['A?', 'B?'],
        )
        self.assertEqual(parse_triage_verdict(_answer(questions=['A?'])).questions, [])

    def test_unreadable_answers_are_unclear(self):
        for raw in (None, '', '   ', 'kein json', '{"result": "ready"', '[1, 2]',
                    _answer(result='maybe'), _answer(summary=''),
                    _answer(result='questions', questions=[]),
                    _answer(questions='nope'), _answer(references=[1])):
            v = parse_triage_verdict(raw)
            self.assertTrue(v.is_unclear, raw)
            self.assertTrue(v.error)

    def test_agent_cannot_answer_unclear(self):
        self.assertTrue(parse_triage_verdict(_answer(result='unclear')).is_unclear)


class TriageBase(TestCase):
    def setUp(self):
        self.type = ItemType.objects.create(key='bug', name='Bug')
        self.project = Project.objects.create(
            name='P', github_owner='acme', github_repo='repo-a', auto_triage=True,
        )
        self.item = Item.objects.create(
            project=self.project, title='Neu', type=self.type, description='Mach X',
            status=ItemStatus.INBOX,
        )

    def _job(self, raw, **kw):
        return ClaudeQueueJob.objects.create(
            item=self.item, project=self.project, kind=ClaudeQueueJobKind.TRIAGE,
            status=ClaudeQueueJobStatus.RUNNING, assessment_report=raw, **kw,
        )


class ApplyTriageResultTests(TriageBase):
    def test_ready_marks_item_and_keeps_inbox(self):
        job = self._job(_answer())
        result = apply_triage_result(job)

        self.item.refresh_from_db()
        self.assertEqual(result.outcome, 'ready')
        self.assertEqual(self.item.status, ItemStatus.INBOX)
        self.assertIsNotNone(self.item.qualified_at)
        self.assertEqual(self.item.qualification_result, 'ready')
        self.assertEqual(self.item.qualification_summary, 'Reicht.')
        comment = ItemComment.objects.get(item=self.item)
        self.assertEqual(comment.visibility, CommentVisibility.INTERNAL)
        self.assertEqual(comment.kind, CommentKind.AI_GENERATED)
        self.assertTrue(comment.body.startswith(MARKER_TEMPLATE.format(job_id=job.pk)))

    def test_questions_create_open_questions_and_move_to_review(self):
        job = self._job(_answer(result='questions', questions=['Wer?', 'Wann?']))
        result = apply_triage_result(job)

        self.item.refresh_from_db()
        self.assertEqual(result.outcome, 'questions')
        self.assertEqual(self.item.status, ItemStatus.REVIEW)
        self.assertEqual(self.item.qualification_result, 'questions')
        questions = IssueOpenQuestion.objects.filter(issue=self.item).order_by('id')
        self.assertEqual([q.question for q in questions], ['Wer?', 'Wann?'])
        self.assertTrue(all(q.source == OpenQuestionSource.AI_AGENT for q in questions))
        self.assertTrue(all(q.status == OpenQuestionStatus.OPEN for q in questions))
        self.assertIn('Wer?', ItemComment.objects.get(item=self.item).body)

    def test_questions_do_not_override_a_moved_item(self):
        self.item.status = ItemStatus.BACKLOG
        self.item.save()
        apply_triage_result(self._job(_answer(result='questions', questions=['Wer?'])))

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.BACKLOG)
        self.assertEqual(IssueOpenQuestion.objects.filter(issue=self.item).count(), 1)

    def test_duplicate_keeps_inbox_and_cites_reference(self):
        apply_triage_result(self._job(_answer(
            result='duplicate', summary='Gleiche Sache.', references=['#4711'],
        )))

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.INBOX)
        self.assertEqual(self.item.qualification_result, 'duplicate')
        self.assertIn('#4711', ItemComment.objects.get(item=self.item).body)

    def test_solved_and_not_sensible_never_close(self):
        for result in ('solved', 'not_sensible'):
            self.item.qualified_at = None
            self.item.save()
            apply_triage_result(self._job(_answer(result=result, references=['core/x.py'])))
            self.item.refresh_from_db()
            self.assertEqual(self.item.status, ItemStatus.INBOX)
            self.assertEqual(self.item.qualification_result, result)

    def test_unclear_sets_marker_and_flags_job(self):
        job = self._job('Murks')
        result = apply_triage_result(job)

        self.item.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(result.outcome, 'unclear')
        self.assertIsNotNone(self.item.qualified_at)
        self.assertEqual(self.item.qualification_result, 'unclear')
        self.assertEqual(self.item.status, ItemStatus.INBOX)
        self.assertTrue(job.completion_uncertain)
        self.assertIn('nicht lesbar', job.completion_uncertain_reason)

    def test_apply_is_idempotent(self):
        job = self._job(_answer(result='questions', questions=['Wer?']))
        apply_triage_result(job)
        self.item.refresh_from_db()
        qualified_at = self.item.qualified_at

        again = apply_triage_result(job)

        self.item.refresh_from_db()
        self.assertEqual(again.outcome, 'already_applied')
        self.assertEqual(self.item.qualified_at, qualified_at)
        self.assertEqual(IssueOpenQuestion.objects.filter(issue=self.item).count(), 1)
        self.assertEqual(ItemComment.objects.filter(item=self.item).count(), 1)


class BuildTriagePromptTests(TriageBase):
    def test_prompt_contains_item_questions_context_and_rules(self):
        self.item.description = 'Mach X\n\n<!-- claude-queue:git-workflow-hint -->\n---\nHINT'
        self.item.save()
        IssueOpenQuestion.objects.create(issue=self.item, question='Offene Frage?')
        IssueOpenQuestion.objects.create(
            issue=self.item, question='Geklärt?', status=OpenQuestionStatus.ANSWERED,
            answer_text='Ja.',
        )
        prompt = build_triage_prompt(self.item, 'RAG-KONTEXT #99')

        for text in ('Neu', 'Mach X', 'Offene Frage?', 'Geklärt?', 'Ja.', 'RAG-KONTEXT #99',
                     'Nur lesen', 'genau', 'JSON-Objekt'):
            self.assertIn(text, prompt)
        self.assertNotIn('HINT', prompt)

    def test_prompt_without_context(self):
        self.assertIn('kein zusätzlicher Kontext', build_triage_prompt(self.item, ''))


class EnqueueTriageTests(TriageBase):
    def test_creates_triage_job_without_touching_item(self):
        before = self.item.description
        job, created = enqueue_triage(self.item)

        self.item.refresh_from_db()
        self.assertTrue(created)
        self.assertEqual(job.kind, ClaudeQueueJobKind.TRIAGE)
        self.assertEqual(job.provider, 'claude')
        self.assertEqual(job.status, ClaudeQueueJobStatus.QUEUED)
        self.assertIsNone(job.parent_job_id)
        self.assertEqual(self.item.status, ItemStatus.INBOX)
        self.assertEqual(self.item.description, before)

    def test_no_duplicate_for_active_triage_job(self):
        first, _ = enqueue_triage(self.item)
        second, created = enqueue_triage(self.item)
        self.assertFalse(created)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ClaudeQueueJob.objects.count(), 1)

    @override_settings(CLAUDE_REQUIRE_USER_CREDENTIALS=True)
    def test_missing_credential_raises_before_creating(self):
        no_credentials = User.objects.create_user(
            username='nocred', password='pw12345', email='nocred@example.com',
            name='No Cred',
        )
        with self.assertRaises(MissingClaudeCredential):
            enqueue_triage(self.item, actor=no_credentials)
        self.assertEqual(ClaudeQueueJob.objects.count(), 0)

    def test_active_triage_job_does_not_block_implementation_enqueue(self):
        enqueue_triage(self.item)
        job, created = enqueue_item_for_claude(self.item)
        self.assertTrue(created)
        self.assertEqual(job.kind, ClaudeQueueJobKind.ISSUE)
