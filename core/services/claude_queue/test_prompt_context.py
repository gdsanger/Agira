from django.test import TestCase

from core.models import (
    IssueOpenQuestion, IssueStandardAnswer, Item, ItemType, OpenQuestionAnswerType,
    OpenQuestionStatus, Project,
)
from core.services.claude_queue.prompt_context import (
    build_clarifications_section, build_open_questions_section,
)
from core.services.claude_queue.review import build_review_prompt


class PromptContextTests(TestCase):
    def setUp(self):
        project = Project.objects.create(name='P')
        item_type = ItemType.objects.create(key='feature', name='Feature')
        self.item = Item.objects.create(project=project, title='T', type=item_type)

    def _q(self, question, status, **kw):
        return IssueOpenQuestion.objects.create(
            issue=self.item, question=question, status=status, **kw)

    def test_no_questions_gives_empty_strings(self):
        self.assertEqual(build_clarifications_section(self.item), '')
        self.assertEqual(build_open_questions_section(self.item), '')

    def test_answered_questions_only_in_creation_order(self):
        std = IssueStandardAnswer.objects.create(key='k', label='L', text='Standardtext')
        self._q('Q1?', OpenQuestionStatus.ANSWERED,
                answer_type=OpenQuestionAnswerType.FREE_TEXT, answer_text='Freitext')
        self._q('Q2?', OpenQuestionStatus.DISMISSED,
                answer_type=OpenQuestionAnswerType.FREE_TEXT, answer_text='verworfen')
        self._q('Q3?', OpenQuestionStatus.ANSWERED,
                answer_type=OpenQuestionAnswerType.STANDARD_ANSWER, standard_answer=std)
        self._q('Q4?', OpenQuestionStatus.OPEN)
        section = build_clarifications_section(self.item)
        self.assertEqual(section, (
            '## Geklärte Fragen\n'
            '- **Frage:** Q1?\n  **Antwort:** Freitext\n'
            '- **Frage:** Q3?\n  **Antwort:** Standardtext'
        ))
        self.assertNotIn('Q2?', section)
        self.assertNotIn('Q4?', section)

    def test_open_questions_section_has_instruction(self):
        self._q('Offen?', OpenQuestionStatus.OPEN)
        self._q('Fertig?', OpenQuestionStatus.ANSWERED,
                answer_type=OpenQuestionAnswerType.FREE_TEXT, answer_text='ja')
        section = build_open_questions_section(self.item)
        self.assertIn('## Noch offene Fragen', section)
        self.assertIn('Offen?', section)
        self.assertNotIn('Fertig?', section)
        self.assertIn('## Warum / Entscheidungen', section)

    def test_review_prompt_contains_clarifications(self):
        self._q('Q1?', OpenQuestionStatus.ANSWERED,
                answer_type=OpenQuestionAnswerType.FREE_TEXT, answer_text='Freitext')
        prompt = build_review_prompt(self.item)
        self.assertIn('## Geklärte Fragen', prompt)
        self.assertIn('**Antwort:** Freitext', prompt)

    def test_review_prompt_without_questions_has_no_section(self):
        self.assertNotIn('Geklärte Fragen', build_review_prompt(self.item))
