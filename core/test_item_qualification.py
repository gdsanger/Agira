"""Tests for the triage marker of an item and the "Neu bewerten" action."""
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import (
    Activity, IssueOpenQuestion, Item, ItemQualificationResult, ItemStatus,
    ItemStatusChange, ItemType, Project, ProjectStatus, User, UserRole,
)
from core.services.workflow.qualification import reset_qualification
from core.views_api import serialize_item


class QualificationTestBase(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username='agent', email='agent@example.com', password='pw', name='Agent',
            role=UserRole.AGENT,
        )
        self.user = User.objects.create_user(
            username='plain', email='plain@example.com', password='pw', name='Plain',
            role=UserRole.USER,
        )
        self.project = Project.objects.create(name='P', status=ProjectStatus.WORKING)
        self.project.members.add(self.agent, self.user)
        self.type = ItemType.objects.create(name='Bug')

    def make_item(self, status=ItemStatus.INBOX, qualified=True, title='T'):
        return Item.objects.create(
            title=title, project=self.project, type=self.type, status=status,
            qualified_at=timezone.now() if qualified else None,
            qualification_result=ItemQualificationResult.QUESTIONS if qualified else '',
            qualification_summary='**Fragen** offen' if qualified else '',
        )


class ResetQualificationTests(QualificationTestBase):
    def test_new_items_are_unqualified(self):
        item = self.make_item(qualified=False)
        self.assertIsNone(item.qualified_at)

    def test_reset_from_review(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        question = IssueOpenQuestion.objects.create(issue=item, question='Wie?')

        reset_qualification(item, self.agent)

        item.refresh_from_db()
        self.assertEqual(item.status, ItemStatus.INBOX)
        self.assertIsNone(item.qualified_at)
        self.assertEqual(item.qualification_result, '')
        self.assertEqual(item.qualification_summary, '')
        self.assertTrue(IssueOpenQuestion.objects.filter(pk=question.pk).exists())
        self.assertTrue(Activity.objects.filter(verb='item.qualification_reset').exists())
        self.assertTrue(ItemStatusChange.objects.filter(
            item=item, from_status=ItemStatus.REVIEW, to_status=ItemStatus.INBOX,
            changed_by=self.agent,
        ).exists())

    def test_reset_in_inbox_keeps_status_and_clears_fields(self):
        item = self.make_item(status=ItemStatus.INBOX)
        reset_qualification(item, self.agent)
        item.refresh_from_db()
        self.assertEqual(item.status, ItemStatus.INBOX)
        self.assertIsNone(item.qualified_at)
        self.assertEqual(item.qualification_summary, '')
        self.assertTrue(Activity.objects.filter(verb='item.qualification_reset').exists())


class RequalifyViewTests(QualificationTestBase):
    def test_agent_can_requalify(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        self.client.force_login(self.agent)
        response = self.client.post(reverse('item-requalify', args=[item.id]))
        self.assertRedirects(
            response, reverse('item-detail', args=[item.id]), fetch_redirect_response=False
        )
        item.refresh_from_db()
        self.assertEqual(item.status, ItemStatus.INBOX)
        self.assertIsNone(item.qualified_at)

    def test_non_agent_gets_403(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        self.client.force_login(self.user)
        response = self.client.post(reverse('item-requalify', args=[item.id]))
        self.assertEqual(response.status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.status, ItemStatus.REVIEW)
        self.assertIsNotNone(item.qualified_at)

    def test_get_not_allowed(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        self.client.force_login(self.agent)
        response = self.client.get(reverse('item-requalify', args=[item.id]))
        self.assertEqual(response.status_code, 405)

    def test_button_and_badge_on_detail(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        self.client.force_login(self.agent)
        html = self.client.get(reverse('item-detail', args=[item.id])).content.decode()
        self.assertIn(reverse('item-requalify', args=[item.id]), html)
        self.assertIn('Fragen offen', html)
        self.assertIn('<strong>Fragen</strong>', html)

    def test_no_button_for_unqualified_inbox_item(self):
        item = self.make_item(status=ItemStatus.INBOX, qualified=False)
        self.client.force_login(self.agent)
        html = self.client.get(reverse('item-detail', args=[item.id])).content.decode()
        self.assertNotIn(reverse('item-requalify', args=[item.id]), html)
        self.assertIn('nicht bewertet', html)

    def test_summary_is_sanitised(self):
        item = self.make_item(status=ItemStatus.REVIEW)
        item.qualification_summary = 'ok <script>alert(1)</script>'
        item.save()
        self.client.force_login(self.agent)
        html = self.client.get(reverse('item-detail', args=[item.id])).content.decode()
        self.assertNotIn('<script>alert(1)</script>', html)


class InboxFilterTests(QualificationTestBase):
    def test_filter_unqualified(self):
        unq = self.make_item(qualified=False, title='Unbewertet')
        self.make_item(qualified=True, title='Bewertet')
        self.client.force_login(self.agent)

        url = reverse('items-inbox')
        html = self.client.get(url).content.decode()
        self.assertIn('Unbewertet', html)
        self.assertIn('Bewertet', html)
        self.assertIn('nicht bewertet', html)
        self.assertIn('Fragen offen', html)

        response = self.client.get(url, {'qualification': 'unqualified'})
        self.assertEqual([i.pk for i in response.context['items']], [unq.pk])


class SerializeTests(QualificationTestBase):
    def test_serialize_item_includes_fields(self):
        data = serialize_item(self.make_item())
        self.assertIsNotNone(data['qualified_at'])
        self.assertEqual(data['qualification_result'], 'questions')
        self.assertEqual(data['qualification_summary'], '**Fragen** offen')
        data = serialize_item(self.make_item(qualified=False))
        self.assertIsNone(data['qualified_at'])
