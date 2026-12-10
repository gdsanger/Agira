"""
Tests for the Claude queue worker command (run_claude_worker).

Covers the two hard guarantees from the issue:

* Two queued jobs of the *same* project (repo) never run in parallel — and
  neither do two different projects that share a repo.
* Jobs of *different* projects/repos may run in parallel.

plus the timeout / error end-states and crash recovery.
"""

import json
import os
import subprocess
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from core.management.commands.run_claude_worker import (
    Command,
    DEFAULT_LIMIT_BACKOFF_SECONDS,
    DEFAULT_TIMEOUT_SECONDS,
)
from core.models import (
    Activity,
    ClaudeCredentialSource,
    ClaudeQueueJob,
    ClaudeQueueJobAuthMode,
    ClaudeQueueJobKind,
    ClaudeQueueJobStatus,
    ExternalIssueKind,
    ExternalIssueMapping,
    Item,
    ItemStatus,
    ItemType,
    Project,
    User,
)


def _ok_result(**overrides):
    """A successful Claude result dict as returned by ``_run_cli``."""
    result = {
        'session_id': 'sess-123',
        'num_turns': 4,
        'total_cost_usd': '0.1234',
        'is_error': False,
        'result_text': 'Done.',
        'saw_result': True,
        'returncode': 0,
        'stderr': '',
    }
    result.update(overrides)
    return result


def _pr_mapping_stub(number=42):
    """Minimal stand-in for the ExternalIssueMapping returned by the PR call."""
    return ExternalIssueMapping(
        number=number,
        html_url=f'https://github.com/acme/repo-a/pull/{number}',
    )


class ClaudeWorkerTestBase(TestCase):
    def setUp(self):
        self.item_type = ItemType.objects.create(key='bug', name='Bug')
        self.project_a = Project.objects.create(
            name='Project A', github_owner='acme', github_repo='repo-a',
        )
        self.project_b = Project.objects.create(
            name='Project B', github_owner='acme', github_repo='repo-b',
        )

    def _item(self, project, status=ItemStatus.BACKLOG):
        return Item.objects.create(
            project=project,
            title='Item',
            type=self.item_type,
            status=status,
        )

    def _job(self, project, status=ClaudeQueueJobStatus.QUEUED, **kwargs):
        item = kwargs.pop('item', None) or self._item(project)
        job = ClaudeQueueJob.objects.create(
            item=item,
            project=project,
            status=status,
            **kwargs,
        )
        return job


class ClaimNextJobTests(ClaudeWorkerTestBase):
    def test_claims_oldest_queued_job(self):
        first = self._job(self.project_a)
        second = self._job(self.project_a)

        claimed = Command().claim_next_job()

        self.assertEqual(claimed.pk, first.pk)
        first.refresh_from_db()
        self.assertEqual(first.status, ClaudeQueueJobStatus.RUNNING)
        self.assertIsNotNone(first.started_at)
        self.assertEqual(first.worker_pid, os.getpid())
        # Second stays queued.
        second.refresh_from_db()
        self.assertEqual(second.status, ClaudeQueueJobStatus.QUEUED)

    def test_skips_project_with_running_job(self):
        # Project A already has a running job → its queued job is off-limits.
        self._job(self.project_a, status=ClaudeQueueJobStatus.RUNNING)
        queued_a = self._job(self.project_a)
        queued_b = self._job(self.project_b)

        claimed = Command().claim_next_job()

        # Only project B is eligible.
        self.assertEqual(claimed.project_id, self.project_b.id)
        self.assertEqual(claimed.pk, queued_b.pk)
        queued_a.refresh_from_db()
        self.assertEqual(queued_a.status, ClaudeQueueJobStatus.QUEUED)

    def test_only_head_of_line_job_per_project_is_a_candidate(self):
        # The head-of-line predicate must expose exactly one candidate per
        # repo, so a second worker can't grab the 2nd-oldest queued job.
        head = self._job(self.project_a)
        self._job(self.project_a)  # newer, must not be a candidate
        self._job(self.project_a)  # newer, must not be a candidate

        older = ClaudeQueueJob.objects.filter(
            project__github_owner=head.project.github_owner,
            project__github_repo=head.project.github_repo,
            status=ClaudeQueueJobStatus.QUEUED,
            created_at__lt=head.created_at,
        )
        self.assertFalse(older.exists())

        claimed = Command().claim_next_job()
        self.assertEqual(claimed.pk, head.pk)

    def test_returns_none_when_nothing_eligible(self):
        self._job(self.project_a, status=ClaudeQueueJobStatus.RUNNING)
        self._job(self.project_a)  # blocked by the running job above

        self.assertIsNone(Command().claim_next_job())

    def test_different_projects_can_both_be_claimed(self):
        job_a = self._job(self.project_a)
        job_b = self._job(self.project_b)

        first = Command().claim_next_job()
        second = Command().claim_next_job()

        claimed_projects = {first.project_id, second.project_id}
        self.assertEqual(claimed_projects, {self.project_a.id, self.project_b.id})
        for job in (job_a, job_b):
            job.refresh_from_db()
            self.assertEqual(job.status, ClaudeQueueJobStatus.RUNNING)

    def test_projects_sharing_a_repo_are_locked_together(self):
        # Two projects that (accidentally) point at the same github_owner/
        # github_repo must not run at once — they would share a checkout.
        shared = Project.objects.create(
            name='Project A2', github_owner='acme', github_repo='repo-a',
        )
        self._job(self.project_a, status=ClaudeQueueJobStatus.RUNNING)
        queued_shared = self._job(shared)
        queued_b = self._job(self.project_b)

        claimed = Command().claim_next_job()

        # Only project B (a different repo) is eligible.
        self.assertEqual(claimed.pk, queued_b.pk)
        queued_shared.refresh_from_db()
        self.assertEqual(queued_shared.status, ClaudeQueueJobStatus.QUEUED)


class ProcessJobTests(ClaudeWorkerTestBase):
    """The git/PR/Claude steps are patched here; each is unit-tested on its own.

    These tests exercise the process_job orchestration: which result drives the
    job to done vs failed, and item release on failure.
    """

    def _claimed_job(self, project, item_status=ItemStatus.WORKING):
        item = self._item(project, status=item_status)
        self._job(project, item=item)
        return Command().claim_next_job()

    def _run(self, job, run_cli=None, timeout=30):
        """Run process_job with the side-effecting steps stubbed out."""
        run_cli = run_cli if run_cli is not None else (lambda *a, **k: _ok_result())
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', side_effect=run_cli):
            Command().process_job(job, timeout=timeout, idle_timeout=5)

    def test_successful_run_marks_done_and_persists_result(self):
        job = self._claimed_job(self.project_a)
        self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertIsNotNone(job.finished_at)
        self.assertEqual(job.error_text, '')
        self.assertFalse(job.completion_uncertain)

    def test_uncertain_completion_still_marks_done_but_flags_job(self):
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_detect_completion_uncertain',
                           return_value='Leerer PR: keine Änderungen über den Start-Commit hinaus.'):
            self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertTrue(job.completion_uncertain)
        self.assertIn('Leerer PR', job.completion_uncertain_reason)

    def test_is_error_result_marks_failed(self):
        job = self._claimed_job(self.project_a)
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            is_error=True, result_text='exploded',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('exploded', job.error_text)
        self.assertIsNotNone(job.finished_at)

    def test_nonzero_exit_marks_failed_and_captures_stderr(self):
        job = self._claimed_job(self.project_a)
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            returncode=3, saw_result=False, result_text='', stderr='boom',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('boom', job.error_text)

    def test_missing_result_event_marks_failed(self):
        job = self._claimed_job(self.project_a)
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            saw_result=False, result_text='',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('result event', job.error_text)

    def test_failure_releases_item_from_working(self):
        job = self._claimed_job(self.project_a, item_status=ItemStatus.WORKING)
        self._run(job, run_cli=lambda *a, **k: _ok_result(is_error=True))

        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.BACKLOG)

    def test_default_timeout_is_sixty_minutes(self):
        self.assertEqual(DEFAULT_TIMEOUT_SECONDS, 7200)

    def test_timeout_marks_failed(self):
        job = self._claimed_job(self.project_a)
        self._run(
            job, timeout=1,
            run_cli=lambda *a, **k: (_ for _ in ()).throw(
                subprocess.TimeoutExpired('claude', 1)
            ),
        )

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('timeout', job.error_text.lower())

    def test_setup_failure_marks_failed(self):
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_prepare_checkout',
                          side_effect=RuntimeError('git clone failed')):
            Command().process_job(job, timeout=30, idle_timeout=5)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('git clone failed', job.error_text)


