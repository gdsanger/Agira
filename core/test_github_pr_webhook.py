"""
Tests for the GitHub `pull_request` webhook endpoint.
"""
import hashlib
import hmac
import json
from unittest.mock import patch

from django.test import TestCase, Client
from django.urls import reverse

from core.models import (
    GitHubConfiguration,
    Project,
    Item,
    ItemType,
    ItemStatus,
    ExternalIssueMapping,
    ExternalIssueKind,
    ClaudeQueueJob,
)

WEBHOOK_SECRET = 'test-webhook-secret'


def sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


def pr_payload(
    *,
    action='closed',
    number=42,
    github_id=9001,
    merged=True,
    state='closed',
    body='## Summary\n\nWhy we chose the queue-based approach.',
    merge_commit_sha='abc123def456',
    base=None,
):
    pull_request = {
        'id': github_id,
        'number': number,
        'state': state,
        'merged': merged,
        'html_url': f'https://github.com/testowner/testrepo/pull/{number}',
        'body': body,
    }
    if base is not None:
        pull_request['base'] = {'ref': base}
    if merged:
        pull_request['merged_at'] = '2026-07-03T10:00:00Z'
        pull_request['merge_commit_sha'] = merge_commit_sha
    else:
        pull_request['merged_at'] = None
    return {'action': action, 'number': number, 'pull_request': pull_request}