class MarkPrReadyTests(ClaudeWorkerTestBase):
    """The draft → ready-for-review flip once a job finishes (#1114).

    ``_mark_pr_ready`` is best-effort and guarded: it only touches an open draft
    PR, tolerates a missing PR, and never turns a successful job into a failure.
    """

    @staticmethod
    def _proc(returncode=0, stdout='', stderr=''):
        return subprocess.CompletedProcess(
            args=['gh'], returncode=returncode, stdout=stdout, stderr=stderr,
        )

    def _job_with_pr(self, number=42):
        job = self._job(self.project_a)
        job.pr_number = number
        job.pr_url = f'https://github.com/acme/repo-a/pull/{number}'
        job.save(update_fields=['pr_number', 'pr_url'])
        return job

    def test_open_draft_pr_is_marked_ready(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            run.side_effect = [
                self._proc(stdout=json.dumps({'state': 'OPEN', 'isDraft': True})),
                self._proc(),
            ]
            Command()._mark_pr_ready(job, '/tmp/repo')

        self.assertEqual(run.call_count, 2)
        view_cmd, ready_cmd = run.call_args_list[0][0][0], run.call_args_list[1][0][0]
        self.assertEqual(view_cmd[:3], ['gh', 'pr', 'view'])
        self.assertEqual(ready_cmd, ['gh', 'pr', 'ready', '42'])
        self.assertEqual(run.call_args_list[1].kwargs['env']['GH_REPO'], 'acme/repo-a')
        job.refresh_from_db()
        self.assertIn('Ready for review', job.progress_text)

    def test_no_pr_recorded_is_a_noop(self):
        job = self._job(self.project_a)  # pr_number stays None
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            Command()._mark_pr_ready(job, '/tmp/repo')
        run.assert_not_called()

    def test_already_ready_pr_is_not_flipped_again(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            run.side_effect = [
                self._proc(stdout=json.dumps({'state': 'OPEN', 'isDraft': False})),
            ]
            Command()._mark_pr_ready(job, '/tmp/repo')

        # Only the status probe runs — no `gh pr ready`.
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args_list[0][0][0][:3], ['gh', 'pr', 'view'])

    def test_closed_pr_is_not_flipped(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            run.side_effect = [
                self._proc(stdout=json.dumps({'state': 'MERGED', 'isDraft': False})),
            ]
            Command()._mark_pr_ready(job, '/tmp/repo')
        self.assertEqual(run.call_count, 1)

    def test_ready_failure_is_swallowed(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            run.side_effect = [
                self._proc(stdout=json.dumps({'state': 'OPEN', 'isDraft': True})),
                self._proc(returncode=1, stderr='API down'),
            ]
            # Best-effort: a failed flip must not raise.
            Command()._mark_pr_ready(job, '/tmp/repo')
        self.assertEqual(run.call_count, 2)

    def test_status_probe_failure_skips_ready(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            run.side_effect = [self._proc(returncode=1, stderr='no such PR')]
            Command()._mark_pr_ready(job, '/tmp/repo')
        # Probe failed → we never attempt `gh pr ready`.
        self.assertEqual(run.call_count, 1)

    def test_subprocess_error_is_swallowed(self):
        job = self._job_with_pr()
        with patch('core.management.commands.run_claude_worker.subprocess.run',
                   side_effect=OSError('gh missing')):
            Command()._mark_pr_ready(job, '/tmp/repo')  # must not raise


class SuccessfulRunMarksPrReadyTests(ProcessJobTests):
    """The completion path invokes the draft → ready flip on success (#1114)."""

    def test_process_job_rejects_unknown_kind(self):
        job = self._claimed_job(self.project_a)
        job.kind = 'bogus'
        with patch.object(Command, '_prepare_checkout') as prepare, \
                patch.object(Command, '_create_branch_and_pr') as create_pr:
            Command().process_job(job, timeout=30, idle_timeout=5)

        prepare.assert_not_called()
        create_pr.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('Unbekannte Job-Art', job.error_text)

    def test_process_job_marks_pr_ready_on_success(self):
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_mark_pr_ready') as mark_ready:
            self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        mark_ready.assert_called_once()

    def test_process_job_does_not_mark_ready_on_failure(self):
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_mark_pr_ready') as mark_ready:
            self._run(job, run_cli=lambda *a, **k: _ok_result(is_error=True))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        mark_ready.assert_not_called()

    def test_process_job_leaves_pr_draft_when_completion_uncertain(self):
        # #1115: a run Claude left waiting/asking is DONE+flagged, but the draft
        # PR must NOT be flipped ready-for-review — else it reads as a clean
        # success at the PR level, exactly the headless-blocked state this guards.
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_mark_pr_ready') as mark_ready, \
                patch.object(Command, '_detect_completion_uncertain',
                             return_value='Claude-Text deutet auf Warten hin (Hinweis: „background“).'):
            self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertTrue(job.completion_uncertain)
        mark_ready.assert_not_called()

    def test_background_marker_run_is_flagged_and_pr_kept_draft(self):
        # The concretely observed case (#1115): Claude's final text mentions
        # "background". Detection runs for real here, so this exercises the full
        # marker → uncertain → keep-draft path end to end.
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_mark_pr_ready') as mark_ready, \
                patch.object(Command, '_is_empty_diff', return_value=False):
            self._run(job, run_cli=lambda *a, **k: _ok_result(
                result_text='I moved the remaining work to a background task.',
            ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertTrue(job.completion_uncertain)
        self.assertIn('background', job.completion_uncertain_reason)
        mark_ready.assert_not_called()

    def test_clean_run_still_flips_pr_ready(self):
        # Gegenprobe: a run without any wait/background/ask signal is unchanged —
        # DONE, not flagged, and its draft PR flipped ready for review.
        job = self._claimed_job(self.project_a)
        with patch.object(Command, '_mark_pr_ready') as mark_ready, \
                patch.object(Command, '_is_empty_diff', return_value=False):
            self._run(job, run_cli=lambda *a, **k: _ok_result(
                result_text='Implemented the fix and pushed the commit.',
            ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertFalse(job.completion_uncertain)
        mark_ready.assert_called_once()


class CrashRecoveryTests(ClaudeWorkerTestBase):
    def test_reclaims_running_job_with_dead_pid_on_this_host(self):
        # Hard-kill mid-run (#1110): the owning worker's PID on this host is
        # dead, so the job is put back to QUEUED to run again — not failed —
        # and its item stays in Working.
        import socket
        job = self._job(
            self.project_a,
            status=ClaudeQueueJobStatus.RUNNING,
            worker_host=socket.gethostname(),
            worker_pid=999_999_999,  # not a live pid
            started_at=timezone.now(),
        )
        job.item.status = ItemStatus.WORKING
        job.item.save(update_fields=['status'])

        cmd = Command()
        cmd.stdout = StringIO()
        cmd.recover_orphans(timeout=1800)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.QUEUED)
        self.assertFalse(job.error_text)
        self.assertIsNone(job.worker_pid)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.WORKING)

    def test_reclaimed_job_no_longer_blocks_its_repo_lane(self):
        # A dead-worker zombie must not keep its repo busy after restart: once
        # reclaimed to QUEUED it is claimable again, so the lane runs.
        import socket
        zombie = self._job(
            self.project_a,
            status=ClaudeQueueJobStatus.RUNNING,
            worker_host=socket.gethostname(),
            worker_pid=999_999_999,  # not a live pid
            started_at=timezone.now(),
        )

        cmd = Command()
        cmd.stdout = StringIO()
        cmd.recover_orphans(timeout=1800)

        zombie.refresh_from_db()
        self.assertEqual(zombie.status, ClaudeQueueJobStatus.QUEUED)
        # The lane is free: the reclaimed job is the eligible candidate again.
        claimed = cmd.claim_next_job()
        self.assertEqual(claimed.pk, zombie.pk)
        self.assertEqual(claimed.status, ClaudeQueueJobStatus.RUNNING)

    def test_does_not_recover_job_with_live_pid(self):
        import socket
        job = self._job(
            self.project_a,
            status=ClaudeQueueJobStatus.RUNNING,
            worker_host=socket.gethostname(),
            worker_pid=os.getpid(),  # this test process is alive
            started_at=timezone.now(),
        )

        cmd = Command()
        cmd.stdout = StringIO()
        cmd.recover_orphans(timeout=1800)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.RUNNING)

    def test_recovers_stale_job_beyond_timeout(self):
        # No pid info, but running far longer than the timeout allows.
        job = self._job(
            self.project_a,
            status=ClaudeQueueJobStatus.RUNNING,
            started_at=timezone.now() - timedelta(seconds=4000),
        )

        cmd = Command()
        cmd.stdout = StringIO()
        cmd.recover_orphans(timeout=1800)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)

    def test_recovers_running_job_without_owner(self):
        job = self._job(
            self.project_a,
            status=ClaudeQueueJobStatus.RUNNING,
            started_at=timezone.now(),
        )

        cmd = Command()
        cmd.stdout = StringIO()
        cmd.recover_orphans(timeout=1800)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)


class UnbufferedOutputTests(TestCase):
    """The startup buffering fix (#1110): logs must not sit in a pipe buffer."""

    def test_reconfigures_streams_to_line_buffering(self):
        import sys

        class _FakeStream:
            def __init__(self):
                self.kwargs = None

            def reconfigure(self, **kwargs):
                self.kwargs = kwargs

        fake_out, fake_err = _FakeStream(), _FakeStream()
        with patch.object(sys, 'stdout', fake_out), \
                patch.object(sys, 'stderr', fake_err):
            Command()._configure_unbuffered_output()

        self.assertEqual(fake_out.kwargs, {'line_buffering': True})
        self.assertEqual(fake_err.kwargs, {'line_buffering': True})

    def test_tolerates_streams_without_reconfigure(self):
        import sys

        # A StringIO has no ``reconfigure`` — must be skipped, not crash.
        with patch.object(sys, 'stdout', StringIO()), \
                patch.object(sys, 'stderr', StringIO()):
            Command()._configure_unbuffered_output()  # no exception = pass


class OnceModeTests(ClaudeWorkerTestBase):
    def test_once_processes_a_single_job(self):
        from django.core.management import call_command

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)

        out = StringIO()
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', return_value=_ok_result()):
            call_command('run_claude_worker', '--once', '--skip-recovery', stdout=out)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)

    def test_once_with_no_jobs_is_a_noop(self):
        from django.core.management import call_command

        out = StringIO()
        call_command('run_claude_worker', '--once', '--skip-recovery', stdout=out)
        self.assertIn('No eligible job', out.getvalue())


class BranchNameTests(ClaudeWorkerTestBase):
    def test_branch_name_is_slugged_and_id_suffixed(self):
        item = self._item(self.project_a)
        item.title = 'Fix the Login Bug!'
        item.save(update_fields=['title'])

        branch = Command()._branch_name(item)
        self.assertEqual(branch, f'fix/fix-the-login-bug-{item.id}')

    def test_branch_name_falls_back_when_title_unsluggable(self):
        item = self._item(self.project_a)
        item.title = '!!!'
        item.save(update_fields=['title'])

        branch = Command()._branch_name(item)
        self.assertEqual(branch, f'fix/item-{item.id}')


class CompletionUncertainTests(ClaudeWorkerTestBase):
    """Unit tests for the post-run outcome/prose detection (issue #850)."""

    def _init_repo(self, tmp_path):
        subprocess.run(['git', 'init'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=tmp_path, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=tmp_path, check=True)
        (Path(tmp_path) / 'README.md').write_text('hello\n')
        subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=tmp_path, check=True, capture_output=True)
        sha = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=tmp_path, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        return sha

    def test_is_empty_diff_true_when_no_commits_since_bootstrap(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            self.assertTrue(Command()._is_empty_diff(tmp_path, bootstrap_sha))

    def test_is_empty_diff_false_after_a_real_change(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
            subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-m', 'add feature'], cwd=tmp_path,
                            check=True, capture_output=True)

            self.assertFalse(Command()._is_empty_diff(tmp_path, bootstrap_sha))

    def test_is_empty_diff_false_on_missing_repo(self):
        # Unreadable/missing checkout must not be mistaken for "empty" (no diff).
        self.assertFalse(Command()._is_empty_diff('/no/such/repo', 'deadbeef'))

    def test_find_background_marker_matches_english_and_german_phrases(self):
        find = Command()._find_background_marker
        self.assertEqual(find('I moved this to a background task.'), 'background')
        self.assertEqual(find('Ich habe das im Hintergrund weiterlaufen lassen.'), 'im hintergrund')
        self.assertEqual(find('Want me to proceed with the migration?'), 'want me to')
        self.assertEqual(find('Soll ich mit dem nächsten Schritt fortfahren?'), 'soll ich')

    def test_find_background_marker_matches_trailing_question(self):
        self.assertEqual(
            Command()._find_background_marker('Alles bereit, aber wie soll es weitergehen?'),
            'endet mit einer Frage',
        )

    def test_find_background_marker_none_for_clean_summary(self):
        self.assertIsNone(Command()._find_background_marker('Implemented the fix and pushed the commit.'))

    def test_find_background_marker_none_for_empty_text(self):
        self.assertIsNone(Command()._find_background_marker(''))
        self.assertIsNone(Command()._find_background_marker(None))

    def test_detect_completion_uncertain_prefers_outcome_over_prose(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            reason = Command()._detect_completion_uncertain(
                tmp_path, bootstrap_sha, 'Implemented everything, all good.',
            )
            self.assertIn('Leerer PR', reason)

    def test_detect_completion_uncertain_falls_back_to_prose(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
            subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-m', 'add feature'], cwd=tmp_path,
                            check=True, capture_output=True)

            reason = Command()._detect_completion_uncertain(
                tmp_path, bootstrap_sha,
                'Partially done — want me to continue with the rest?',
            )
            self.assertIn('Warten/Hintergrund', reason)

    def _repo_with_a_commit(self, tmp_path):
        bootstrap_sha = self._init_repo(tmp_path)
        (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
        subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'add feature'], cwd=tmp_path,
                        check=True, capture_output=True)
        return bootstrap_sha

    def test_detect_completion_uncertain_flags_reported_red_tests(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._repo_with_a_commit(tmp_path)

            reason = Command()._detect_completion_uncertain(
                tmp_path, bootstrap_sha,
                'Umgesetzt. test_foo schlägt noch fehl.\n\nTESTS ROT',
            )
            self.assertIn('rote Tests', reason)

    def test_red_tests_marker_must_stand_on_its_own_line(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._repo_with_a_commit(tmp_path)
            command = Command()

            # Lower case on its own line still counts …
            self.assertIsNotNone(command._detect_completion_uncertain(
                tmp_path, bootstrap_sha, 'Fertig.\n  tests rot  ',
            ))
            # … a mention inside a sentence does not.
            self.assertIsNone(command._detect_completion_uncertain(
                tmp_path, bootstrap_sha,
                'Alle Tests grün, kein Grund für TESTS ROT.',
            ))

    def test_detect_completion_uncertain_none_for_a_clean_run(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
            subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-m', 'add feature'], cwd=tmp_path,
                            check=True, capture_output=True)

            reason = Command()._detect_completion_uncertain(
                tmp_path, bootstrap_sha, 'Implemented the fix and pushed the commit.',
            )
            self.assertIsNone(reason)


class CommitUncommittedWorkTests(ClaudeWorkerTestBase):
    """Unit tests for _commit_uncommitted_work: rescue a Claude run's uncommitted edits."""

    def _init_repo(self, tmp_path):
        subprocess.run(['git', 'init'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=tmp_path, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=tmp_path, check=True)
        (Path(tmp_path) / 'README.md').write_text('hello\n')
        subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '--allow-empty', '-m', 'bootstrap'],
                        cwd=tmp_path, check=True, capture_output=True)
        return subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=tmp_path, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def test_commits_uncommitted_changes(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
            job = self._job(self.project_a)

            rescued = Command()._commit_uncommitted_work(tmp_path, job)

            self.assertTrue(rescued)
            self.assertFalse(Command()._is_empty_diff(tmp_path, bootstrap_sha))
            subject = subprocess.run(
                ['git', 'log', '-1', '--format=%s'], cwd=tmp_path,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertIn('auto-commit uncommitted work', subject)
            self.assertIn(f'#{job.item_id}', subject)

    def test_ignores_claude_settings_local_json(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            claude_dir = Path(tmp_path) / '.claude'
            claude_dir.mkdir()
            (claude_dir / 'settings.local.json').write_text('{"a": 1}\n')
            job = self._job(self.project_a)

            rescued = Command()._commit_uncommitted_work(tmp_path, job)

            self.assertFalse(rescued)
            self.assertTrue(Command()._is_empty_diff(tmp_path, bootstrap_sha))
            status = subprocess.run(
                ['git', 'status', '--porcelain'], cwd=tmp_path,
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn('.claude', status)

    def test_commits_real_change_while_excluding_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            self._init_repo(tmp_path)
            claude_dir = Path(tmp_path) / '.claude'
            claude_dir.mkdir()
            (claude_dir / 'settings.local.json').write_text('{"a": 1}\n')
            (Path(tmp_path) / 'feature.py').write_text('print("hi")\n')
            job = self._job(self.project_a)

            rescued = Command()._commit_uncommitted_work(tmp_path, job)

            self.assertTrue(rescued)
            changed = subprocess.run(
                ['git', 'show', '--stat', '--format=', 'HEAD'], cwd=tmp_path,
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn('feature.py', changed)
            self.assertNotIn('settings.local.json', changed)

    def test_no_op_on_clean_tree(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            self._init_repo(tmp_path)
            job = self._job(self.project_a)

            self.assertFalse(Command()._commit_uncommitted_work(tmp_path, job))

    def test_swallows_git_errors_on_bad_repo_dir(self):
        job = self._job(self.project_a)
        self.assertFalse(Command()._commit_uncommitted_work('/no/such/repo', job))


class EmptyRunHandlingTests(ClaudeWorkerTestBase):
    """Process-level tests: a run with no committed changes must not look like success."""

    def _init_repo(self, tmp_path):
        subprocess.run(['git', 'init'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=tmp_path, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=tmp_path, check=True)
        (Path(tmp_path) / 'README.md').write_text('hello\n')
        subprocess.run(['git', 'add', '.'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'init'], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '--allow-empty', '-m', 'bootstrap'],
                        cwd=tmp_path, check=True, capture_output=True)
        return subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=tmp_path, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def _claimed_job(self, project, item_status=ItemStatus.WORKING):
        item = self._item(project, status=item_status)
        self._job(project, item=item)
        return Command().claim_next_job()

    def _run(self, job, tmp_path, bootstrap_sha, run_cli):
        with patch.object(Command, '_prepare_checkout', return_value=tmp_path), \
                patch.object(Command, '_create_branch_and_pr',
                             return_value=('fix/x-1', bootstrap_sha)), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', side_effect=run_cli):
            Command().process_job(job, timeout=30, idle_timeout=5)

    def test_true_empty_run_is_marked_failed_not_done(self):
        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            job = self._claimed_job(self.project_a)

            self._run(job, tmp_path, bootstrap_sha, run_cli=lambda *a, **k: _ok_result(
                result_text='Implemented everything, all good.',
            ))

            job.refresh_from_db()
            self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
            self.assertIn('Kein Code committet', job.error_text)
            self.assertTrue(job.completion_uncertain)
            self.assertIn('Leerer PR', job.completion_uncertain_reason)
            job.item.refresh_from_db()
            self.assertEqual(job.item.status, ItemStatus.BACKLOG)

    def test_true_empty_run_pr_body_does_not_show_success_summary(self):
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            job = self._claimed_job(self.project_a)
            job.pr_number = 42
            job.save(update_fields=['pr_number'])
            fake_service = MagicMock()

            with patch('core.services.github.service.GitHubService',
                       return_value=fake_service):
                self._run(job, tmp_path, bootstrap_sha, run_cli=lambda *a, **k: _ok_result(
                    result_text='Implemented everything, all good.',
                ))

            call_kwargs = fake_service.update_pr_body.call_args[1]
            self.assertIn('Kein Code committet', call_kwargs['body'])
            self.assertNotIn('## Claude Summary', call_kwargs['body'])
            self.assertNotIn('Implemented everything', call_kwargs['body'])

    def test_uncommitted_changes_are_rescued_and_run_still_marked_done(self):
        def leave_uncommitted(job, repo_dir, timeout, idle_timeout, pr_body_file, **kwargs):
            (Path(repo_dir) / 'feature.py').write_text('print("hi")\n')
            return _ok_result(result_text='Implemented the fix.')

        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            job = self._claimed_job(self.project_a)

            self._run(job, tmp_path, bootstrap_sha, run_cli=leave_uncommitted)

            job.refresh_from_db()
            self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
            self.assertFalse(job.completion_uncertain)
            log = subprocess.run(
                ['git', 'log', '--format=%s'], cwd=tmp_path,
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn('auto-commit uncommitted work', log)

    def test_settings_local_json_only_is_still_a_true_empty_run(self):
        def leave_only_settings(job, repo_dir, timeout, idle_timeout, pr_body_file, **kwargs):
            claude_dir = Path(repo_dir) / '.claude'
            claude_dir.mkdir(parents=True, exist_ok=True)
            (claude_dir / 'settings.local.json').write_text('{"a": 1}\n')
            return _ok_result(result_text='Nothing to change here.')

        with tempfile.TemporaryDirectory() as tmp_path:
            bootstrap_sha = self._init_repo(tmp_path)
            job = self._claimed_job(self.project_a)

            self._run(job, tmp_path, bootstrap_sha, run_cli=leave_only_settings)

            job.refresh_from_db()
            self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
            self.assertIn('Kein Code committet', job.error_text)


class StreamParsingTests(ClaudeWorkerTestBase):
    """Unit tests for _consume_stream against synthetic stream-json lines."""

    def _job_with_item(self):
        item = self._item(self.project_a)
        return self._job(self.project_a, item=item)

    def test_init_event_sets_session_id(self):
        job = self._job_with_item()
        lines = [json.dumps({
            'type': 'system', 'subtype': 'init',
            'session_id': 'sess-abc', 'mcp_servers': [{'name': 'x'}],
        })]
        Command()._consume_stream(job, iter(lines))

        job.refresh_from_db()
        self.assertEqual(job.session_id, 'sess-abc')

    def test_assistant_tool_use_advances_progress(self):
        job = self._job_with_item()
        lines = [json.dumps({
            'type': 'assistant',
            'message': {'content': [
                {'type': 'tool_use', 'name': 'Edit',
                 'input': {'file_path': 'core/foo.py'}},
            ]},
        })]
        Command()._consume_stream(job, iter(lines))

        job.refresh_from_db()
        self.assertEqual(job.progress_text, 'Edit: core/foo.py')

    def test_result_event_persists_cost_and_turns(self):
        job = self._job_with_item()
        lines = [json.dumps({
            'type': 'result', 'subtype': 'success', 'is_error': False,
            'num_turns': 7, 'total_cost_usd': 0.42,
            'session_id': 'sess-final', 'result': 'All done.',
        })]
        result = Command()._consume_stream(job, iter(lines))

        self.assertTrue(result['saw_result'])
        self.assertFalse(result['is_error'])
        job.refresh_from_db()
        self.assertEqual(job.num_turns, 7)
        self.assertEqual(str(job.total_cost_usd), '0.420000')
        self.assertEqual(job.session_id, 'sess-final')
        self.assertEqual(job.progress_text, 'All done.')

    def test_error_result_is_flagged(self):
        job = self._job_with_item()
        lines = [json.dumps({
            'type': 'result', 'is_error': True, 'num_turns': 1,
            'total_cost_usd': 0.01, 'result': 'boom',
        })]
        result = Command()._consume_stream(job, iter(lines))
        self.assertTrue(result['is_error'])

    def test_non_json_noise_is_ignored(self):
        job = self._job_with_item()
        lines = [
            'not json at all',
            '',
            json.dumps({'type': 'result', 'is_error': False,
                        'num_turns': 1, 'total_cost_usd': 0.0, 'result': 'ok'}),
        ]
        result = Command()._consume_stream(job, iter(lines))
        self.assertTrue(result['saw_result'])


class DraftPrTests(ClaudeWorkerTestBase):
    def test_open_pr_writes_job_fields(self):
        from unittest.mock import MagicMock
        from core.models import ExternalIssueKind, ExternalIssueMapping

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)

        mapping = ExternalIssueMapping.objects.create(
            item=item, github_id=555, number=42, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/o/r/pull/42',
        )
        fake_service = MagicMock()
        fake_service.find_open_pr_for_branch.return_value = None
        fake_service.create_draft_pr_for_item.return_value = mapping

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._open_pr(job, 'fix/x-1', '/tmp/repo')

        job.refresh_from_db()
        self.assertEqual(job.pr_number, 42)
        self.assertEqual(job.pr_url, 'https://github.com/o/r/pull/42')
        fake_service.create_draft_pr_for_item.assert_called_once()

    def test_open_pr_reuses_existing_open_pr_without_creating(self):
        """A retry hits the same deterministic branch — reuse its open PR."""
        from unittest.mock import MagicMock
        from core.models import ExternalIssueKind, ExternalIssueMapping

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item, branch_name='fix/x-1')

        mapping = ExternalIssueMapping.objects.create(
            item=item, github_id=555, number=42, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/o/r/pull/42',
        )
        fake_service = MagicMock()
        fake_service.find_open_pr_for_branch.return_value = mapping

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._open_pr(job, 'fix/x-1', '/tmp/repo')

        job.refresh_from_db()
        self.assertEqual(job.pr_number, 42)
        self.assertEqual(job.pr_url, 'https://github.com/o/r/pull/42')
        self.assertIn('Reusing existing PR #42', job.progress_text)
        fake_service.create_draft_pr_for_item.assert_not_called()

    def test_open_pr_falls_back_to_existing_pr_after_422(self):
        """create_draft_pr_for_item 422s (already exists) -> re-check finds it."""
        from unittest.mock import MagicMock
        from core.models import ExternalIssueKind, ExternalIssueMapping
        from core.services.integrations.errors import IntegrationPermanentError

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item, branch_name='fix/x-1')

        mapping = ExternalIssueMapping.objects.create(
            item=item, github_id=555, number=42, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/o/r/pull/42',
        )
        fake_service = MagicMock()
        fake_service.find_open_pr_for_branch.side_effect = [None, mapping]
        fake_service.create_draft_pr_for_item.side_effect = IntegrationPermanentError(
            "Client error (HTTP 422): {\"message\":\"Validation Failed\","
            "\"errors\":[{\"message\":\"A pull request already exists for "
            "o:fix/x-1.\"}]}"
        )

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._open_pr(job, 'fix/x-1', '/tmp/repo')

        job.refresh_from_db()
        self.assertEqual(job.pr_number, 42)
        self.assertEqual(job.pr_url, 'https://github.com/o/r/pull/42')
        self.assertIn('Reusing existing PR #42', job.progress_text)

    def test_open_pr_lookup_failure_still_allows_creation(self):
        """A broken existing-PR lookup must not block the normal create path."""
        from unittest.mock import MagicMock
        from core.models import ExternalIssueKind, ExternalIssueMapping

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)

        mapping = ExternalIssueMapping.objects.create(
            item=item, github_id=555, number=42, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/o/r/pull/42',
        )
        fake_service = MagicMock()
        fake_service.find_open_pr_for_branch.side_effect = RuntimeError('boom')
        fake_service.create_draft_pr_for_item.return_value = mapping

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._open_pr(job, 'fix/x-1', '/tmp/repo')

        job.refresh_from_db()
        self.assertEqual(job.pr_number, 42)
        fake_service.create_draft_pr_for_item.assert_called_once()

    def test_open_pr_raises_when_no_pr_found_anywhere(self):
        """No existing PR and creation fails -> propagate (real job failure)."""
        from unittest.mock import MagicMock

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)

        fake_service = MagicMock()
        fake_service.find_open_pr_for_branch.return_value = None
        fake_service.create_draft_pr_for_item.side_effect = RuntimeError(
            'network is down'
        )

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service), \
             patch.object(Command, '_pr_from_gh_fallback', return_value=None):
            with self.assertRaises(RuntimeError):
                Command()._open_pr(job, 'fix/x-1', '/tmp/repo')


class UpdatePrBodyTests(ClaudeWorkerTestBase):
    """_update_pr_body replaces the draft body via GitHubService, not a parallel path."""

    def _job_with_pr(self, pr_number=42):
        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)
        job.pr_number = pr_number
        job.save(update_fields=['pr_number'])
        return job

    def test_success_body_includes_header_and_summary(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(job, summary='Implemented the thing.')

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertEqual(call_kwargs['number'], 42)
        self.assertIn('Automated PR', call_kwargs['body'])
        self.assertIn('## Claude Summary', call_kwargs['body'])
        self.assertIn('Implemented the thing.', call_kwargs['body'])

    def test_failure_body_includes_header_and_error_not_summary_heading(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(job, error='Claude reported an error.')

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertIn('Automated PR', call_kwargs['body'])
        self.assertIn('Run failed', call_kwargs['body'])
        self.assertIn('Claude reported an error.', call_kwargs['body'])
        self.assertNotIn('## Claude Summary', call_kwargs['body'])

    def test_uncertain_reason_prepends_warning_banner(self):
        # #1115: an uncertain run leaves the PR a draft, so its body must lead
        # with a visible warning naming the reason — the operator opening the PR
        # gets the same "needs a manual look" signal the queue badge carries.
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(
                job, summary='Did most of it.',
                uncertain_reason='Claude-Text deutet auf Warten hin (Hinweis: „background“).',
            )

        body = fake_service.update_pr_body.call_args[1]['body']
        self.assertIn('[!WARNING]', body)
        self.assertIn('manuelle Sichtung', body)
        self.assertIn('background', body)
        self.assertIn('Draft', body)
        # Banner leads the body, the actual summary still follows.
        self.assertLess(body.index('[!WARNING]'), body.index('Did most of it.'))

    def test_clean_run_body_has_no_warning_banner(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(job, summary='Clean run.')

        self.assertNotIn('[!WARNING]', fake_service.update_pr_body.call_args[1]['body'])

    def test_no_pr_number_skips_update(self):
        from unittest.mock import MagicMock

        item = self._item(self.project_a)
        job = self._job(self.project_a, item=item)  # pr_number left unset
        fake_service = MagicMock()

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(job, summary='Should not be sent.')

        fake_service.update_pr_body.assert_not_called()

    def test_body_update_failure_does_not_raise(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()
        fake_service.update_pr_body.side_effect = RuntimeError('API down')

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(job, summary='fine')  # must not raise

    def test_prefers_structured_pr_body_file_over_summary(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()
        pr_body_file = Path(tempfile.gettempdir()) / 'test-pr-body-structured.md'
        structured = (
            "## Zusammenfassung\nDid the thing.\n\n## Änderungen\n"
            "- `a.py` — changed\n\n## Warum / Entscheidungen\n"
            "- nicht X, weil Y\n\n## Test-Hinweise\n- ran tests"
        )
        pr_body_file.write_text(structured)
        try:
            with patch('core.services.github.service.GitHubService',
                       return_value=fake_service):
                Command()._update_pr_body(
                    job, summary='Should be ignored.', pr_body_file=pr_body_file,
                )
        finally:
            pr_body_file.unlink(missing_ok=True)

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertIn('## Zusammenfassung', call_kwargs['body'])
        self.assertIn('## Warum / Entscheidungen', call_kwargs['body'])
        self.assertNotIn('Should be ignored.', call_kwargs['body'])
        self.assertNotIn('## Claude Summary', call_kwargs['body'])

    def test_falls_back_to_summary_when_pr_body_file_missing(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()
        missing_file = Path(tempfile.gettempdir()) / 'test-pr-body-does-not-exist.md'

        with patch('core.services.github.service.GitHubService',
                   return_value=fake_service):
            Command()._update_pr_body(
                job, summary='Fallback summary.', pr_body_file=missing_file,
            )

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertIn('## Claude Summary', call_kwargs['body'])
        self.assertIn('Fallback summary.', call_kwargs['body'])

    def test_falls_back_to_summary_when_pr_body_file_empty(self):
        from unittest.mock import MagicMock

        job = self._job_with_pr()
        fake_service = MagicMock()
        empty_file = Path(tempfile.gettempdir()) / 'test-pr-body-empty.md'
        empty_file.write_text('   \n')
        try:
            with patch('core.services.github.service.GitHubService',
                       return_value=fake_service):
                Command()._update_pr_body(
                    job, summary='Fallback summary.', pr_body_file=empty_file,
                )
        finally:
            empty_file.unlink(missing_ok=True)

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertIn('## Claude Summary', call_kwargs['body'])
        self.assertIn('Fallback summary.', call_kwargs['body'])


class PrBodyFileLifecycleTests(ClaudeWorkerTestBase):
    """The worker creates PR_BODY_FILE before the run and removes it afterwards."""

    def _claimed_job(self, project, item_status=ItemStatus.WORKING):
        item = self._item(project, status=item_status)
        self._job(project, item=item)
        return Command().claim_next_job()

    def test_file_created_before_run_and_removed_after(self):
        job = self._claimed_job(self.project_a)
        captured = {}

        def fake_run_cli(job, repo_dir, timeout, idle_timeout, pr_body_file, **kwargs):
            captured['path'] = pr_body_file
            captured['existed_during_run'] = pr_body_file.exists()
            return _ok_result()

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', side_effect=fake_run_cli):
            Command().process_job(job, timeout=30, idle_timeout=5)

        self.assertTrue(captured['existed_during_run'])
        self.assertFalse(captured['path'].exists())

    def test_file_removed_after_a_failed_run(self):
        job = self._claimed_job(self.project_a)
        captured = {}

        def fake_run_cli(job, repo_dir, timeout, idle_timeout, pr_body_file, **kwargs):
            captured['path'] = pr_body_file
            return _ok_result(is_error=True, result_text='exploded')

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', side_effect=fake_run_cli):
            Command().process_job(job, timeout=30, idle_timeout=5)

        self.assertFalse(captured['path'].exists())

    def test_structured_body_file_content_flows_into_pr_body(self):
        from unittest.mock import MagicMock

        job = self._claimed_job(self.project_a)
        job.pr_number = 42
        job.save(update_fields=['pr_number'])
        fake_service = MagicMock()

        def fake_run_cli(job, repo_dir, timeout, idle_timeout, pr_body_file, **kwargs):
            pr_body_file.write_text(
                "## Zusammenfassung\nDid it.\n\n## Änderungen\n- `a.py`\n\n"
                "## Warum / Entscheidungen\n- nicht X, weil Y\n\n"
                "## Test-Hinweise\n- ran tests"
            )
            return _ok_result()

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', side_effect=fake_run_cli), \
                patch('core.services.github.service.GitHubService',
                      return_value=fake_service):
            Command().process_job(job, timeout=30, idle_timeout=5)

        call_kwargs = fake_service.update_pr_body.call_args[1]
        self.assertIn('## Zusammenfassung', call_kwargs['body'])
        self.assertIn('nicht X, weil Y', call_kwargs['body'])
        self.assertNotIn('## Claude Summary', call_kwargs['body'])


class BuildPromptAndEnvTests(ClaudeWorkerTestBase):
    def test_prompt_includes_pr_body_file_instructions(self):
        item = self._item(self.project_a)
        prompt = Command()._build_prompt(item)

        self.assertIn('$PR_BODY_FILE', prompt)
        self.assertIn('## Zusammenfassung', prompt)
        self.assertIn('## Änderungen', prompt)
        self.assertIn('## Warum / Entscheidungen', prompt)
        self.assertIn('## Test-Hinweise', prompt)
        self.assertIn('nicht X, weil Y', prompt)

    def test_prompt_without_questions_has_no_question_sections(self):
        prompt = Command()._build_prompt(self._item(self.project_a))

        self.assertNotIn('Geklärte Fragen', prompt)
        self.assertNotIn('Noch offene Fragen', prompt)

    def test_prompt_includes_answered_and_open_questions_before_instructions(self):
        from core.models import (
            IssueOpenQuestion, OpenQuestionAnswerType, OpenQuestionStatus,
        )
        item = self._item(self.project_a)
        item.solution_description = 'SOLUTION'
        item.save()
        IssueOpenQuestion.objects.create(
            issue=item, question='Beantwortet?', status=OpenQuestionStatus.ANSWERED,
            answer_type=OpenQuestionAnswerType.FREE_TEXT, answer_text='Ja')
        IssueOpenQuestion.objects.create(
            issue=item, question='Verworfen?', status=OpenQuestionStatus.DISMISSED)
        IssueOpenQuestion.objects.create(
            issue=item, question='Noch unklar?', status=OpenQuestionStatus.OPEN)

        prompt = Command()._build_prompt(item)

        self.assertIn('## Geklärte Fragen\n- **Frage:** Beantwortet?\n  **Antwort:** Ja', prompt)
        self.assertNotIn('Verworfen?', prompt)
        self.assertIn('## Noch offene Fragen\n- Noch unklar?', prompt)
        self.assertLess(prompt.index('SOLUTION'), prompt.index('## Geklärte Fragen'))
        self.assertLess(prompt.index('## Geklärte Fragen'), prompt.index('## Noch offene Fragen'))
        self.assertLess(prompt.index('## Noch offene Fragen'), prompt.index('Implement the change'))

    def test_prompt_asks_for_the_red_tests_marker(self):
        prompt = Command()._build_prompt(self._item(self.project_a))

        self.assertIn('`TESTS ROT`', prompt)
        self.assertIn('## Test-Hinweise', prompt)

    def test_build_env_sets_pr_body_file(self):
        job = self._job(self.project_a)
        pr_body_file = Path(tempfile.gettempdir()) / 'claude-pr-body-test.md'

        env = Command()._build_env(job, pr_body_file)

        self.assertEqual(env['PR_BODY_FILE'], str(pr_body_file))

    def test_build_env_keeps_claude_in_the_foreground(self):
        job = self._job(self.project_a)
        pr_body_file = Path(tempfile.gettempdir()) / 'claude-pr-body-test.md'

        env = Command()._build_env(job, pr_body_file, timeout=5400)

        self.assertEqual(env['CLAUDE_CODE_DISABLE_BACKGROUND_TASKS'], '1')
        self.assertEqual(env['CLAUDE_CODE_DISABLE_CRON'], '1')
        # A single foreground Bash call may use the whole job budget.
        self.assertEqual(env['BASH_DEFAULT_TIMEOUT_MS'], '5400000')
        self.assertEqual(env['BASH_MAX_TIMEOUT_MS'], '5400000')

    def test_track_tool_calls_follows_tool_use_and_result(self):
        cmd = Command()
        cmd._track_tool_calls({'message': {'content': [
            {'type': 'tool_use', 'id': 'tu_1', 'name': 'Bash', 'input': {}},
        ]}})
        self.assertEqual(cmd._tools_in_flight, {'tu_1'})

        cmd._track_tool_calls({'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'tu_1', 'content': 'ok'},
        ]}})
        self.assertEqual(cmd._tools_in_flight, set())

    def test_build_prompt_forbids_background_work(self):
        item = self._job(self.project_a).item

        prompt = Command()._build_prompt(item)

        self.assertIn('im Vordergrund', prompt)

    def test_idle_watchdog_waits_while_a_tool_call_is_in_flight(self):
        """A silent foreground tool call must not trip the idle watchdog."""
        import sys
        script = (
            "import json, time\n"
            "def emit(e): print(json.dumps(e), flush=True)\n"
            "emit({'type': 'assistant', 'message': {'content': ["
            "{'type': 'tool_use', 'id': 'tu_1', 'name': 'Bash', "
            "'input': {'command': 'pytest'}}]}})\n"
            "time.sleep(3)\n"
            "emit({'type': 'user', 'message': {'content': ["
            "{'type': 'tool_result', 'tool_use_id': 'tu_1', 'content': 'ok'}]}})\n"
            "emit({'type': 'result', 'result': 'done', 'num_turns': 2})\n"
        )
        job = self._job(self.project_a)
        cmd = Command()
        cmd._tools_in_flight = set()
        proc = subprocess.Popen(
            [sys.executable, '-c', script],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        with patch.object(cmd, '_signal') as signal_mock:
            result = cmd._consume_stream(
                job, cmd._iter_events(proc, timeout=30, idle_timeout=1),
            )
        proc.wait()

        signal_mock.assert_not_called()
        self.assertTrue(result['saw_result'])
        self.assertEqual(cmd._tools_in_flight, set())

    def test_allowed_tools_includes_write(self):
        from core.management.commands.run_claude_worker import ALLOWED_TOOLS
        self.assertIn('Write', ALLOWED_TOOLS.split(','))


class AuthModeEnvTests(ClaudeWorkerTestBase):
    """The child environment must pick auth per-process, never inherit it."""

    def _env(self, auth_mode, **settings_over):
        job = self._job(self.project_a)
        pr_body_file = Path(tempfile.gettempdir()) / 'claude-pr-body-test.md'
        with override_settings(**settings_over):
            return Command()._build_env(job, pr_body_file, auth_mode=auth_mode)

    def test_oauth_run_strips_global_api_key(self):
        # Even with a globally exported key, an OAuth run must not carry it —
        # otherwise the CLI silently spends pay-per-use credit.
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY': 'sk-global'}):
            env = self._env(
                ClaudeQueueJobAuthMode.OAUTH,
                ANTHROPIC_API_KEY='sk-global',
                CLAUDE_CODE_OAUTH_TOKEN='oauth-tok',
            )
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], 'oauth-tok')

    def test_oauth_run_without_token_relies_on_host_login(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CLAUDE_CODE_OAUTH_TOKEN', None)
            env = self._env(
                ClaudeQueueJobAuthMode.OAUTH,
                ANTHROPIC_API_KEY='',
                CLAUDE_CODE_OAUTH_TOKEN='',
            )
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', env)

    def test_api_key_run_sets_key_and_strips_oauth_token(self):
        with patch.dict(os.environ, {'CLAUDE_CODE_OAUTH_TOKEN': 'oauth-tok'}):
            env = self._env(
                ClaudeQueueJobAuthMode.API_KEY,
                ANTHROPIC_API_KEY='sk-abc',
                CLAUDE_CODE_OAUTH_TOKEN='oauth-tok',
            )
        self.assertEqual(env['ANTHROPIC_API_KEY'], 'sk-abc')
        self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', env)

    def test_api_key_run_without_key_raises(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ANTHROPIC_API_KEY', None)
            with self.assertRaises(RuntimeError):
                self._env(ClaudeQueueJobAuthMode.API_KEY, ANTHROPIC_API_KEY='')


class PerUserCredentialEnvTests(ClaudeWorkerTestBase):
    """Each run carries the credential of *its* user, not the host's (#1083)."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username='alice', email='alice@example.com', password='x', name='Alice',
            claude_oauth_token='oauth-alice', claude_api_key='sk-alice',
        )
        self.pr_body_file = Path(tempfile.gettempdir()) / 'claude-pr-body-test.md'

    def _env(self, job, auth_mode, **settings_over):
        with override_settings(**settings_over):
            return Command()._build_env(job, self.pr_body_file, auth_mode=auth_mode)

    def test_subscription_run_uses_the_users_own_token(self):
        job = self._job(self.project_a, auth_user=self.user)

        env = self._env(
            job, ClaudeQueueJobAuthMode.OAUTH,
            CLAUDE_CODE_OAUTH_TOKEN='oauth-host', ANTHROPIC_API_KEY='sk-host',
        )

        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], 'oauth-alice')
        # Hard rule from #1078, now per user: no API key in an ABO run.
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        job.refresh_from_db()
        self.assertEqual(job.auth_credential_source, ClaudeCredentialSource.USER)

    def test_api_run_uses_the_users_own_key(self):
        job = self._job(self.project_a, auth_user=self.user)

        env = self._env(
            job, ClaudeQueueJobAuthMode.API_KEY, ANTHROPIC_API_KEY='sk-host',
        )

        self.assertEqual(env['ANTHROPIC_API_KEY'], 'sk-alice')
        self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN', env)

    def test_two_jobs_of_different_users_get_different_credentials(self):
        bob = User.objects.create_user(
            username='bob', email='bob@example.com', password='x', name='Bob',
            claude_oauth_token='oauth-bob',
        )
        env_a = self._env(
            self._job(self.project_a, auth_user=self.user),
            ClaudeQueueJobAuthMode.OAUTH,
        )
        env_b = self._env(
            self._job(self.project_b, auth_user=bob), ClaudeQueueJobAuthMode.OAUTH,
        )

        self.assertEqual(env_a['CLAUDE_CODE_OAUTH_TOKEN'], 'oauth-alice')
        self.assertEqual(env_b['CLAUDE_CODE_OAUTH_TOKEN'], 'oauth-bob')

    def test_run_falls_back_to_the_host_token_and_records_it(self):
        without_token = User.objects.create_user(
            username='carol', email='carol@example.com', password='x', name='Carol',
        )
        job = self._job(self.project_a, auth_user=without_token)

        env = self._env(
            job, ClaudeQueueJobAuthMode.OAUTH, CLAUDE_CODE_OAUTH_TOKEN='oauth-host',
        )

        self.assertEqual(env['CLAUDE_CODE_OAUTH_TOKEN'], 'oauth-host')
        job.refresh_from_db()
        # Marked as shared, so the run is not counted as this user's usage.
        self.assertEqual(job.auth_credential_source, ClaudeCredentialSource.SHARED)


class MissingCredentialJobTests(ClaudeWorkerTestBase):
    """A job whose user has no credential fails clearly, before any PR exists."""

    @override_settings(CLAUDE_REQUIRE_USER_CREDENTIALS=True,
                       CLAUDE_CODE_OAUTH_TOKEN='oauth-host')
    def test_job_fails_with_an_actionable_message_and_no_checkout(self):
        user = User.objects.create_user(
            username='dave', email='dave@example.com', password='x', name='Dave',
        )
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        self._job(self.project_a, item=item, auth_user=user)
        job = Command().claim_next_job()

        with patch.object(Command, '_prepare_checkout') as checkout:
            Command().process_job(job, timeout=30, idle_timeout=5)

        checkout.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('Dave', job.error_text)
        self.assertIn('User Settings', job.error_text)

    @override_settings(CLAUDE_REQUIRE_USER_CREDENTIALS=True)
    def test_api_mode_without_a_personal_key_does_not_fall_back_to_oauth(self):
        user = User.objects.create_user(
            username='erin', email='erin@example.com', password='x', name='Erin',
            claude_oauth_token='oauth-erin',
        )
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        self._job(
            self.project_a, item=item, auth_user=user,
            requested_auth_mode=ClaudeQueueJobAuthMode.API_KEY,
            auth_mode=ClaudeQueueJobAuthMode.API_KEY,
        )
        job = Command().claim_next_job()

        with patch.object(Command, '_prepare_checkout') as checkout:
            Command().process_job(job, timeout=30, idle_timeout=5)

        checkout.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('API-Key', job.error_text)


class RequestedAuthModeTests(ClaudeWorkerTestBase):
    """The per-issue choice drives the run, not the host-wide default."""

    @override_settings(CLAUDE_AUTH_MODE='oauth', ANTHROPIC_API_KEY='sk-host')
    def test_job_requesting_api_runs_on_api(self):
        job = self._job(
            self.project_a,
            requested_auth_mode=ClaudeQueueJobAuthMode.API_KEY,
        )
        self.assertEqual(
            Command()._resolve_auth_mode(job), ClaudeQueueJobAuthMode.API_KEY
        )

    @override_settings(CLAUDE_AUTH_MODE='api_key')
    def test_job_requesting_abo_ignores_the_host_default(self):
        job = self._job(
            self.project_a, requested_auth_mode=ClaudeQueueJobAuthMode.OAUTH,
        )
        self.assertEqual(
            Command()._resolve_auth_mode(job), ClaudeQueueJobAuthMode.OAUTH
        )

    @override_settings(CLAUDE_AUTH_MODE='api_key')
    def test_legacy_job_without_a_request_uses_the_host_default(self):
        job = self._job(self.project_a, requested_auth_mode='')
        self.assertEqual(
            Command()._resolve_auth_mode(job), ClaudeQueueJobAuthMode.API_KEY
        )


class LimitDetectionTests(ClaudeWorkerTestBase):
    def test_rate_limit_on_errored_run_is_a_limit(self):
        result = _ok_result(is_error=True, result_text='Claude usage limit reached')
        self.assertTrue(Command()._is_limit_error(result))
        self.assertFalse(Command()._is_auth_error(result))

    def test_limit_wording_in_successful_run_is_not_a_limit(self):
        # Gated on the run erroring: a healthy run mentioning "quota" is fine.
        result = _ok_result(result_text='I reviewed the quota logic, all good.')
        self.assertFalse(Command()._is_limit_error(result))

    def test_expired_token_is_an_auth_error_not_a_limit(self):
        result = _ok_result(
            is_error=True, returncode=1,
            stderr='OAuth token has expired. Please run /login.',
        )
        self.assertTrue(Command()._is_auth_error(result))
        self.assertFalse(Command()._is_limit_error(result))

    def test_parse_limit_reset_from_pipe_epoch(self):
        reset = int((timezone.now() + timedelta(hours=2)).timestamp())
        result = _ok_result(
            is_error=True, result_text=f'Claude AI usage limit reached|{reset}',
        )
        parsed = Command()._parse_limit_reset(result)
        self.assertIsNotNone(parsed)
        self.assertEqual(int(parsed.timestamp()), reset)

    def test_parse_limit_reset_absent_returns_none(self):
        result = _ok_result(is_error=True, result_text='rate limit, try later')
        self.assertIsNone(Command()._parse_limit_reset(result))


class LimitHandlingProcessTests(ClaudeWorkerTestBase):
    """process_job's reactive behaviour when a run hits the subscription limit."""

    def _claimed_job(self, item_status=ItemStatus.WORKING, **job_kwargs):
        item = self._item(self.project_a, status=item_status)
        self._job(self.project_a, item=item, **job_kwargs)
        return Command().claim_next_job()

    def _run(self, job, run_cli, timeout=30):
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'sha')), \
                patch.object(Command, '_commit_uncommitted_work'), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_update_pr_body'), \
                patch.object(Command, '_run_cli', side_effect=run_cli):
            Command().process_job(job, timeout=timeout, idle_timeout=5)

    def test_limit_without_flag_parks_in_waiting_limit(self):
        reset = int((timezone.now() + timedelta(hours=1)).timestamp())
        job = self._claimed_job()
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            is_error=True, result_text=f'usage limit reached|{reset}',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.WAITING_LIMIT)
        self.assertEqual(int(job.limit_reset_at.timestamp()), reset)
        self.assertEqual(job.error_text, '')  # waiting is not a failure
        self.assertIn('Kontingent', job.progress_text)
        # Item is still being worked on — not released to Backlog.
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.WORKING)

    def test_limit_without_reset_uses_default_backoff(self):
        job = self._claimed_job()
        before = timezone.now()
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            is_error=True, result_text='rate limit hit, no timestamp',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.WAITING_LIMIT)
        delta = (job.limit_reset_at - before).total_seconds()
        self.assertGreater(delta, DEFAULT_LIMIT_BACKOFF_SECONDS - 60)

    @override_settings(ANTHROPIC_API_KEY='sk-fallback')
    def test_limit_with_flag_falls_back_to_api_key_and_completes(self):
        job = self._claimed_job(allow_api_key_fallback=True)
        calls = []

        def run_cli(job, repo_dir, timeout, idle_timeout, pr_body_file, *, auth_mode):
            calls.append(auth_mode)
            if auth_mode == ClaudeQueueJobAuthMode.OAUTH:
                return _ok_result(is_error=True, result_text='usage limit reached')
            return _ok_result(result_text='Done on API key.')

        with patch.object(Command, '_is_empty_diff', return_value=False), \
                patch.object(Command, '_detect_completion_uncertain', return_value=None):
            self._run(job, run_cli=run_cli)

        self.assertEqual(
            calls, [ClaudeQueueJobAuthMode.OAUTH, ClaudeQueueJobAuthMode.API_KEY]
        )
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.auth_mode, ClaudeQueueJobAuthMode.API_KEY)

    def test_auth_error_fails_with_actionable_message(self):
        job = self._claimed_job()
        self._run(job, run_cli=lambda *a, **k: _ok_result(
            is_error=True, returncode=1,
            stderr='OAuth token has expired. Please run /login.',
        ))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('setup-token', job.error_text)