class GitHubPRWebhookTestCase(TestCase):
    def setUp(self):
        self.client = Client()
        self.url = reverse('github-pull-request-webhook')

        self.config = GitHubConfiguration.load()
        self.config.enable_github = True
        self.config.webhook_secret = WEBHOOK_SECRET
        self.config.save()

        self.project = Project.objects.create(
            name='Test Project',
            github_owner='testowner',
            github_repo='testrepo',
        )
        self.item_type = ItemType.objects.create(key='feature', name='Feature')
        self.item = Item.objects.create(
            project=self.project,
            title='Working item',
            type=self.item_type,
            status=ItemStatus.WORKING,
        )
        self.mapping = ExternalIssueMapping.objects.create(
            item=self.item,
            github_id=9001,
            number=42,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url='https://github.com/testowner/testrepo/pull/42',
        )
        self.job = ClaudeQueueJob.objects.create(
            item=self.item,
            pr_number=42,
            pr_url='https://github.com/testowner/testrepo/pull/42',
        )

    def _post(self, payload, secret=WEBHOOK_SECRET, event='pull_request'):
        body = json.dumps(payload).encode('utf-8')
        headers = {'HTTP_X_GITHUB_EVENT': event}
        if secret is not None:
            headers['HTTP_X_HUB_SIGNATURE_256'] = sign(body, secret)
        return self.client.post(
            self.url,
            data=body,
            content_type='application/json',
            **headers,
        )

    def test_rejects_missing_signature(self):
        response = self._post(pr_payload(), secret=None)
        self.assertEqual(response.status_code, 403)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_rejects_wrong_signature(self):
        response = self._post(pr_payload(), secret='wrong-secret')
        self.assertEqual(response.status_code, 403)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_merged_pr_moves_working_item_to_testing(self):
        response = self._post(pr_payload(merged=True, state='closed'))
        self.assertEqual(response.status_code, 200)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.TESTING)

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'merged')

        self.job.refresh_from_db()
        self.assertEqual(self.job.pr_state, 'merged')

    def test_redelivered_merged_event_is_idempotent(self):
        self._post(pr_payload(merged=True, state='closed'))
        # Simulate GitHub retrying the same delivery.
        response = self._post(pr_payload(merged=True, state='closed'))

        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.TESTING)

    def test_closed_unmerged_pr_is_ignored(self):
        response = self._post(pr_payload(merged=False, state='closed'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'open')

        self.job.refresh_from_db()
        self.assertFalse(self.job.pr_state)

    def test_opened_action_is_ignored(self):
        response = self._post(pr_payload(action='opened', merged=False, state='open'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'open')

    def test_synchronize_action_is_ignored(self):
        response = self._post(pr_payload(action='synchronize', merged=False, state='open'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'open')

    def test_labeled_action_is_ignored(self):
        response = self._post(pr_payload(action='labeled', merged=False, state='open'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_ready_for_review_action_is_ignored(self):
        response = self._post(pr_payload(action='ready_for_review', merged=False, state='open'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_unknown_action_is_ignored(self):
        response = self._post(pr_payload(action='review_requested', merged=False, state='open'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_unmatched_github_id_is_ignored(self):
        response = self._post(pr_payload(github_id=99999999))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['matched'])

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.WORKING)

    def test_non_pull_request_event_is_ignored(self):
        response = self._post(pr_payload(), event='ping')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ignored'])

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'open')

    def test_merged_pr_captures_final_body_and_merge_metadata(self):
        body = '## Summary\n\nThe reasoning that becomes RAG memory.'
        response = self._post(
            pr_payload(merged=True, state='closed', body=body, merge_commit_sha='deadbeef')
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['pr_body_indexed'])

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.pr_body, body)
        self.assertEqual(self.mapping.merge_commit_sha, 'deadbeef')
        self.assertIsNotNone(self.mapping.merged_at)

    def test_merged_pr_null_body_does_not_blank_existing_body(self):
        self.mapping.pr_body = 'existing description'
        self.mapping.save()

        response = self._post(pr_payload(merged=True, state='closed', body=None))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['pr_body_indexed'])

        self.mapping.refresh_from_db()
        # Null body must not overwrite / blank the existing text.
        self.assertEqual(self.mapping.pr_body, 'existing description')
        # Merge metadata is still stamped even without a body.
        self.assertEqual(self.mapping.merge_commit_sha, 'abc123def456')

    def test_redelivered_merge_keeps_body(self):
        body = '## Summary\n\nStable content.'
        self._post(pr_payload(merged=True, state='closed', body=body))
        self._post(pr_payload(merged=True, state='closed', body=body))

        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.pr_body, body)

    def test_serialized_pr_indexes_final_body_not_item_description(self):
        from core.services.weaviate.serializers import to_agira_object

        self.item.description = 'stale bootstrap description'
        self.item.save()

        body = '## Summary\n\nFinal canonical PR reasoning.'
        self._post(pr_payload(merged=True, state='closed', body=body))

        self.mapping.refresh_from_db()
        obj = to_agira_object(self.mapping)
        # The text that gets indexed into Weaviate is the final PR body, with the
        # merged-state prefix — not the item description.
        self.assertIn('Final canonical PR reasoning.', obj['text'])
        self.assertNotIn('stale bootstrap description', obj['text'])
        self.assertEqual(obj['status'], 'merged')

    def test_merged_pr_populates_item_pr_description(self):
        body = '## Summary\n\nThe reasoning that becomes the PR-Description tab.'
        response = self._post(pr_payload(merged=True, state='closed', body=body))
        self.assertEqual(response.status_code, 200)

        self.item.refresh_from_db()
        self.assertEqual(self.item.pr_description, body)

    def test_merged_pr_null_body_does_not_blank_existing_pr_description(self):
        self.item.pr_description = 'existing pr description'
        self.item.save()

        response = self._post(pr_payload(merged=True, state='closed', body=None))
        self.assertEqual(response.status_code, 200)

        self.item.refresh_from_db()
        self.assertEqual(self.item.pr_description, 'existing pr description')

    def test_item_already_in_testing_is_left_untouched_by_late_merge_event(self):
        self.item.status = ItemStatus.TESTING
        self.item.save()

        response = self._post(pr_payload(merged=True, state='closed'))
        self.assertEqual(response.status_code, 200)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, ItemStatus.TESTING)


class EpicMergeWebhookTestCase(TestCase):
    """Status logic and the final epic PR under the epic-branch model (#1076)."""

    def setUp(self):
        self.client = Client()
        self.url = reverse('github-pull-request-webhook')

        config = GitHubConfiguration.load()
        config.enable_github = True
        config.webhook_secret = WEBHOOK_SECRET
        config.save()

        self.project = Project.objects.create(
            name='Test Project', github_owner='testowner', github_repo='testrepo',
        )
        self.item_type = ItemType.objects.create(key='feature', name='Feature')
        self.epic = Item.objects.create(
            project=self.project,
            title='Kundenportal',
            type=self.item_type,
            status=ItemStatus.WORKING,
        )
        self.epic_branch = f'feature/{self.epic.id}-kundenportal'
        self.data_model = self._sub_issue('Datenmodell', 10, github_id=7001, number=51)
        self.ui = self._sub_issue('UI', 20, github_id=7002, number=52)

    def _sub_issue(self, title, epic_order, *, github_id, number):
        item = Item.objects.create(
            project=self.project,
            title=title,
            type=self.item_type,
            status=ItemStatus.WORKING,
            parent=self.epic,
            epic_order=epic_order,
        )
        item.mapping = ExternalIssueMapping.objects.create(
            item=item,
            github_id=github_id,
            number=number,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url=f'https://github.com/testowner/testrepo/pull/{number}',
        )
        return item

    def _post(self, payload):
        body = json.dumps(payload).encode('utf-8')
        return self.client.post(
            self.url,
            data=body,
            content_type='application/json',
            HTTP_X_GITHUB_EVENT='pull_request',
            HTTP_X_HUB_SIGNATURE_256=sign(body, WEBHOOK_SECRET),
        )

    def _merge_sub_issue(self, item):
        return self._post(pr_payload(
            github_id=item.mapping.github_id,
            number=item.mapping.number,
            merged=True,
            state='closed',
            base=self.epic_branch,
        ))

    def test_sub_issue_merged_into_epic_branch_moves_to_integrated(self):
        with patch('core.services.github.service.ensure_epic_pr') as ensure:
            self._merge_sub_issue(self.data_model)

        # In the epic branch, not yet on main: Integrated, not Testing.
        self.data_model.refresh_from_db()
        self.assertEqual(self.data_model.status, ItemStatus.INTEGRATED)
        # The epic itself is only a container — it stays in Working.
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.status, ItemStatus.WORKING)
        ensure.assert_not_called()

    def test_epic_stays_working_when_its_branch_merges_into_another_branch(self):
        mapping = ExternalIssueMapping.objects.create(
            item=self.epic,
            github_id=7100,
            number=60,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url='https://github.com/testowner/testrepo/pull/60',
        )
        self._post(pr_payload(
            github_id=mapping.github_id, number=mapping.number,
            merged=True, state='closed', base='feature/999-other',
        ))

        self.epic.refresh_from_db()
        self.assertEqual(self.epic.status, ItemStatus.WORKING)

    def test_epic_moves_to_testing_when_its_pr_merges_into_main(self):
        mapping = ExternalIssueMapping.objects.create(
            item=self.epic,
            github_id=7101,
            number=61,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url='https://github.com/testowner/testrepo/pull/61',
        )
        self._post(pr_payload(
            github_id=mapping.github_id, number=mapping.number,
            merged=True, state='closed', base='main',
        ))

        self.epic.refresh_from_db()
        self.assertEqual(self.epic.status, ItemStatus.TESTING)

    def test_epic_pr_merged_into_main_moves_integrated_sub_issues_to_testing(self):
        with patch('core.services.github.service.ensure_epic_pr'):
            self._merge_sub_issue(self.data_model)
        # A sibling that never made it into the epic branch stays where it is.
        self.ui.status = ItemStatus.BACKLOG
        self.ui.save(update_fields=['status'])
        mapping = ExternalIssueMapping.objects.create(
            item=self.epic,
            github_id=7102,
            number=62,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url='https://github.com/testowner/testrepo/pull/62',
        )

        response = self._post(pr_payload(
            github_id=mapping.github_id, number=mapping.number,
            merged=True, state='closed', base='main',
        ))

        self.assertEqual(response.json()['sub_issues_released'], 1)
        self.data_model.refresh_from_db()
        self.assertEqual(self.data_model.status, ItemStatus.TESTING)
        self.ui.refresh_from_db()
        self.assertEqual(self.ui.status, ItemStatus.BACKLOG)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.status, ItemStatus.TESTING)

    def test_sub_issue_merge_still_captures_pr_description(self):
        self._post(pr_payload(
            github_id=self.data_model.mapping.github_id,
            number=self.data_model.mapping.number,
            merged=True, state='closed', base=self.epic_branch,
            body='## Zusammenfassung\nSchicht 1',
        ))

        self.data_model.mapping.refresh_from_db()
        self.assertIn('Schicht 1', self.data_model.mapping.pr_body)
        self.data_model.refresh_from_db()
        self.assertIn('Schicht 1', self.data_model.pr_description)

    def test_merge_while_the_worker_still_runs_the_item_opens_no_epic_pr(self):
        from core.models import ClaudeQueueJob, ClaudeQueueJobStatus

        with patch('core.services.github.service.ensure_epic_pr') as ensure:
            self._merge_sub_issue(self.data_model)
            # The worker merged the last layer itself and is now syncing the
            # epic branch with main; the epic PR is its to open, not ours.
            ClaudeQueueJob.objects.create(
                item=self.ui, project=self.project,
                status=ClaudeQueueJobStatus.RUNNING,
            )
            self._merge_sub_issue(self.ui)

        ensure.assert_not_called()

    def test_last_sub_issue_merge_opens_the_final_epic_pr(self):
        with patch('core.services.github.service.ensure_epic_pr') as ensure:
            self._merge_sub_issue(self.data_model)
            ensure.assert_not_called()

            self._merge_sub_issue(self.ui)
            ensure.assert_called_once_with(self.epic)

    def test_sub_issue_merge_of_a_standalone_item_opens_no_epic_pr(self):
        standalone = Item.objects.create(
            project=self.project,
            title='Standalone',
            type=self.item_type,
            status=ItemStatus.WORKING,
        )
        mapping = ExternalIssueMapping.objects.create(
            item=standalone,
            github_id=7200,
            number=70,
            kind=ExternalIssueKind.PR,
            state='open',
            html_url='https://github.com/testowner/testrepo/pull/70',
        )

        with patch('core.services.github.service.ensure_epic_pr') as ensure:
            self._post(pr_payload(
                github_id=mapping.github_id, number=mapping.number,
                merged=True, state='closed', base='main',
            ))

        standalone.refresh_from_db()
        self.assertEqual(standalone.status, ItemStatus.TESTING)
        ensure.assert_not_called()