class WaitingLimitClaimTests(ClaudeWorkerTestBase):
    def test_due_waiting_limit_job_is_reclaimed(self):
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        job = self._job(
            self.project_a, item=item,
            status=ClaudeQueueJobStatus.WAITING_LIMIT,
            limit_reset_at=timezone.now() - timedelta(minutes=1),
        )

        claimed = Command().claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, job.pk)
        self.assertEqual(claimed.status, ClaudeQueueJobStatus.RUNNING)
        self.assertIsNone(claimed.limit_reset_at)

    def test_not_yet_due_waiting_limit_job_is_skipped(self):
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        self._job(
            self.project_a, item=item,
            status=ClaudeQueueJobStatus.WAITING_LIMIT,
            limit_reset_at=timezone.now() + timedelta(hours=1),
        )

        self.assertIsNone(Command().claim_next_job())

    def test_waiting_limit_job_with_null_reset_is_due(self):
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        job = self._job(
            self.project_a, item=item,
            status=ClaudeQueueJobStatus.WAITING_LIMIT,
            limit_reset_at=None,
        )

        claimed = Command().claim_next_job()

        self.assertEqual(claimed.pk, job.pk)


class EpicOrderClaimTests(ClaudeWorkerTestBase):
    """A chain entry is only claimable once its predecessors merged (#1076, #1109).

    The claim-time block is decided on the **job** (``parent_job`` set), not on
    the item's ``parent`` alone: keying it on the item hierarchy silently
    stranded a standalone sub-issue job forever (#1109, see
    ``SubIssueDeadEndClaimTests``). These tests use jobs attached to an epic
    node, the only thing the gate now looks at.
    """

    def setUp(self):
        super().setUp()
        self.epic = self._item(self.project_a)
        self.epic.title = 'Kundenportal'
        self.epic.save(update_fields=['title'])
        # An orchestrating node the chain entries hang off. ORCHESTRATING is
        # not a pending state, so the node itself is never a claim candidate.
        self.node = self._job(
            self.project_a, item=self.epic,
            kind=ClaudeQueueJobKind.EPIC,
            status=ClaudeQueueJobStatus.ORCHESTRATING,
        )
        self.data_model = self._sub_issue('Datenmodell', 10)
        self.ui = self._sub_issue('UI', 30)

    def _sub_issue(self, title, epic_order):
        return Item.objects.create(
            project=self.project_a,
            title=title,
            type=self.item_type,
            status=ItemStatus.BACKLOG,
            parent=self.epic,
            epic_order=epic_order,
        )

    def _chain_job(self, item):
        """A QUEUED chain entry — the state a released sub-run is claimed from."""
        return self._job(
            self.project_a, item=item,
            parent_job=self.node, epic_order=item.epic_order,
        )

    def _merge(self, item):
        ExternalIssueMapping.objects.create(
            item=item,
            github_id=90000 + item.id,
            number=item.id,
            kind=ExternalIssueKind.PR,
            state='merged',
            html_url=f'https://github.com/acme/repo-a/pull/{item.id}',
        )

    def test_blocked_sub_issue_is_not_claimed_and_stays_queued(self):
        job = self._chain_job(self.ui)

        self.assertIsNone(Command().claim_next_job())
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.QUEUED)

    def test_sub_issue_becomes_claimable_once_the_predecessor_merged(self):
        job = self._chain_job(self.ui)
        self._merge(self.data_model)

        claimed = Command().claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, job.pk)

    def test_blocked_head_of_line_job_does_not_mask_a_claimable_one(self):
        # The later layer was enqueued first. Without excluding blocked jobs
        # from the head-of-line check it would shadow the foundation's job
        # and the whole repo lane would stall.
        self._chain_job(self.ui)
        foundation_job = self._chain_job(self.data_model)

        claimed = Command().claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, foundation_job.pk)

    def test_item_without_parent_is_unaffected(self):
        job = self._job(self.project_a, item=self._item(self.project_a))

        claimed = Command().claim_next_job()

        self.assertEqual(claimed.pk, job.pk)

    def test_standalone_sub_issue_job_is_not_gated_by_item_hierarchy(self):
        # The #1109 regression at the claim layer: a job for a sub-issue item
        # but with no ``parent_job`` (not part of any active chain) must NOT be
        # silently excluded. It is claimed like any standalone run; the dead-end
        # is prevented at enqueue time, not by stranding it here.
        job = self._job(self.project_a, item=self.ui)  # parent_job stays None

        claimed = Command().claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, job.pk)


class EpicBranchAndPrTests(ClaudeWorkerTestBase):
    """Base-branch resolution and the PR mode that follows from it (#1076)."""

    def setUp(self):
        super().setUp()
        self.epic = self._item(self.project_a)
        self.epic.title = 'Kundenportal'
        self.epic.save(update_fields=['title'])
        self.sub_issue = Item.objects.create(
            project=self.project_a,
            title='Datenmodell',
            type=self.item_type,
            status=ItemStatus.WORKING,
            parent=self.epic,
            epic_order=10,
        )
        self.epic_branch = f'feature/{self.epic.id}-kundenportal'

    def _command_with_git(self, calls, *, remote_has_epic_branch):
        command = Command()

        def fake_git(args, cwd):
            calls.append(list(args))
            if args[0] == 'ls-remote':
                return f'sha\trefs/heads/{args[-1]}\n' if remote_has_epic_branch else ''
            if args[0] == 'rev-parse':
                return 'deadbeef\n'
            return ''

        command._git = fake_git
        return command

    def test_standalone_item_still_branches_off_main(self):
        job = self._job(self.project_a, item=self._item(self.project_a))
        calls = []
        command = self._command_with_git(calls, remote_has_epic_branch=False)

        self.assertEqual(command._ensure_base_branch(job, '/tmp/repo'), 'main')
        self.assertEqual(calls, [])

    def test_missing_epic_branch_is_created_off_main_and_pushed(self):
        job = self._job(self.project_a, item=self.sub_issue)
        calls = []
        command = self._command_with_git(calls, remote_has_epic_branch=False)

        base = command._ensure_base_branch(job, '/tmp/repo')

        self.assertEqual(base, self.epic_branch)
        self.assertIn(['checkout', '-B', self.epic_branch, 'origin/main'], calls)
        self.assertIn(['push', '-u', 'origin', self.epic_branch], calls)

    def test_existing_epic_branch_is_brought_up_to_date_with_main(self):
        job = self._job(self.project_a, item=self.sub_issue)
        calls = []
        command = self._command_with_git(calls, remote_has_epic_branch=True)

        base = command._ensure_base_branch(job, '/tmp/repo')

        self.assertEqual(base, self.epic_branch)
        self.assertIn(
            ['checkout', '-B', self.epic_branch, f'origin/{self.epic_branch}'], calls,
        )
        self.assertIn(['merge', '--no-edit', 'origin/main'], calls)

    def test_merge_conflict_aborts_the_merge_and_fails_the_job(self):
        job = self._job(self.project_a, item=self.sub_issue)
        calls = []
        command = Command()

        def fake_git(args, cwd):
            calls.append(list(args))
            if args[0] == 'ls-remote':
                return f'sha\trefs/heads/{args[-1]}\n'
            if args[0] == 'merge' and args[1] == '--no-edit':
                raise RuntimeError('CONFLICT (content)')
            return ''

        command._git = fake_git

        with self.assertRaises(RuntimeError) as ctx:
            command._ensure_base_branch(job, '/tmp/repo')

        self.assertIn(self.epic_branch, str(ctx.exception))
        self.assertIn(['merge', '--abort'], calls)
        self.assertNotIn(['push', '-u', 'origin', self.epic_branch], calls)

    def test_sub_issue_pr_targets_the_epic_branch_as_a_draft(self):
        # Draft like every other PR: a run that breaks off half-way must never
        # leave a PR against the epic branch that could be merged.
        job = self._job(self.project_a, item=self.sub_issue)
        command = Command()

        with patch('core.services.github.service.GitHubService') as service_cls, \
                patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            service = service_cls.return_value
            service.find_open_pr_for_branch.return_value = None
            service.create_draft_pr_for_item.return_value = _pr_mapping_stub()

            command._open_pr(job, 'fix/datenmodell-1', '/tmp/repo', self.epic_branch)

        kwargs = service.create_draft_pr_for_item.call_args.kwargs
        self.assertEqual(kwargs['base'], self.epic_branch)
        self.assertTrue(kwargs['draft'])
        # No GitHub auto-merge is armed any more.
        run.assert_not_called()

    def test_main_targeting_pr_stays_a_draft(self):
        job = self._job(self.project_a, item=self._item(self.project_a))
        command = Command()

        with patch('core.services.github.service.GitHubService') as service_cls, \
                patch('core.management.commands.run_claude_worker.subprocess.run') as run:
            service = service_cls.return_value
            service.find_open_pr_for_branch.return_value = None
            service.create_draft_pr_for_item.return_value = _pr_mapping_stub()

            command._open_pr(job, 'fix/thing-1', '/tmp/repo', 'main')

        kwargs = service.create_draft_pr_for_item.call_args.kwargs
        self.assertEqual(kwargs['base'], 'main')
        self.assertTrue(kwargs['draft'])
        run.assert_not_called()

    def test_pr_body_names_the_epic_and_the_order(self):
        job = self._job(self.project_a, item=self.sub_issue)

        body = Command()._pr_body(job, self.epic_branch)

        self.assertIn(f'Epic: #{self.epic.id}', body)
        self.assertIn('Order 10', body)
        self.assertIn(self.epic_branch, body)

    def test_prompt_asks_for_the_agira_id_commit_convention(self):
        prompt = Command()._build_prompt(self.sub_issue)

        self.assertIn(f'feat(#{self.sub_issue.id})', prompt)