class EpicChainWebhookNudgeTests(EpicMergeWebhookTestCase):
    """The merge webhook confirms a merge and nudges the chain — nothing more (#1079)."""

    def setUp(self):
        super().setUp()
        from core.models import ClaudeQueueJob, ClaudeQueueJobKind, ClaudeQueueJobStatus

        self.node = ClaudeQueueJob.objects.create(
            item=self.epic,
            project=self.project,
            kind=ClaudeQueueJobKind.EPIC,
            status=ClaudeQueueJobStatus.ORCHESTRATING,
        )
        self.first = ClaudeQueueJob.objects.create(
            item=self.data_model, project=self.project, parent_job=self.node,
            epic_order=10, status=ClaudeQueueJobStatus.QUEUED,
        )
        self.second = ClaudeQueueJob.objects.create(
            item=self.ui, project=self.project, parent_job=self.node,
            epic_order=20, status=ClaudeQueueJobStatus.BLOCKED,
        )

    def _finish(self, job):
        from core.models import ClaudeQueueJobStatus

        job.transition_to(ClaudeQueueJobStatus.RUNNING)
        job.transition_to(ClaudeQueueJobStatus.DONE)

    def test_merge_of_a_clean_sub_run_releases_the_next_entry(self):
        from core.models import ClaudeQueueJobStatus

        self._finish(self.first)
        with patch('core.services.github.service.ensure_epic_pr'):
            self._merge_sub_issue(self.data_model)

        self.second.refresh_from_db()
        self.assertEqual(self.second.status, ClaudeQueueJobStatus.QUEUED)

    def test_merge_of_an_uncertain_sub_run_leaves_the_chain_halted(self):
        from core.models import ClaudeQueueJobStatus

        self.first.completion_uncertain = True
        self.first.completion_uncertain_reason = 'Claude kündigt Hintergrund-Job an'
        self.first.save()
        self._finish(self.first)

        with patch('core.services.github.service.ensure_epic_pr'):
            self._merge_sub_issue(self.data_model)

        self.second.refresh_from_db()
        self.assertEqual(self.second.status, ClaudeQueueJobStatus.BLOCKED)
        self.assertTrue(self.node.epic_chain.is_halted)

    def test_last_sub_issue_merge_opens_the_final_epic_pr(self):
        # With an epic node the chain opens the epic PR (after the worker's
        # main sync), never the webhook directly.
        with patch('core.services.github.service.ensure_epic_pr') as ensure:
            self._merge_sub_issue(self.data_model)
            self._merge_sub_issue(self.ui)

        ensure.assert_not_called()

    def test_a_broken_chain_never_fails_the_webhook(self):
        with patch(
            'core.services.claude_queue.orchestration.advance_epic_for_item',
            side_effect=RuntimeError('boom'),
        ), patch('core.services.github.service.ensure_epic_pr'):
            response = self._merge_sub_issue(self.data_model)

        self.assertEqual(response.status_code, 200)
        self.data_model.refresh_from_db()
        self.assertEqual(self.data_model.status, ItemStatus.INTEGRATED)


ENQUEUE = 'core.services.claude_queue.enqueue'


def _stub_credentials():
    """Skip credential/model resolution; the guards and job creation stay real."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch(f'{ENQUEUE}._resolve_run_auth', return_value='subscription'))
    stack.enter_context(patch(f'{ENQUEUE}.resolve_credential_user', return_value=None))
    stack.enter_context(patch(f'{ENQUEUE}._check_credential'))
    stack.enter_context(patch(f'{ENQUEUE}._resolve_run_model', return_value=''))
    return stack


class AutoReviewAfterMergeTests(EpicMergeWebhookTestCase):
    """The review is enqueued automatically after a merge to the trunk (#1471)."""

    def setUp(self):
        super().setUp()
        self.project.auto_review_after_merge = True
        self.project.save()
        self.single = Item.objects.create(
            project=self.project, title='Einzel', type=self.item_type,
            status=ItemStatus.WORKING,
        )
        self.single_mapping = ExternalIssueMapping.objects.create(
            item=self.single, github_id=8001, number=80, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/testowner/testrepo/pull/80',
        )
        self.epic_mapping = ExternalIssueMapping.objects.create(
            item=self.epic, github_id=7999, number=69, kind=ExternalIssueKind.PR,
            state="open", html_url="https://github.com/testowner/testrepo/pull/69",
        )

    def _merge(self, mapping, base='main'):
        with _stub_credentials(), self.captureOnCommitCallbacks(execute=True):
            return self._post(pr_payload(
                github_id=mapping.github_id, number=mapping.number,
                merged=True, state='closed', base=base,
            ))

    def _merge_failing(self, error):
        with patch(f'{ENQUEUE}.enqueue_review_for_claude', side_effect=error):
            with self.captureOnCommitCallbacks(execute=True):
                return self._post(pr_payload(
                    github_id=self.single_mapping.github_id,
                    number=self.single_mapping.number,
                    merged=True, state='closed', base='main',
                ))

    def _reviews(self, item):
        return ClaudeQueueJob.objects.filter(item=item, kind='review')

    def _activities(self, item, verb):
        from core.models import Activity
        return Activity.objects.filter(target_object_id=item.id, verb=verb)

    def test_single_issue_merge_enqueues_one_review(self):
        response = self._merge(self.single_mapping)
        self.assertEqual(response.status_code, 200)
        self.single.refresh_from_db()
        self.assertEqual(self.single.status, ItemStatus.TESTING)
        jobs = self._reviews(self.single)
        self.assertEqual(jobs.count(), 1)
        self.assertEqual(jobs.get().status, 'queued')
        self.assertEqual(self._activities(self.single, 'item.auto_review_enqueued').count(), 1)

    def test_switch_off_enqueues_nothing(self):
        self.project.auto_review_after_merge = False
        self.project.save()
        self._merge(self.single_mapping)
        self.assertEqual(self._reviews(self.single).count(), 0)

    def test_redelivered_merge_keeps_one_review(self):
        self._merge(self.single_mapping)
        self._merge(self.single_mapping)
        self.assertEqual(self._reviews(self.single).count(), 1)

    def test_sub_issue_merge_into_epic_branch_enqueues_nothing(self):
        with patch('core.services.github.service.ensure_epic_pr'):
            with _stub_credentials(), self.captureOnCommitCallbacks(execute=True):
                self._merge_sub_issue(self.data_model)
        self.data_model.refresh_from_db()
        self.assertEqual(self.data_model.status, ItemStatus.INTEGRATED)
        self.assertEqual(ClaudeQueueJob.objects.filter(kind='review').count(), 0)

    def test_epic_pr_merge_reviews_epic_only(self):
        for sub in (self.data_model, self.ui):
            sub.status = ItemStatus.INTEGRATED
            sub.save()
        self._merge(self.epic_mapping)
        self.ui.refresh_from_db()
        self.assertEqual(self.ui.status, ItemStatus.TESTING)
        self.assertEqual(self._reviews(self.epic).count(), 1)
        self.assertEqual(self._reviews(self.data_model).count(), 0)
        self.assertEqual(self._reviews(self.ui).count(), 0)

    def test_enqueue_failure_never_fails_the_webhook(self):
        response = self._merge_failing(RuntimeError('boom'))
        self.assertEqual(response.status_code, 200)
        self.single.refresh_from_db()
        self.assertEqual(self.single.status, ItemStatus.TESTING)
        failed = self._activities(self.single, 'item.auto_review_failed')
        self.assertEqual(failed.count(), 1)
        self.assertIn('boom', failed.get().summary)

    def test_review_not_allowed_is_recorded(self):
        from core.services.claude_queue.enqueue import ReviewNotAllowed
        response = self._merge_failing(ReviewNotAllowed('nein'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._activities(self.single, 'item.auto_review_failed').count(), 1)