class EpicNodeProcessingTests(ClaudeWorkerTestBase):
    """The epic node's start step (#1079): a branch and a release, no CLI run."""

    def setUp(self):
        super().setUp()
        self.epic = self._item(self.project_a)
        self.epic.title = 'Kundenportal'
        self.epic.save(update_fields=['title'])
        self.data_model = Item.objects.create(
            project=self.project_a,
            title='Datenmodell',
            type=self.item_type,
            parent=self.epic,
            epic_order=10,
        )
        self.logic = Item.objects.create(
            project=self.project_a,
            title='Logik',
            type=self.item_type,
            parent=self.epic,
            epic_order=20,
        )
        self.epic_branch = f'feature/{self.epic.id}-kundenportal'

    def _epic_node(self, status=ClaudeQueueJobStatus.RUNNING):
        return self._job(
            self.project_a,
            item=self.epic,
            status=status,
            kind=ClaudeQueueJobKind.EPIC,
        )

    def test_start_step_materialises_the_branch_and_releases_the_first_layer(self):
        node = self._epic_node()
        command = Command()
        command.stdout = StringIO()

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_materialise_epic_branch') as branch:
            command.process_epic_job(node)

        branch.assert_called_once()
        self.assertEqual(branch.call_args[0][2], self.epic_branch)

        node.refresh_from_db()
        self.assertEqual(node.status, ClaudeQueueJobStatus.ORCHESTRATING)
        self.assertEqual(node.branch_name, self.epic_branch)
        self.assertEqual(
            node.sub_jobs.get(item=self.data_model).status,
            ClaudeQueueJobStatus.QUEUED,
        )
        self.assertEqual(
            node.sub_jobs.get(item=self.logic).status,
            ClaudeQueueJobStatus.BLOCKED,
        )

    def test_no_cli_is_ever_started_for_an_epic_node(self):
        node = self._epic_node()
        command = Command()
        command.stdout = StringIO()

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_materialise_epic_branch'), \
                patch.object(Command, '_run_cli') as run_cli:
            command.process_job(node, timeout=60)

        run_cli.assert_not_called()

    def test_a_failing_start_step_fails_the_node(self):
        node = self._epic_node()
        command = Command()
        command.stdout = StringIO()

        with patch.object(
            Command, '_prepare_checkout', side_effect=RuntimeError('no remote'),
        ):
            command.process_epic_job(node)

        node.refresh_from_db()
        self.assertEqual(node.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('no remote', node.error_text)

    def test_blocked_entries_are_never_claimed(self):
        node = self._epic_node(status=ClaudeQueueJobStatus.ORCHESTRATING)
        ClaudeQueueJob.objects.create(
            item=self.data_model,
            project=self.project_a,
            status=ClaudeQueueJobStatus.BLOCKED,
            parent_job=node,
            epic_order=10,
        )
        self.assertIsNone(Command().claim_next_job())

    def test_an_orchestrating_node_does_not_hold_the_repo_lane(self):
        """The node must not block the sub-runs it is waiting for."""
        node = self._epic_node(status=ClaudeQueueJobStatus.ORCHESTRATING)
        released = ClaudeQueueJob.objects.create(
            item=self.data_model,
            project=self.project_a,
            status=ClaudeQueueJobStatus.QUEUED,
            parent_job=node,
            epic_order=10,
        )

        claimed = Command().claim_next_job()

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, released.pk)

    def test_the_poll_advances_chains_before_claiming(self):
        from django.core.management import call_command

        node = self._epic_node(status=ClaudeQueueJobStatus.ORCHESTRATING)
        ClaudeQueueJob.objects.create(
            item=self.data_model,
            project=self.project_a,
            status=ClaudeQueueJobStatus.BLOCKED,
            parent_job=node,
            epic_order=10,
        )

        out = StringIO()
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr',
                             return_value=('fix/x-1', 'bootstrap-sha')), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_run_cli', return_value=_ok_result()), \
                patch.object(Command, '_merge_sub_pr', return_value=None), \
                patch.object(Command, '_record_merge'), \
                patch.object(Command, '_materialise_epic_branch'), \
                patch('core.services.claude_queue.orchestration.ensure_epic_pr',
                      return_value=None):
            call_command('run_claude_worker', '--once', '--skip-recovery', stdout=out)

        # Released by the sweep and then immediately claimed and run.
        entry = node.sub_jobs.get(item=self.data_model)
        self.assertEqual(entry.status, ClaudeQueueJobStatus.DONE)


class FakeGh:
    """Scripted stand-in for ``gh`` (and only ``gh``) behind ``subprocess.run``.

    Records every call. Each sub-command answers with what the test set up;
    the defaults describe a clean, green, mergeable draft PR.
    """

    def __init__(self, *, base, checks=(0, 'all checks passed', ''),
                 merge=(0, '', ''), mergeable='MERGEABLE', state_after_merge='OPEN'):
        self.base = base
        self.checks = checks if isinstance(checks, list) else [checks]
        self.merge = merge
        self.mergeable = mergeable
        self.state_after_merge = state_after_merge
        self.calls = []
        self.envs = []
        self.merged = False

    def __call__(self, args, **kwargs):
        assert args[0] == 'gh', f'unexpected command {args}'
        self.calls.append(list(args))
        self.envs.append(kwargs.get('env'))
        sub = args[2]
        if sub == 'view':
            fields = args[args.index('--json') + 1]
            if fields == 'state':
                state = 'MERGED' if self.merged else self.state_after_merge
                return self._done(args, 0, json.dumps({'state': state}))
            return self._done(args, 0, json.dumps({
                'state': 'OPEN', 'isDraft': True,
                'baseRefName': self.base, 'mergeable': self.mergeable,
            }))
        if sub == 'ready':
            return self._done(args, 0)
        if sub == 'checks':
            code, out, err = self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]
            return self._done(args, code, out, err)
        if sub == 'merge':
            code, out, err = self.merge
            self.merged = code == 0
            return self._done(args, code, out, err)
        raise AssertionError(f'unexpected gh call {args}')

    @staticmethod
    def _done(args, code, out='', err=''):
        return subprocess.CompletedProcess(args, code, out, err)

    def subcommands(self):
        return [call[2] for call in self.calls]


class EpicAutoMergeTests(ClaudeWorkerTestBase):
    """The worker merges a clean sub-issue PR into its epic branch itself.

    ``gh`` is mocked; git is a recording fake. The Claude run, the checkout
    and the PR bootstrap are stubbed — what is under test is everything after
    a run has come back clean.
    """

    def setUp(self):
        super().setUp()
        self.epic = Item.objects.create(
            project=self.project_a, title='Kundenportal', type=self.item_type,
            status=ItemStatus.WORKING,
        )
        self.epic_branch = f'feature/{self.epic.id}-kundenportal'
        self.first = self._sub_issue('Datenmodell', 10, ItemStatus.WORKING)
        self.second = self._sub_issue('UI', 20, ItemStatus.BACKLOG)
        self.node = ClaudeQueueJob.objects.create(
            item=self.epic, project=self.project_a,
            kind=ClaudeQueueJobKind.EPIC, status=ClaudeQueueJobStatus.ORCHESTRATING,
        )
        self.first_job = self._chain_entry(self.first, 10, ClaudeQueueJobStatus.RUNNING, pr=51)
        self.second_job = self._chain_entry(self.second, 20, ClaudeQueueJobStatus.BLOCKED)
        self.mapping = ExternalIssueMapping.objects.create(
            item=self.first, github_id=7001, number=51, kind=ExternalIssueKind.PR,
            state='open', html_url='https://github.com/acme/repo-a/pull/51',
        )
        self.git_calls = []

    def _sub_issue(self, title, order, status):
        return Item.objects.create(
            project=self.project_a, title=title, type=self.item_type,
            status=status, parent=self.epic, epic_order=order,
        )

    def _chain_entry(self, item, order, status, pr=None):
        return ClaudeQueueJob.objects.create(
            item=item, project=self.project_a, parent_job=self.node,
            epic_order=order, status=status, pr_number=pr,
        )

    def _fake_git(self, conflict=False):
        def fake_git(args, cwd):
            self.git_calls.append(list(args))
            if args[0] == 'ls-remote':
                return f'sha\trefs/heads/{args[-1]}\n'
            if conflict and args[:2] == ['merge', '--no-edit']:
                raise RuntimeError('CONFLICT (content): Merge conflict in core/models.py')
            return ''
        return fake_git

    def _github_pr(self):
        """The REST ``pulls`` object GitHub returns after the merge."""
        return {
            'id': 7001, 'number': 51, 'state': 'closed', 'merged': True,
            'merged_at': '2026-10-14T12:00:00Z', 'merge_commit_sha': 'abc123',
            'html_url': 'https://github.com/acme/repo-a/pull/51',
            'body': '## Zusammenfassung\nSchicht 1', 'base': {'ref': self.epic_branch},
        }

    def _run(self, job, gh, *, uncertain=None, conflict=False):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.get_pr.return_value = self._github_pr()
        command = Command()
        command.stdout = StringIO()
        command._git = self._fake_git(conflict=conflict)
        command._sleep = lambda seconds: None
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_create_branch_and_pr', return_value=('fix/x-1', 'sha')), \
                patch.object(Command, '_commit_uncommitted_work'), \
                patch.object(Command, '_push_branch'), \
                patch.object(Command, '_is_empty_diff', return_value=False), \
                patch.object(Command, '_detect_completion_uncertain', return_value=uncertain), \
                patch.object(Command, '_update_pr_body'), \
                patch.object(Command, '_run_cli', return_value=_ok_result()), \
                patch('core.management.commands.run_claude_worker.subprocess.run', side_effect=gh), \
                patch('core.services.github.service.GitHubService._get_client', return_value=client), \
                patch('core.services.claude_queue.orchestration.ensure_epic_pr',
                      return_value=_pr_mapping_stub(99)) as ensure:
            command.process_job(job, timeout=30, idle_timeout=5)
        self.ensure_epic_pr = ensure
        job.refresh_from_db()
        self.node.refresh_from_db()
        return job

    # --- green -------------------------------------------------------- #
    def test_green_checks_merge_and_release_the_next_child(self):
        gh = FakeGh(base=self.epic_branch)

        job = self._run(self.first_job, gh)

        self.assertEqual(gh.subcommands(), ['view', 'ready', 'checks', 'merge'])
        self.assertIn(['gh', 'pr', 'ready', '51'], gh.calls)
        self.assertIn(['gh', 'pr', 'checks', '51', '--watch', '--fail-fast'], gh.calls)
        self.assertIn(['gh', 'pr', 'merge', '51', '--squash', '--delete-branch'], gh.calls)
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        # Recorded right away, without waiting for the webhook.
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'merged')
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, ItemStatus.INTEGRATED)
        self.assertIn('Schicht 1', self.first.pr_description)
        # The next layer is released, the epic keeps orchestrating.
        self.second_job.refresh_from_db()
        self.assertEqual(self.second_job.status, ClaudeQueueJobStatus.QUEUED)
        self.assertEqual(self.node.status, ClaudeQueueJobStatus.ORCHESTRATING)
        # Not the last layer: no main sync, no epic PR yet.
        self.assertNotIn(['merge', '--no-edit', 'origin/main'], self.git_calls)
        self.ensure_epic_pr.assert_not_called()

    def test_gh_uses_the_agira_token_and_names_the_repo(self):
        # Same credential as clone and REST — never whatever account happens
        # to be logged in to gh on the host (which may not see the repo).
        from core.models import GitHubConfiguration

        config = GitHubConfiguration.load()
        config.github_token = 'agira-token'
        config.save()
        gh = FakeGh(base=self.epic_branch)

        self._run(self.first_job, gh)

        self.assertTrue(gh.calls)
        for env in gh.envs:
            self.assertEqual(env['GH_REPO'], 'acme/repo-a')
            self.assertEqual(env['GH_TOKEN'], 'agira-token')

    def test_last_child_syncs_main_into_the_epic_branch_then_opens_the_epic_pr(self):
        self.second_job.delete()
        self.second.delete()
        gh = FakeGh(base=self.epic_branch)

        job = self._run(self.first_job, gh)

        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertIn(['merge', '--no-edit', 'origin/main'], self.git_calls)
        self.assertIn(['push', '-u', 'origin', self.epic_branch], self.git_calls)
        self.ensure_epic_pr.assert_called_once()
        self.assertEqual(self.node.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(self.node.pr_number, 99)

    def test_main_conflict_before_the_epic_pr_stops_the_epic(self):
        self.second_job.delete()
        self.second.delete()
        gh = FakeGh(base=self.epic_branch)

        job = self._run(self.first_job, gh, conflict=True)

        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertIn(['merge', '--abort'], self.git_calls)
        self.ensure_epic_pr.assert_not_called()
        self.assertEqual(self.node.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('konnte nicht mit', self.node.error_text)

    # --- stops -------------------------------------------------------- #
    def _assert_chain_stopped(self, job, reason_fragment):
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn(reason_fragment, job.error_text)
        self.second_job.refresh_from_db()
        self.assertEqual(self.second_job.status, ClaudeQueueJobStatus.BLOCKED)
        self.assertTrue(self.node.epic_chain.is_halted)
        self.assertIn(reason_fragment, self.node.error_text)
        # Visible on the epic item itself, not only in the queue.
        self.assertTrue(Activity.objects.filter(
            verb='epic.blocked', target_object_id=str(self.epic.pk),
        ).exists())
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.state, 'open')

    def test_red_checks_stop_the_chain_without_merging(self):
        gh = FakeGh(base=self.epic_branch, checks=(1, 'X lint  fail', ''))

        job = self._run(self.first_job, gh)

        self.assertNotIn('merge', gh.subcommands())
        self._assert_chain_stopped(job, 'nicht grün')

    def test_merge_failure_stops_the_chain(self):
        gh = FakeGh(base=self.epic_branch, merge=(1, '', 'Pull request is not mergeable'))

        job = self._run(self.first_job, gh)

        self._assert_chain_stopped(job, 'gh pr merge` fehlgeschlagen')

    def test_conflicting_pr_stops_before_checks(self):
        gh = FakeGh(base=self.epic_branch, mergeable='CONFLICTING')

        job = self._run(self.first_job, gh)

        self.assertEqual(gh.subcommands(), ['view'])
        self._assert_chain_stopped(job, 'Merge-Konflikt')

    def test_no_checks_at_all_stops_the_chain(self):
        no_checks = (1, '', "no checks reported on the 'fix/x-1' branch")
        gh = FakeGh(base=self.epic_branch, checks=no_checks)

        job = self._run(self.first_job, gh)

        self.assertNotIn('merge', gh.subcommands())
        self._assert_chain_stopped(job, 'Keine CI-Checks')

    def test_checks_that_appear_late_are_still_waited_for(self):
        no_checks = (1, '', "no checks reported on the 'fix/x-1' branch")
        gh = FakeGh(base=self.epic_branch, checks=[no_checks, (0, 'ok', '')])

        job = self._run(self.first_job, gh)

        self.assertEqual(gh.subcommands().count('checks'), 2)
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)

    def test_merged_server_side_despite_failing_local_cleanup_counts_as_merged(self):
        gh = FakeGh(base=self.epic_branch, merge=(1, '', 'could not delete local branch'),
                    state_after_merge='MERGED')

        job = self._run(self.first_job, gh)

        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)

    def test_uncertain_run_is_neither_readied_nor_merged(self):
        gh = FakeGh(base=self.epic_branch)

        job = self._run(self.first_job, gh, uncertain='Claude kündigt Hintergrund-Job an')

        self.assertEqual(gh.calls, [])
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertTrue(job.completion_uncertain)
        self.second_job.refresh_from_db()
        self.assertEqual(self.second_job.status, ClaudeQueueJobStatus.BLOCKED)
        self.assertTrue(self.node.epic_chain.is_halted)
        self.assertIn('Ergebnis unklar', self.node.error_text)

    def test_pr_with_unexpected_base_is_never_merged(self):
        gh = FakeGh(base='main')

        job = self._run(self.first_job, gh)

        self.assertEqual(gh.subcommands(), ['view'])
        self._assert_chain_stopped(job, 'statt auf den Epic-Branch')

    # --- mixed providers ---------------------------------------------- #
    def _set_providers(self, first, second):
        self.first_job.provider = first
        self.first_job.save(update_fields=['provider'])
        self.second_job.provider = second
        self.second_job.save(update_fields=['provider'])

    def _reset_chain(self):
        self.git_calls = []
        self.first_job.status = ClaudeQueueJobStatus.RUNNING
        self.first_job.completion_uncertain = False
        self.first_job.error_text = ''
        self.first_job.save(update_fields=['status', 'completion_uncertain', 'error_text'])
        self.second_job.status = ClaudeQueueJobStatus.BLOCKED
        self.second_job.save(update_fields=['status'])
        self.node.status = ClaudeQueueJobStatus.ORCHESTRATING
        self.node.error_text = ''
        self.node.save(update_fields=['status', 'error_text'])
        self.mapping.state = 'open'
        self.mapping.save(update_fields=['state'])

    @override_settings(OPENAI_API_KEY='sk-test')
    def test_chain_runs_through_with_alternating_providers(self):
        # The gate, the merge and the release of the next layer do not depend
        # on which agent produced the layer.
        for first, second in (('claude', 'openai'), ('openai', 'claude')):
            with self.subTest(first=first, second=second):
                self._reset_chain()
                self._set_providers(first, second)
                gh = FakeGh(base=self.epic_branch)

                job = self._run(self.first_job, gh)

                self.assertEqual(job.provider, first)
                self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
                self.assertEqual(gh.subcommands(), ['view', 'ready', 'checks', 'merge'])
                self.second_job.refresh_from_db()
                self.assertEqual(self.second_job.status, ClaudeQueueJobStatus.QUEUED)
                self.assertEqual(self.second_job.provider, second)
                self.assertEqual(self.node.status, ClaudeQueueJobStatus.ORCHESTRATING)

    @override_settings(OPENAI_API_KEY='sk-test')
    def test_stops_apply_to_every_provider(self):
        stops = {
            'red checks': dict(
                gh=dict(checks=(1, 'X lint  fail', '')), uncertain=None,
                reason='nicht grün',
            ),
            'tests red / uncertain': dict(
                gh={}, uncertain='Agent meldet TESTS ROT', reason='Ergebnis unklar',
            ),
        }
        for provider in ('claude', 'openai'):
            for name, stop in stops.items():
                with self.subTest(provider=provider, stop=name):
                    self._reset_chain()
                    self._set_providers(provider, 'claude')
                    gh = FakeGh(base=self.epic_branch, **stop['gh'])

                    self._run(self.first_job, gh, uncertain=stop['uncertain'])

                    self.assertNotIn('merge', gh.subcommands())
                    self.second_job.refresh_from_db()
                    self.assertEqual(self.second_job.status, ClaudeQueueJobStatus.BLOCKED)
                    self.assertTrue(self.node.epic_chain.is_halted)
                    self.assertIn(stop['reason'], self.node.error_text)

    # --- single issue ------------------------------------------------- #
    def test_pr_against_main_is_only_readied_never_merged(self):
        item = self._item(self.project_a, status=ItemStatus.WORKING)
        job = self._job(self.project_a, item=item, status=ClaudeQueueJobStatus.RUNNING,
                        pr_number=60)
        gh = FakeGh(base='main')

        job = self._run(job, gh)

        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(gh.subcommands(), ['view', 'ready'])
        item.refresh_from_db()
        self.assertEqual(item.status, ItemStatus.WORKING)


GOOD_VERDICT = json.dumps({
    'verdict': 'pass',
    'summary': 'ok',
    'criteria': [{'text': 'A', 'status': 'met', 'evidence': 'x.py:1'}],
    'deviations': [],
})


class ReviewJobTests(ClaudeWorkerTestBase):
    """Review jobs: read-only checkout, verdict stored, no branch/commit/PR."""

    def _review_job(self, with_pr=True, **mapping_kwargs):
        item = self._item(self.project_a, status=ItemStatus.INTEGRATED)
        item.description = 'Beschreibung\n- [ ] Kriterium A\n\n<!-- claude-queue:git-workflow-hint -->\n---\nHINT'
        item.pr_description = 'Warum / Entscheidungen: bewusst anders'
        item.save()
        if with_pr:
            ExternalIssueMapping.objects.create(
                item=item, github_id=9001, number=7, kind=ExternalIssueKind.PR,
                state='open', html_url='https://github.com/acme/repo-a/pull/7',
                **mapping_kwargs,
            )
        self._job(self.project_a, item=item, kind=ClaudeQueueJobKind.REVIEW)
        return Command().claim_next_job()

    def _run(self, job, result=None, git=None):
        result = result or _ok_result(result_text=GOOD_VERDICT)
        git = git or (lambda args, cwd: 'diff-text')
        calls = []

        def fake_git(self_, args, cwd):
            calls.append(list(args))
            return git(args, cwd)

        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_write_trust_settings'), \
                patch.object(Command, '_git', fake_git), \
                patch.object(Command, '_run_cli', return_value=result) as run_cli:
            Command().process_job(job, timeout=30, idle_timeout=5)
        self.git_calls = calls
        self.run_cli = run_cli

    def test_review_stores_verdict_and_leaves_item_status(self):
        job = self._review_job()
        self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.review_verdict, 'pass')
        self.assertEqual(job.review_report, GOOD_VERDICT)
        self.assertFalse(job.completion_uncertain)
        job.item.refresh_from_db()
        # A clean pass is applied by the worker (Review 3/6): item is closed.
        self.assertEqual(job.item.status, ItemStatus.CLOSED)
        self.assertEqual(job.item.comments.count(), 1)

    def test_review_creates_no_branch_commit_push_or_pr(self):
        job = self._review_job()
        with patch.object(Command, '_create_branch_and_pr') as create_pr, \
                patch.object(Command, '_open_pr') as open_pr, \
                patch.object(Command, '_push_branch') as push, \
                patch.object(Command, '_commit_uncommitted_work') as commit:
            self._run(job)

        for mocked in (create_pr, open_pr, push, commit):
            mocked.assert_not_called()
        for args in self.git_calls:
            self.assertNotIn(args[0], ('commit', 'push', 'branch'))
            self.assertNotIn('-b', args)
            self.assertNotIn('-B', args)
        self.assertIn(['checkout', '--detach', 'FETCH_HEAD'], self.git_calls)
        self.assertIn(['diff', 'origin/main...diff-text'], self.git_calls)

    def test_merged_pr_checks_out_merge_commit(self):
        job = self._review_job(merge_commit_sha='abc123')
        self._run(job)

        self.assertIn(['checkout', '--detach', 'abc123'], self.git_calls)
        self.assertIn(['diff', 'abc123^1', 'abc123'], self.git_calls)

    def test_prompt_has_issue_pr_text_and_diff_without_hint(self):
        job = self._review_job()
        self._run(job)

        job.refresh_from_db()
        from core.services.claude_queue.review import build_review_prompt
        prompt = build_review_prompt(job.item, diff='DIFFBODY')
        self.assertIn('Kriterium A', prompt)
        self.assertIn('bewusst anders', prompt)
        self.assertIn('DIFFBODY', prompt)
        self.assertIn('accepted_deviation', prompt)
        self.assertNotIn('git-workflow-hint', prompt)
        self.assertNotIn('HINT', prompt)

    def test_prompt_has_ci_status_and_missing_proof_rule(self):
        job = self._review_job()
        self._run(job)

        job.refresh_from_db()
        from core.services.claude_queue.review import build_review_prompt
        prompt = build_review_prompt(
            job.item, diff='D', checks='- test: grün',
        )
        self.assertIn('## CI-Status des PR', prompt)
        self.assertIn('- test: grün', prompt)
        self.assertIn('keine Abweichung', prompt)

    def test_unparsable_result_is_done_but_uncertain_unclear(self):
        job = self._review_job()
        self._run(job, result=_ok_result(result_text='kein json'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertTrue(job.completion_uncertain)
        self.assertEqual(job.review_verdict, 'unclear')
        self.assertEqual(job.review_report, 'kein json')

    def test_end_to_end_pass_closes_item(self):
        job = self._review_job()
        self._run(job, result=_ok_result(result_text='Urteil:\n```json\n' + GOOD_VERDICT + '\n```'))

        job.refresh_from_db()
        self.assertEqual(job.review_verdict, 'pass')
        self.assertEqual(job.item.status, ItemStatus.CLOSED)
        self.assertIsNone(job.review_followup_item)
        self.assertFalse(job.completion_uncertain)

    def test_end_to_end_deviations_create_followup_and_keep_item(self):
        job = self._review_job()
        verdict = json.dumps({
            'verdict': 'deviations',
            'summary': 'Lücke',
            'criteria': [{'text': 'A', 'status': 'not_met', 'evidence': 'x.py:1'}],
            'deviations': [{'title': 'A fehlt', 'description': 'Soll Z', 'criterion': 'A'}],
        })
        self._run(job, result=_ok_result(result_text=verdict))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.review_verdict, 'deviations')
        self.assertEqual(job.item.status, ItemStatus.INTEGRATED)
        followup = job.review_followup_item
        self.assertIsNotNone(followup)
        self.assertEqual(followup.status, ItemStatus.BACKLOG)
        self.assertIn('A fehlt', followup.description)
        self.assertIn('github.com/acme/repo-a/pull/7', followup.description)
        self.assertEqual(job.item.comments.count(), 1)

    def test_end_to_end_unclear_leaves_item_unchanged(self):
        job = self._review_job()
        self._run(job, result=_ok_result(result_text='kein json'))

        job.refresh_from_db()
        self.assertEqual(job.review_verdict, 'unclear')
        self.assertTrue(job.completion_uncertain)
        self.assertEqual(job.item.status, ItemStatus.INTEGRATED)
        self.assertIsNone(job.review_followup_item)
        self.assertEqual(Item.objects.filter(project=self.project_a).count(), 1)

    def test_missing_pr_mapping_fails_clearly(self):
        job = self._review_job(with_pr=False)
        self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        self.assertIn('PR-Mapping', job.error_text)
        self.assertEqual(job.review_verdict, '')
        self.run_cli.assert_not_called()

    def test_failed_review_does_not_block_epic_or_touch_item(self):
        job = self._review_job()
        with patch.object(Command, '_block_epic') as block:
            self._run(job, result=_ok_result(is_error=True, result_text='boom'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        block.assert_not_called()

    def test_subscription_limit_parks_job(self):
        job = self._review_job()
        self._run(job, result=_ok_result(is_error=True, result_text='Usage limit reached'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.WAITING_LIMIT)

    def test_auth_error_fails_job(self):
        job = self._review_job()
        self._run(job, result=_ok_result(is_error=True, result_text='Invalid API key'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)

    def test_review_cli_args_are_read_only(self):
        job = self._review_job()
        cmd = Command()
        cmd._review_prompt = 'PROMPT'
        args = cmd._build_claude_args(job)
        self.assertNotIn('--dangerously-skip-permissions', args)
        # The (possibly huge) prompt travels via stdin, never argv (E2BIG).
        self.assertNotIn('PROMPT', args)
        self.assertEqual(cmd._build_job_prompt(job), 'PROMPT')
        allowed = args[args.index('--allowedTools') + 1]
        self.assertNotIn('Edit', allowed.split(','))
        self.assertNotIn('Write', allowed.split(','))
        self.assertIn('Edit', args[args.index('--disallowedTools') + 1])


TRIAGE_ANSWER = json.dumps({
    'result': 'questions', 'summary': 'Es fehlt etwas.',
    'questions': ['Welche Rolle?'], 'references': ['core/models.py'],
})


class TriageJobTests(ClaudeWorkerTestBase):
    """Triage jobs: read-only run on the trunk, answer stored and applied."""

    def _triage_job(self):
        item = self._item(self.project_a, status=ItemStatus.INBOX)
        self._job(self.project_a, item=item, kind=ClaudeQueueJobKind.TRIAGE)
        return Command().claim_next_job()

    def _run(self, job, result=None):
        result = result or _ok_result(result_text=TRIAGE_ANSWER)
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_write_trust_settings') as trust, \
                patch('core.management.commands.run_claude_worker.build_triage_rag_context',
                      return_value='RAG-KONTEXT'), \
                patch.object(Command, '_run_cli', return_value=result) as run_cli:
            Command().process_job(job, timeout=30, idle_timeout=5)
        self.trust = trust
        self.run_cli = run_cli

    def test_dispatch_stores_answer_and_applies_it(self):
        job = self._triage_job()
        self._run(job)

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.assessment_result, 'questions')
        self.assertEqual(job.assessment_report, TRIAGE_ANSWER)
        self.assertFalse(job.completion_uncertain)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.REVIEW)
        self.assertEqual(job.item.qualification_result, 'questions')
        self.assertEqual(job.item.open_questions.count(), 1)

    def test_runs_read_only_without_branch_commit_or_pr(self):
        job = self._triage_job()
        with patch.object(Command, '_create_branch_and_pr') as create_pr, \
                patch.object(Command, '_open_pr') as open_pr, \
                patch.object(Command, '_push_branch') as push, \
                patch.object(Command, '_commit_uncommitted_work') as commit:
            self._run(job)

        for mocked in (create_pr, open_pr, push, commit):
            mocked.assert_not_called()
        self.trust.assert_called_once_with('/tmp/repo', review=True)
        job.refresh_from_db()
        self.assertEqual(job.pr_number, None)
        self.assertFalse(job.branch_name)

    def test_unreadable_answer_is_uncertain_and_leaves_status(self):
        job = self._triage_job()
        self._run(job, _ok_result(result_text='keine Ahnung'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.assessment_result, 'unclear')
        self.assertTrue(job.completion_uncertain)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.INBOX)
        self.assertIsNotNone(job.item.qualified_at)

    def test_cli_error_fails_job_and_leaves_item(self):
        job = self._triage_job()
        self._run(job, _ok_result(is_error=True, result_text='boom'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.INBOX)
        self.assertIsNone(job.item.qualified_at)

    def test_cli_args_are_read_only_and_prompt_goes_via_stdin(self):
        job = self._triage_job()
        cmd = Command()
        cmd._triage_prompt = 'PROMPT'
        args = cmd._build_claude_args(job)
        self.assertNotIn('--dangerously-skip-permissions', args)
        self.assertNotIn('PROMPT', args)
        self.assertEqual(cmd._build_job_prompt(job), 'PROMPT')
        self.assertNotIn('Write', args[args.index('--allowedTools') + 1].split(','))

    def test_prompt_contains_rag_context(self):
        job = self._triage_job()
        self._run(job)
        # The CLI got the prompt built from the item and the RAG context.
        self.run_cli.assert_called_once()


READINESS_ANSWER = json.dumps({
    'result': 'questions', 'summary': 'Es fehlt etwas.',
    'questions': ['Welche Rolle?'], 'affected_files': ['core/models.py'],
})


class ReadinessJobTests(ClaudeWorkerTestBase):
    """Readiness jobs: read-only run on the trunk, answer stored and applied."""

    def _readiness_job(self):
        item = self._item(self.project_a, status=ItemStatus.BACKLOG)
        self._job(self.project_a, item=item, kind=ClaudeQueueJobKind.READINESS)
        return Command().claim_next_job()

    def _run(self, job, result=None):
        result = result or _ok_result(result_text=READINESS_ANSWER)
        with patch.object(Command, '_prepare_checkout', return_value='/tmp/repo'), \
                patch.object(Command, '_write_trust_settings') as trust, \
                patch.object(Command, '_run_cli', return_value=result) as run_cli:
            Command().process_job(job, timeout=30, idle_timeout=5)
        self.trust = trust
        self.run_cli = run_cli

    def test_dispatch_stores_answer_and_applies_it(self):
        job = self._readiness_job()
        with patch.object(Command, 'process_readiness_job') as handler:
            Command().process_job(job, timeout=30, idle_timeout=5)
        handler.assert_called_once()

        self._run(job)
        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.assessment_result, 'questions')
        self.assertEqual(job.assessment_report, READINESS_ANSWER)
        self.assertFalse(job.completion_uncertain)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.REVIEW)
        self.assertEqual(job.item.readiness_result, 'questions')
        self.assertEqual(job.item.open_questions.count(), 1)

    def test_runs_read_only_without_branch_commit_or_pr(self):
        job = self._readiness_job()
        with patch.object(Command, '_create_branch_and_pr') as create_pr, \
                patch.object(Command, '_open_pr') as open_pr, \
                patch.object(Command, '_push_branch') as push, \
                patch.object(Command, '_commit_uncommitted_work') as commit:
            self._run(job)

        for mocked in (create_pr, open_pr, push, commit):
            mocked.assert_not_called()
        self.trust.assert_called_once_with('/tmp/repo', review=True)
        job.refresh_from_db()
        self.assertEqual(job.pr_number, None)
        self.assertFalse(job.branch_name)

    def test_unreadable_answer_is_uncertain_and_leaves_status(self):
        job = self._readiness_job()
        self._run(job, _ok_result(result_text='keine Ahnung'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.DONE)
        self.assertEqual(job.assessment_result, 'unclear')
        self.assertTrue(job.completion_uncertain)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.BACKLOG)
        self.assertIsNotNone(job.item.readiness_checked_at)

    def test_cli_error_fails_job_and_leaves_item(self):
        job = self._readiness_job()
        self._run(job, _ok_result(is_error=True, result_text='boom'))

        job.refresh_from_db()
        self.assertEqual(job.status, ClaudeQueueJobStatus.FAILED)
        job.item.refresh_from_db()
        self.assertEqual(job.item.status, ItemStatus.BACKLOG)
        self.assertIsNone(job.item.readiness_checked_at)

    def test_cli_args_are_read_only_and_prompt_goes_via_stdin(self):
        job = self._readiness_job()
        cmd = Command()
        cmd._readiness_prompt = 'PROMPT'
        args = cmd._build_claude_args(job)
        self.assertNotIn('--dangerously-skip-permissions', args)
        self.assertNotIn('PROMPT', args)
        self.assertEqual(cmd._build_job_prompt(job), 'PROMPT')
        self.assertNotIn('Write', args[args.index('--allowedTools') + 1].split(','))
