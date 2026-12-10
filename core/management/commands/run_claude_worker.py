"""
Django management command: Claude Code queue worker.

This is the *engine* of the Claude queue. It claims queued ``ClaudeQueueJob``
rows and runs them end-to-end:

1. Prepare a per-project repo checkout under ``settings.REPO_BASE_DIR`` (never
   the app directory — Claude edits there, the process runs from the app tree).
2. Open a **PR up front**: branch ``fix/{item-slug}`` off the item's base, an
   empty commit, push, then a PR via the existing ``GitHubService`` infra. The
   PR reference (number/url/github-id) is written to the job and to an
   ``ExternalIssueMapping`` (Kind=PR) *before* Claude runs, so it is
   deterministic regardless of what Claude reports. The PR is always opened as
   a draft. Its base is ``main`` for a standalone item and the parent's epic
   branch for a sub-issue of an epic (#1076).
3. Run Claude Code headless (``--output-format stream-json``) in the checkout,
   parsing the event stream line-by-line to advance ``progress_text`` live and
   to persist ``session_id`` / ``num_turns`` / ``total_cost_usd`` from the final
   ``result`` event.
4. Finish the PR. Against ``main``: mark it ready, a human reviews and merges.
   Against an epic branch: the worker merges it itself, deterministically —
   ``gh pr ready`` → ``gh pr checks --watch --fail-fast`` →
   ``gh pr merge --squash --delete-branch`` — and only then is the run done
   and the next layer of the epic released. Red checks, a conflict, an
   uncertain run or a failed merge stop the chain instead (no retry).

The #831 frame — claiming, one-running-job-per-repo concurrency, timeout and
crash recovery — is unchanged; this command fills the seam that used to run a
placeholder ``--cli-command``.

Concurrency rules enforced here:

* At most **one running job per repo** (identified by the project's
  ``github_owner``/``github_repo``, not its ``project_id``) at any time. Two
  projects that happen to point at the same GitHub repo share a checkout
  directory, so they must never run concurrently either — keying the lock on
  repo identity rather than project makes that safe automatically, with no
  extra pipeline model. The row lock alone does not guarantee the one-per-repo
  rule — two queued jobs of the same repo are both unlocked, so
  ``skip_locked`` would happily hand them to two workers. The selection
  predicate therefore (a) excludes repos that already have a running job and
  (b) considers only the *oldest* queued job of each repo as a candidate, so a
  second worker finds no eligible row for a repo whose head-of-line job is
  already locked.
* Jobs of *different* repos (in practice, different projects) may run in
  parallel (across multiple worker processes / hosts) — each project is
  effectively its own pipeline.

Run modes::

    # cron: claim and process a single job, then exit
    python manage.py run_claude_worker --once

    # daemon: loop forever, polling for work
    python manage.py run_claude_worker --interval 5
"""

import json
import logging
import os
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone as datetime_timezone
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.text import slugify

from core.models import (
    ClaudeCredentialSource,
    ClaudeQueueJob,
    ClaudeQueueJobAuthMode,
    ClaudeQueueJobKind,
    ClaudeQueueJobStatus,
    ClaudeQueueReviewVerdict,
    ExternalIssueKind,
    ExternalIssueMapping,
    ItemStatus,
)
from core.services.claude_queue.branch import (
    get_default_branch,
    is_epic_branch,
    resolve_base_branch,
)
from core.services.claude_queue.credentials import (
    MissingClaudeCredential,
    MissingOpenAICredential,
    resolve_claude_credential,
    resolve_openai_credential,
)
from core.services.claude_queue.providers import DEFAULT_PROVIDER, get_provider
from core.services.claude_queue.providers.base import save_progress
from core.services.claude_queue.providers.claude import ALLOWED_TOOLS  # noqa: F401
from core.services.claude_queue.prompt_context import (
    build_clarifications_section,
    build_open_questions_section,
)
from core.services.claude_queue.epic import can_start, sub_issue_position
from core.services.claude_queue.review_apply import apply_review_result
from core.services.claude_queue.review import (
    build_review_prompt,
    parse_review_verdict,
)
from core.services.claude_queue.readiness import (
    apply_readiness_result,
    build_readiness_prompt,
    parse_readiness_verdict,
)
from core.services.claude_queue.triage import (
    apply_triage_result,
    build_triage_prompt,
    build_triage_rag_context,
    parse_triage_verdict,
)

logger = logging.getLogger(__name__)

# Default wall-clock budget for a single Claude invocation (120 minutes). A hung
# job must not block its project lane forever.
DEFAULT_TIMEOUT_SECONDS = 120 * 60

# Watchdog: if no stream event arrives for this long, SIGINT the Claude process.
# A known stdout-buffering bug means the stream can fall silent while Claude is
# still alive, so "done" is decided by process exit + result event — not by
# stream silence — but a truly stuck run still needs a nudge. Paused while a
# tool call is in flight: a long foreground test run is silent by nature.
DEFAULT_IDLE_TIMEOUT_SECONDS = 5 * 60

# Upper bound for ``gh pr checks --watch`` on a sub-issue PR before the worker
# gives up and stops the epic chain. Generous: this is CI wall-clock time, and
# the job's own budget only covers the Claude run.
CHECKS_TIMEOUT_SECONDS = 45 * 60

# Right after the final push / ``gh pr ready`` GitHub may not have registered
# any check run yet, and ``gh pr checks`` then reports "no checks". Ask again a
# few times before concluding the repo really has no CI — not a retry of a
# failure, just waiting for the checks to exist.
NO_CHECKS_ATTEMPTS = 4
NO_CHECKS_WAIT_SECONDS = 20

# After a watchdog SIGINT, give Claude this long to emit its final result event
# and exit cleanly before escalating to SIGKILL.
INTERRUPT_GRACE_SECONDS = 30

# Default poll interval for daemon mode.
DEFAULT_INTERVAL_SECONDS = 5

# A running job whose start is older than ``timeout + STALE_BUFFER`` is treated
# as orphaned during crash recovery: a live worker would have enforced the
# timeout itself, so if the job is still "running" its supervisor is gone.
# WAITING_LIMIT jobs are excluded from recovery (they are not "running").
STALE_BUFFER_SECONDS = 60

# How long to park a subscription-limited job when the CLI does not tell us when
# the quota resets. The job is re-claimed after this backoff and simply retries;
# if the limit still holds it parks again. Kept modest so a rollover that
# happened in the meantime is picked up promptly rather than slept through.
DEFAULT_LIMIT_BACKOFF_SECONDS = 15 * 60

# Substrings (checked case-insensitively) in a run's final result text that
# suggest Claude parked the work on a background/wait mechanism instead of
# actually finishing — the headless equivalent of a blocked question it had
# no channel to ask. Not a defect to suppress: a signal that a human should
# look at the run before it is trusted as "done".
BACKGROUND_MARKERS = (
    'background',
    'im hintergrund',
    'hintergrundprozess',
    'hintergrundtask',
    'wakeup',
    'wake up',
    'aufwecken',
    'scheduled',
    'eingeplant',
    "i'll wait",
    'ich warte',
    'i will wait',
    'want me to',
    'soll ich',
    'sag mir bescheid',
    'let me know',
    'lass es mich wissen',
    'should i proceed',
    'soll ich fortfahren',
)

# Headless counterpart to FOREGROUND_ONLY_ENV: even with backgrounding off,
# Claude must not end its turn announcing it will "come back later" — there is
# no later in a ``-p`` run. Long suites are better narrowed than parked.
FOREGROUND_INSTRUCTIONS = (
    "Du läufst headless: Sobald du deine Antwort beendest, endet der Prozess "
    "und niemand wartet auf Hintergrundprozesse. Führe deshalb alle Befehle "
    "(insbesondere Tests) im Vordergrund aus und warte ihr Ergebnis ab, bevor "
    "du fortfährst. Plane keine Wakeups und beende nie mit „ich melde mich, "
    "wenn …“. Ist die volle Test-Suite zu lang, führe gezielt die Tests der "
    "betroffenen Module aus und nenne das Ergebnis im PR-Body."
)

# Fixed line Claude puts on its own in its final answer when tests it ran are
# red. Claude reports its own test results (see CLAUDE.md); this line is how
# that report reaches the worker in a form it can act on without parsing prose:
# the run is flagged "Ggf. unvollständig", so its PR stays a draft and an epic
# chain stops instead of merging a red layer.
TESTS_RED_MARKER = 'TESTS ROT'
TESTS_RED_LINE = re.compile(rf'^\s*{TESTS_RED_MARKER}\s*$', re.IGNORECASE | re.MULTILINE)

TEST_RESULT_INSTRUCTIONS = (
    "Führe die Tests der betroffenen Module aus und dokumentiere das Ergebnis "
    "unter „## Test-Hinweise“. Schlagen Tests fehl, die durch deine Änderung "
    "rot sind oder die du nicht grün bekommst, nenne sie dort und beende deine "
    f"Schlussantwort mit einer eigenen Zeile `{TESTS_RED_MARKER}`. Fehlschläge, "
    "die nachweislich schon auf dem Basis-Branch bestehen, nennst du ebenfalls, "
    "sie gelten aber nicht als rot."
)

# Commit-message convention (#1076). Sub-issue PRs squash-merge into the epic
# branch, so each sub-issue becomes exactly one commit on it — and that commit's
# subject is all the final epic PR shows for a whole layer. Carrying the Agira id
# is what keeps that PR reviewable commit-for-commit instead of a wall of
# untraceable squashes.
COMMIT_MESSAGE_INSTRUCTIONS = (
    "Verwende Conventional-Commit-Messages mit der Agira-ID im Scope, z. B. "
    "`feat(#{item_id}): …` oder `fix(#{item_id}): …`, damit der Epic-PR "
    "commit-für-commit nachvollziehbar bleibt."
)

# Fixed PR body sections Claude must write into PR_BODY_FILE. Literal headings
# so the resulting PR bodies are uniform and cleanly chunkable for the
# Weaviate RAG index.
PR_BODY_FILE_INSTRUCTIONS = (
    "Schließe deine Arbeit ab, indem du einen PR-Text in die Datei unter "
    "`$PR_BODY_FILE` schreibst. Verwende GENAU die vorgegebene "
    "Markdown-Struktur (Überschriften wörtlich: `## Zusammenfassung`, "
    "`## Änderungen`, `## Warum / Entscheidungen`, `## Test-Hinweise`; keine "
    "zusätzlichen H2). Nur inhaltlicher PR-Text — kein Prozess-Geplauder, "
    "keine Commit-Hashes, kein „Committed as\". Nenne unter „## Warum / "
    "Entscheidungen\" ausdrücklich auch bewusst verworfene Alternativen im "
    "Format „nicht X, weil Y\"."
)


class _SubscriptionLimitWait(Exception):
    """Raised internally when a run hit the subscription limit and must wait.

    Carries the (optional) quota reset time and a short human detail so the
    caller can park the job in ``WAITING_LIMIT`` with a meaningful note instead
    of failing it. Never propagates out of ``process_job``.
    """

    def __init__(self, reset_at=None, detail=''):
        super().__init__(detail or 'subscription usage limit reached')
        self.reset_at = reset_at
        self.detail = detail


class Command(BaseCommand):
    #: Coding-agent CLI behind the worker; resolved per job from
    #: ``job.provider`` in ``process_job`` (default ``claude``). Everything
    #: CLI-specific goes through it.
    provider = get_provider(DEFAULT_PROVIDER)

    help = (
        'Claim and run queued Claude Code jobs. Enforces at-most-one running '
        'job per repo (github_owner/github_repo). Runnable as a cron (--once) '
        'or a loop daemon.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='Claim and process a single job (or none), then exit. Ideal for cron.',
        )
        parser.add_argument(
            '--interval',
            type=float,
            default=DEFAULT_INTERVAL_SECONDS,
            help=f'Daemon poll interval in seconds when idle (default: {DEFAULT_INTERVAL_SECONDS}).',
        )
        parser.add_argument(
            '--timeout',
            type=int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f'Per-job wall-clock timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).',
        )
        parser.add_argument(
            '--idle-timeout',
            type=int,
            default=DEFAULT_IDLE_TIMEOUT_SECONDS,
            help=f'Seconds without a stream event before the watchdog interrupts '
                 f'the Claude process (default: {DEFAULT_IDLE_TIMEOUT_SECONDS}).',
        )
        parser.add_argument(
            '--skip-recovery',
            action='store_true',
            help='Do not run crash recovery of orphaned running jobs at startup.',
        )

    def handle(self, *args, **options):
        self._stop = False
        self._configure_unbuffered_output()
        once = options['once']
        interval = options['interval']
        timeout = options['timeout']
        idle_timeout = options['idle_timeout']

        self.stdout.write(self.style.SUCCESS(
            f"Claude worker starting on {socket.gethostname()} (pid {os.getpid()})"
        ))

        if not options['skip_recovery']:
            self.recover_orphans(timeout)

        if once:
            # Before claiming: a chain whose current layer landed since the last
            # run has a next layer to release, and releasing it is what makes it
            # claimable below (#1079).
            self.advance_epics()
            job = self.claim_next_job()
            if job is None:
                self.stdout.write("No eligible job to claim.")
            else:
                self.process_job(job, timeout, idle_timeout)
            return

        # Daemon mode: loop until a termination signal arrives.
        self._install_signal_handlers()
        self.stdout.write(f"Entering daemon loop (poll interval {interval}s). Ctrl-C to stop.")
        while not self._stop:
            self.advance_epics()
            job = self.claim_next_job()
            if job is None:
                # Nothing claimable right now — sleep, but stay responsive to signals.
                self._interruptible_sleep(interval)
                continue
            self.process_job(job, timeout, idle_timeout)
        self.stdout.write(self.style.SUCCESS("Claude worker stopped."))

    # ------------------------------------------------------------------ #
    # Claiming
    # ------------------------------------------------------------------ #
    def claim_next_job(self):
        """Atomically claim the next eligible job and mark it ``running``.

        Eligible = the oldest *pending, unblocked* job of a repo (the project's
        ``github_owner``/``github_repo``) that currently has no ``running`` job.
        "Pending" means a ``queued`` job, or a ``waiting_limit`` job whose quota
        reset time has passed (or is unknown) — the latter is how a run parked on
        a subscription limit is resumed automatically. "Unblocked" means the
        item's predecessors inside its epic have merged (#1076). Returns the
        claimed job (already committed as running) or ``None`` if nothing is
        claimable.
        """
        with transaction.atomic():
            now = timezone.now()
            # A job is claimable if it is freshly queued, or a waiting-for-quota
            # job whose reset time has arrived (unknown reset ⇒ due now, guarded
            # by the default backoff written at park time).
            pending = (
                Q(status=ClaudeQueueJobStatus.QUEUED)
                | Q(status=ClaudeQueueJobStatus.WAITING_LIMIT, limit_reset_at__isnull=True)
                | Q(status=ClaudeQueueJobStatus.WAITING_LIMIT, limit_reset_at__lte=now)
            )

            # Sub-issues of an epic must run strictly in ``epic_order``: a
            # layer started before its foundation merged is how an agent ends
            # up inventing a mock for the missing part and shipping a green PR
            # built on a prop. Blocked jobs stay ``queued`` and are simply not
            # claimable yet — the merge of the predecessor unblocks them on a
            # later poll, with no intervention.
            #
            # Excluded from the head-of-line subquery below as well, not just
            # from the candidates: otherwise a blocked job that happens to be
            # its repo's oldest would mask every claimable job behind it.
            blocked_ids = self._blocked_job_ids(pending)

            # Repos that already have a running job are off-limits. Keyed on
            # repo identity, not project_id: two projects configured with the
            # same github_owner/github_repo must not run at once either, since
            # they would share the same checkout directory (see
            # _prepare_checkout).
            busy_repos = ClaudeQueueJob.objects.filter(
                status=ClaudeQueueJobStatus.RUNNING,
                project__github_owner=OuterRef('project__github_owner'),
                project__github_repo=OuterRef('project__github_repo'),
            )

            # Restrict candidates to the head-of-line (oldest) pending job of each
            # repo. Without this, skip_locked could hand a second worker the
            # *second*-oldest pending job of a repo whose oldest is locked,
            # breaking the one-per-repo rule.
            older = ClaudeQueueJob.objects.filter(
                pending,
                project__github_owner=OuterRef('project__github_owner'),
                project__github_repo=OuterRef('project__github_repo'),
            ).exclude(pk__in=blocked_ids).filter(
                Q(created_at__lt=OuterRef('created_at'))
                | Q(created_at=OuterRef('created_at'), pk__lt=OuterRef('pk'))
            )

            candidates = (
                ClaudeQueueJob.objects
                .filter(pending)
                .exclude(pk__in=blocked_ids)
                .annotate(_is_busy=Exists(busy_repos))
                .filter(_is_busy=False)
                .annotate(_has_older=Exists(older))
                .filter(_has_older=False)
                .order_by('created_at', 'pk')
            )
            # Row-lock the candidate so peers skip it. skip_locked is what makes
            # concurrent workers pick disjoint rows; fall back gracefully on
            # backends (e.g. sqlite in tests) that lack these features.
            if connection.features.has_select_for_update:
                lock_kwargs = {}
                if connection.features.has_select_for_update_skip_locked:
                    lock_kwargs['skip_locked'] = True
                candidates = candidates.select_for_update(**lock_kwargs)

            job = candidates.first()

            if job is None:
                return None

            # Take ownership *before* the long-running part, and commit it with
            # this transaction so the row is visibly ``running`` to peers. Clear
            # any waiting-quota marker: this is a fresh attempt from now on.
            job.worker_host = socket.gethostname()
            job.worker_pid = os.getpid()
            job.limit_reset_at = None
            job.transition_to(ClaudeQueueJobStatus.RUNNING)

        self.stdout.write(self.style.SUCCESS(
            f"Claimed job #{job.pk} (project {job.project_id}, item {job.item_id})"
        ))
        return job

    def _blocked_job_ids(self, pending):
        """Ids of pending chain entries whose predecessor has not merged (#1076, #1109).

        The block is decided on the **job** now (``parent_job`` set), not on the
        item's ``parent`` alone. Keying it on the item hierarchy was the #1109
        bug: a sub-issue enqueued *standalone* (``parent_job=None``) has an item
        with a parent, so it matched here and ``can_start`` stayed False forever
        — but no epic node existed to ever release it, so it sat in ``queued``
        indefinitely, indistinguishable from a claimable job. Such a standalone
        run is now rejected or attached to a chain at enqueue time (see
        ``enqueue.SubIssueOutsideEpic``); the claim gate concerns itself only
        with genuine chain entries, so the queue's chain and the item hierarchy
        can no longer disagree about what "belongs to an epic" means.

        For a queue of standalone jobs this is one extra, empty query.
        """
        chain_jobs = (
            ClaudeQueueJob.objects
            .filter(pending, parent_job__isnull=False)
            .select_related('item', 'item__parent')
        )
        return [job.pk for job in chain_jobs if not can_start(job.item)]

    # ------------------------------------------------------------------ #
    # Processing
    # ------------------------------------------------------------------ #
    def process_job(self, job, timeout, idle_timeout=DEFAULT_IDLE_TIMEOUT_SECONDS):
        """Run a claimed job to a terminal state (done/failed).

        Prepares the checkout, opens the draft PR up front, runs Claude under a
        wall-clock timeout + idle watchdog, and persists the result fields. Any
        failure (setup, timeout, non-zero exit, ``is_error`` result) drives the
        job to ``failed`` with diagnostics and releases the item so it does not
        starve in ``Working``.

        Claude is asked to write the PR body text into ``PR_BODY_FILE`` — a file
        outside the checkout (so ``reset --hard``/``clean -fd`` can't touch it
        and Claude can't accidentally commit it). It is created empty up front
        and removed again once the job reaches a terminal state.

        An epic node (#1079) never gets here: it has no item to implement, so
        it takes the short orchestration path instead of a CLI run.
        """
        try:
            self.provider = get_provider(job.provider)
        except ValueError as exc:
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(f"Job #{job.pk} rejected: {exc}"))
            return
        if job.is_epic_node:
            self.process_epic_job(job)
            return
        if job.is_review:
            self.process_review_job(job, timeout, idle_timeout)
            return
        if job.is_triage:
            self.process_triage_job(job, timeout, idle_timeout)
            return
        if job.is_readiness:
            self.process_readiness_job(job, timeout, idle_timeout)
            return
        if job.kind != ClaudeQueueJobKind.ISSUE:
            # An outdated worker must not run an unknown kind as an issue run.
            self._fail_job(
                job,
                error=f"Unbekannte Job-Art {job.kind!r} – Job wird abgelehnt "
                      f"(Worker evtl. veraltet).",
            )
            self.stdout.write(self.style.ERROR(
                f"Job #{job.pk} rejected: unknown kind {job.kind!r}"
            ))
            return

        pr_body_file = self._pr_body_file_path(job)
        self._init_pr_body_file(pr_body_file)
        try:
            self._process_job_inner(job, timeout, idle_timeout, pr_body_file)
        finally:
            self._cleanup_pr_body_file(pr_body_file)

    def process_epic_job(self, job):
        """Run the start step of an epic node (#1079).

        Two things happen and no more: the epic branch is materialised, and the
        chain is built and its first layer released. Then the node steps out of
        ``running`` into ``orchestrating`` — it must not keep the repo lane it
        holds while running, because the sub-runs it is now waiting for need
        exactly that lane.

        The branch is created here rather than left to the first sub-run (which
        would create it too, see ``_ensure_base_branch``) so that "the epic has
        started" is a fact on the remote from the first second, not a promise
        that materialises whenever the first layer happens to get claimed.
        """
        from core.services.claude_queue.branch import build_epic_branch_name
        from core.services.claude_queue.orchestration import start_epic

        branch = build_epic_branch_name(job.item)
        try:
            repo_dir = self._prepare_checkout(job)
            self._materialise_epic_branch(job, repo_dir, branch)
            job.branch_name = branch
            job.save(update_fields=['branch_name'])
            self._save_progress(job, f"Epic-Branch {branch} bereit")
            outcome = start_epic(job)
        except Exception as exc:  # noqa: BLE001 — same contract as a failed run
            logger.exception("Epic node #%s failed to start", job.pk)
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(
                f"Epic node #{job.pk} failed to start: {exc}"
            ))
            return

        self.stdout.write(self.style.SUCCESS(
            f"Epic node #{job.pk} orchestrating {branch} ({outcome})"
        ))

    def process_review_job(self, job, timeout, idle_timeout=DEFAULT_IDLE_TIMEOUT_SECONDS):
        """Review the implementation of ``job.item`` read-only (Review 2/6).

        Checks out the PR state (merge commit if merged, else the PR head) in
        the shared repo lane — no branch, commit, push or PR — and runs Claude
        with read-only tools. The verdict is parsed and stored on the job;
        *applying* it is a later layer. The item's status is never touched.
        """
        try:
            self._check_credential(job)
        except (MissingClaudeCredential, MissingOpenAICredential) as exc:
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(
                f"Review job #{job.pk} failed: missing {self.provider.name} credential"
            ))
            return

        item = job.item
        mapping = self._review_pr_mapping(item)
        if mapping is None:
            self._fail_job(
                job,
                error=f"Kein PR-Mapping für Item #{item.id} gefunden – "
                      f"Review nicht möglich.",
            )
            self.stdout.write(self.style.ERROR(
                f"Review job #{job.pk} failed: no PR mapping"
            ))
            return

        try:
            repo_dir = self._prepare_checkout(job)
            diff = self._checkout_pr_state(job, repo_dir, mapping)
            self._write_trust_settings(repo_dir, review=True)
            job.pr_number = mapping.number
            job.pr_url = mapping.html_url
            job.save(update_fields=['pr_number', 'pr_url'])
            self._review_prompt = build_review_prompt(
                item, pr_text=item.pr_description or mapping.pr_body, diff=diff,
                checks=self._pr_checks_summary(job, repo_dir, mapping.number),
            )
            result = self._run_cli_with_auth(job, repo_dir, timeout, idle_timeout, None)
        except _SubscriptionLimitWait as wait:
            self._park_for_limit(job, wait)
            return
        except subprocess.TimeoutExpired:
            self._fail_job(
                job, error=f"Job exceeded the {timeout}s timeout and was terminated."
            )
            self.stdout.write(self.style.ERROR(
                f"Review job #{job.pk} timed out after {timeout}s"
            ))
            return
        except Exception as exc:  # noqa: BLE001 — any setup/launch failure is a job failure
            logger.exception("Failed to run review for job #%s", job.pk)
            self._fail_job(job, error=f"Worker error: {exc}")
            self.stdout.write(self.style.ERROR(f"Review job #{job.pk} failed: {exc}"))
            return
        finally:
            self._review_prompt = None

        if self._is_auth_error(result):
            self._fail_job(job, error=self._auth_error_message(result, job))
            self.stdout.write(self.style.ERROR(
                f"Review job #{job.pk} failed: authentication problem"
            ))
            return

        if result.get('is_error') or result.get('returncode', 0) != 0:
            detail = (
                result.get('result_text')
                or result.get('stderr')
                or f"{self._agent_label()} exited with status {result.get('returncode')}."
            ).strip()
            self._fail_job(job, error=detail or f"{self._agent_label()} reported an error.")
            self.stdout.write(self.style.ERROR(f"Review job #{job.pk} failed"))
            return

        if not result.get('saw_result'):
            self._fail_job(
                job, error=f"{self._agent_label()} exited without emitting a final result event."
            )
            self.stdout.write(self.style.ERROR(
                f"Review job #{job.pk} failed (no result event)"
            ))
            return

        raw = self.provider.review_raw_answer(job, result)
        verdict = parse_review_verdict(raw)
        job.review_report = raw
        job.review_verdict = verdict.verdict
        if verdict.is_unclear:
            job.completion_uncertain = True
            job.completion_uncertain_reason = (
                f"Review-Urteil nicht lesbar: {verdict.error}"
            )
        job.save(update_fields=[
            'review_report', 'review_verdict',
            'completion_uncertain', 'completion_uncertain_reason',
        ])
        try:
            apply_review_result(job)
        except Exception:  # noqa: BLE001 — the verdict stays stored; a human takes over
            logger.exception("Failed to apply review result for job #%s", job.pk)
            job.completion_uncertain = True
            job.completion_uncertain_reason = "Review-Ergebnis konnte nicht angewendet werden"
        job.transition_to(ClaudeQueueJobStatus.DONE)
        self.stdout.write(self.style.SUCCESS(
            f"Review job #{job.pk} done: {verdict.verdict}"
        ))

    def process_triage_job(self, job, timeout, idle_timeout=DEFAULT_IDLE_TIMEOUT_SECONDS):
        """Triage ``job.item`` read-only against the project's trunk.

        Checks out the default branch (``get_default_branch``) in the shared
        repo lane and runs Claude with read-only tools — no branch, commit,
        push or PR. The raw answer and its result are stored on the job and
        then applied to the item (marker, comment, open questions).
        """
        try:
            self._check_credential(job)
        except (MissingClaudeCredential, MissingOpenAICredential) as exc:
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(
                f"Triage job #{job.pk} failed: missing {self.provider.name} credential"
            ))
            return

        item = job.item
        try:
            repo_dir = self._prepare_checkout(job)
            self._write_trust_settings(repo_dir, review=True)
            self._triage_prompt = build_triage_prompt(
                item, build_triage_rag_context(item, user=job.auth_user),
            )
            result = self._run_cli_with_auth(job, repo_dir, timeout, idle_timeout, None)
        except _SubscriptionLimitWait as wait:
            self._park_for_limit(job, wait)
            return
        except subprocess.TimeoutExpired:
            self._fail_job(
                job, error=f"Job exceeded the {timeout}s timeout and was terminated."
            )
            self.stdout.write(self.style.ERROR(
                f"Triage job #{job.pk} timed out after {timeout}s"
            ))
            return
        except Exception as exc:  # noqa: BLE001 — any setup/launch failure is a job failure
            logger.exception("Failed to run triage for job #%s", job.pk)
            self._fail_job(job, error=f"Worker error: {exc}")
            self.stdout.write(self.style.ERROR(f"Triage job #{job.pk} failed: {exc}"))
            return
        finally:
            self._triage_prompt = None

        if self._is_auth_error(result):
            self._fail_job(job, error=self._auth_error_message(result, job))
            self.stdout.write(self.style.ERROR(
                f"Triage job #{job.pk} failed: authentication problem"
            ))
            return

        if result.get('is_error') or result.get('returncode', 0) != 0:
            detail = (
                result.get('result_text')
                or result.get('stderr')
                or f"{self._agent_label()} exited with status {result.get('returncode')}."
            ).strip()
            self._fail_job(job, error=detail or f"{self._agent_label()} reported an error.")
            self.stdout.write(self.style.ERROR(f"Triage job #{job.pk} failed"))
            return

        if not result.get('saw_result'):
            self._fail_job(
                job, error=f"{self._agent_label()} exited without emitting a final result event."
            )
            self.stdout.write(self.style.ERROR(
                f"Triage job #{job.pk} failed (no result event)"
            ))
            return

        raw = self.provider.review_raw_answer(job, result)
        verdict = parse_triage_verdict(raw)
        job.assessment_report = raw
        job.assessment_result = verdict.result
        job.save(update_fields=['assessment_report', 'assessment_result'])
        try:
            apply_triage_result(job)
        except Exception:  # noqa: BLE001 — the answer stays stored; a human takes over
            logger.exception("Failed to apply triage result for job #%s", job.pk)
            job.completion_uncertain = True
            job.completion_uncertain_reason = "Triage-Ergebnis konnte nicht angewendet werden"
            job.save(update_fields=['completion_uncertain', 'completion_uncertain_reason'])
        job.transition_to(ClaudeQueueJobStatus.DONE)
        self.stdout.write(self.style.SUCCESS(
            f"Triage job #{job.pk} done: {verdict.result}"
        ))

    def process_readiness_job(self, job, timeout, idle_timeout=DEFAULT_IDLE_TIMEOUT_SECONDS):
        """Check ``job.item`` for readiness read-only against the project's trunk.

        Checks out the default branch (``get_default_branch``) in the shared
        repo lane and runs Claude with read-only tools — no branch, commit,
        push or PR. The raw answer and its result are stored on the job and
        then applied to the item (marker, comment, open questions, and with
        ``auto_implement_ready`` the implementation job).
        """
        try:
            self._check_credential(job)
        except (MissingClaudeCredential, MissingOpenAICredential) as exc:
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(
                f"Readiness job #{job.pk} failed: missing {self.provider.name} credential"
            ))
            return

        item = job.item
        try:
            repo_dir = self._prepare_checkout(job)
            self._write_trust_settings(repo_dir, review=True)
            self._readiness_prompt = build_readiness_prompt(item)
            result = self._run_cli_with_auth(job, repo_dir, timeout, idle_timeout, None)
        except _SubscriptionLimitWait as wait:
            self._park_for_limit(job, wait)
            return
        except subprocess.TimeoutExpired:
            self._fail_job(
                job, error=f"Job exceeded the {timeout}s timeout and was terminated."
            )
            self.stdout.write(self.style.ERROR(
                f"Readiness job #{job.pk} timed out after {timeout}s"
            ))
            return
        except Exception as exc:  # noqa: BLE001 — any setup/launch failure is a job failure
            logger.exception("Failed to run readiness for job #%s", job.pk)
            self._fail_job(job, error=f"Worker error: {exc}")
            self.stdout.write(self.style.ERROR(f"Readiness job #{job.pk} failed: {exc}"))
            return
        finally:
            self._readiness_prompt = None

        if self._is_auth_error(result):
            self._fail_job(job, error=self._auth_error_message(result, job))
            self.stdout.write(self.style.ERROR(
                f"Readiness job #{job.pk} failed: authentication problem"
            ))
            return

        if result.get('is_error') or result.get('returncode', 0) != 0:
            detail = (
                result.get('result_text')
                or result.get('stderr')
                or f"{self._agent_label()} exited with status {result.get('returncode')}."
            ).strip()
            self._fail_job(job, error=detail or f"{self._agent_label()} reported an error.")
            self.stdout.write(self.style.ERROR(f"Readiness job #{job.pk} failed"))
            return

        if not result.get('saw_result'):
            self._fail_job(
                job, error=f"{self._agent_label()} exited without emitting a final result event."
            )
            self.stdout.write(self.style.ERROR(
                f"Readiness job #{job.pk} failed (no result event)"
            ))
            return

        raw = self.provider.review_raw_answer(job, result)
        verdict = parse_readiness_verdict(raw)
        job.assessment_report = raw
        job.assessment_result = verdict.result
        job.save(update_fields=['assessment_report', 'assessment_result'])
        try:
            apply_readiness_result(job)
        except Exception:  # noqa: BLE001 — the answer stays stored; a human takes over
            logger.exception("Failed to apply readiness result for job #%s", job.pk)
            job.completion_uncertain = True
            job.completion_uncertain_reason = "Readiness-Ergebnis konnte nicht angewendet werden"
            job.save(update_fields=['completion_uncertain', 'completion_uncertain_reason'])
        job.transition_to(ClaudeQueueJobStatus.DONE)
        self.stdout.write(self.style.SUCCESS(
            f"Readiness job #{job.pk} done: {verdict.result}"
        ))

    def _pr_checks_summary(self, job, repo_dir, pr):
        """One line per CI check of PR ``pr`` (``name: state``); '' if unavailable.

        Best effort and display only: ``gh pr checks`` exits non-zero for
        failing/pending checks but still prints the JSON, so the exit code is
        ignored. Never fails the review.
        """
        try:
            proc = self._gh(
                job, ['pr', 'checks', str(pr), '--json', 'name,bucket'], repo_dir,
            )
            data = json.loads(proc.stdout or '[]')
            labels = {'pass': 'grün', 'fail': 'ROT', 'pending': 'läuft', 'skipping': 'übersprungen', 'cancel': 'abgebrochen'}
            return '\n'.join(
                f"- {c.get('name', '?')}: {labels.get(c.get('bucket'), c.get('bucket') or '?')}"
                for c in data if isinstance(c, dict)
            )
        except Exception:  # noqa: BLE001 — optional context only
            logger.warning("Could not read CI checks of PR #%s", pr, exc_info=True)
            return ''

    @staticmethod
    def _review_pr_mapping(item):
        """The PR to review: the merged one if any, else the newest."""
        mappings = list(
            ExternalIssueMapping.objects.filter(item=item, kind=ExternalIssueKind.PR)
            .order_by('-number')
        )
        for mapping in mappings:
            if mapping.merge_commit_sha:
                return mapping
        return mappings[0] if mappings else None

    def _checkout_pr_state(self, job, repo_dir, mapping):
        """Detach the checkout at the PR state and return the PR diff.

        Merged PR: the merge commit, diffed against its first parent. Open PR:
        its head (fetched via ``refs/pull``), diffed against the base branch —
        the epic branch for a sub-issue. Detached HEAD only: nothing here
        creates a branch, a commit or a push.
        """
        sha = (mapping.merge_commit_sha or '').strip()
        if sha:
            self._git(['checkout', '--detach', sha], cwd=repo_dir)
            return self._git(['diff', f'{sha}^1', sha], cwd=repo_dir)

        self._git(['fetch', 'origin', f'pull/{mapping.number}/head'], cwd=repo_dir)
        self._git(['checkout', '--detach', 'FETCH_HEAD'], cwd=repo_dir)
        head = self._git(['rev-parse', 'HEAD'], cwd=repo_dir).strip()
        base = resolve_base_branch(job.item)
        return self._git(['diff', f'origin/{base}...{head}'], cwd=repo_dir)

    def advance_epics(self):
        """Let every orchestrating epic node act on what the queue now knows.

        This — not a GitHub webhook — is what drives a chain: the poll that
        already looks for claimable work also asks each epic whether its
        current layer finished cleanly enough to release the next one.
        """
        from core.services.claude_queue.orchestration import advance_all_epics

        try:
            return advance_all_epics()
        except Exception:  # noqa: BLE001 — never let orchestration stop claiming
            logger.exception("Advancing epic chains failed")
            return 0

    def _process_job_inner(self, job, timeout, idle_timeout, pr_body_file):
        try:
            # Credential check first: a job whose user has no credential for the
            # chosen mode must fail with that reason, not silently on the other
            # mode — and before a checkout and an empty PR exist for it (#1083).
            self._check_credential(job)
        except (MissingClaudeCredential, MissingOpenAICredential) as exc:
            self._fail_job(job, error=str(exc))
            self.stdout.write(self.style.ERROR(
                f"Job #{job.pk} failed: missing {self.provider.name} credential"
            ))
            return

        try:
            repo_dir = self._prepare_checkout(job)
            branch, bootstrap_sha = self._create_branch_and_pr(job, repo_dir)
            result = self._run_cli_with_auth(job, repo_dir, timeout, idle_timeout, pr_body_file)
        except _SubscriptionLimitWait as wait:
            # Not a failure: the subscription quota is exhausted. Park the job
            # until the rollover — it will be re-claimed automatically — and
            # leave the item in ``Working`` (it is still being worked on).
            self._park_for_limit(job, wait)
            return
        except subprocess.TimeoutExpired:
            error = f"Job exceeded the {timeout}s timeout and was terminated."
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(f"Job #{job.pk} timed out after {timeout}s"))
            return
        except Exception as exc:  # noqa: BLE001 — any setup/launch failure is a job failure
            logger.exception("Failed to run Claude for job #%s", job.pk)
            error = f"Worker error: {exc}"
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(f"Job #{job.pk} failed: {exc}"))
            return

        # Claude is told to commit its own work but may stop short of it (ran
        # out of turns, misjudged its own completion, ...). Rescue anything
        # left in the working tree before the next job's checkout reset would
        # discard it, then push whatever ended up on the branch. Best-effort:
        # Claude may already have committed and pushed, or produced nothing.
        self._commit_uncommitted_work(repo_dir, job)
        self._push_branch(repo_dir, branch)

        if self._is_auth_error(result):
            # A broken/expired credential never fixes itself by waiting — fail
            # the job with an actionable message instead of parking it.
            error = self._auth_error_message(result, job)
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(
                f"Job #{job.pk} failed: authentication problem"
            ))
            return

        if result.get('is_error') or result.get('returncode', 0) != 0:
            detail = (
                result.get('result_text')
                or result.get('stderr')
                or f"{self._agent_label()} exited with status {result.get('returncode')}."
            ).strip()
            error = detail or f"{self._agent_label()} reported an error."
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(f"Job #{job.pk} failed"))
            return

        if not result.get('saw_result'):
            # Process exited 0 but never emitted a result event — treat as a
            # failure so it is not silently marked done.
            error = f"{self._agent_label()} exited without emitting a final result event."
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(f"Job #{job.pk} failed (no result event)"))
            return

        if self._is_empty_diff(repo_dir, bootstrap_sha):
            # Still no diff even after the rescue-commit attempt above: this is
            # a genuine empty run, not a bookkeeping accident. It must not look
            # like a clean "done" — that is exactly the failure mode (an
            # empty PR merged on the strength of an unrelated success body)
            # this check exists to prevent.
            error = f"Kein Code committet – {self._agent_label()} hat keine Änderungen geliefert."
            job.completion_uncertain = True
            job.completion_uncertain_reason = (
                "Leerer PR: keine Änderungen über den Start-Commit hinaus "
                "(auch nach automatischem Rettungscommit-Versuch)."
            )
            self._fail_job(job, error=error)
            self._update_pr_body(job, error=error)
            self.stdout.write(self.style.ERROR(
                f"Job #{job.pk} failed: no code committed (empty diff)"
            ))
            return

        uncertain_reason = self._detect_completion_uncertain(
            repo_dir, bootstrap_sha, result.get('result_text')
        )
        if uncertain_reason:
            job.completion_uncertain = True
            job.completion_uncertain_reason = uncertain_reason

        self._update_pr_body(
            job, summary=result.get('result_text'), pr_body_file=pr_body_file,
            uncertain_reason=uncertain_reason,
        )
        base = resolve_base_branch(job.item)
        if uncertain_reason:
            # #1115: a completion-uncertain run must not *look* like a clean
            # success. The up-front PR is opened as a draft precisely so a
            # half-finished run never reads as review-ready — flipping it ready
            # here (as a clean run does) would defeat that guard and leave a
            # headless-blocked run indistinguishable from a done one at the PR
            # level. So keep it a draft: the DONE+completion_uncertain job stays
            # flagged in the queue, and the PR stays visibly unfinished on GitHub
            # until a human has looked at it. In an epic it is also never
            # merged: the chain stops here and the epic says why.
            job.transition_to(ClaudeQueueJobStatus.DONE)
            if is_epic_branch(base):
                self._block_epic(
                    job,
                    f"Sub-Issue #{job.item_id}: Ergebnis unklar – PR #{job.pr_number} "
                    f"bleibt Draft, Kette angehalten ({uncertain_reason})",
                )
            self.stdout.write(self.style.WARNING(
                f"Job #{job.pk} done, but completion uncertain — PR left as draft "
                f"for manual review: {uncertain_reason}"
            ))
        elif is_epic_branch(base):
            self._integrate_into_epic(job, repo_dir, base)
        else:
            # Work is done and clean: flip the up-front draft PR to ready for
            # review (#1114) so no manual `gh pr ready` is needed before the
            # human review + merge.
            self._mark_pr_ready(job, repo_dir)
            job.transition_to(ClaudeQueueJobStatus.DONE)
            self.stdout.write(self.style.SUCCESS(f"Job #{job.pk} done"))

    # ------------------------------------------------------------------ #
    # Checkout preparation
    # ------------------------------------------------------------------ #
    def _prepare_checkout(self, job):
        """Ensure a clean checkout of the project's repo under REPO_BASE_DIR.

        Clones on first use, otherwise fetches and hard-resets to the project's
        default branch (``origin/<default_branch>``, ``main`` or e.g. ``master``)
        so each job starts from a known-clean base. Returns the checkout path.
        The worker edits here, never in the app directory.
        """
        project = job.project
        repo = (project.github_repo or '').strip()
        if not repo:
            raise ValueError(
                f"Project '{project.name}' has no github_repo configured."
            )

        base = Path(settings.REPO_BASE_DIR)
        repo_dir = base / repo

        if (repo_dir / '.git').is_dir():
            self._git(['fetch', 'origin', '--prune'], cwd=str(repo_dir))
        else:
            base.mkdir(parents=True, exist_ok=True)
            clone_url = self._clone_url(project)
            # Never leak the token in stdout/logs.
            self.stdout.write(f"  Cloning {project.github_owner}/{repo} …")
            self._git(['clone', clone_url, str(repo_dir)], cwd=str(base))

        trunk = get_default_branch(project)
        # A previously aborted worker can leave a dirty tree, a half-done
        # merge/rebase/cherry-pick or untracked files behind; any of them makes
        # the checkout below fail. Wipe them first, before every new job.
        for abort in (['merge', '--abort'], ['rebase', '--abort'],
                      ['cherry-pick', '--abort']):
            try:
                self._git(abort, cwd=str(repo_dir))
            except Exception:  # nothing to abort — expected
                pass
        self._git(['reset', '--hard'], cwd=str(repo_dir))
        self._git(['clean', '-fd'], cwd=str(repo_dir))
        self._git(['checkout', trunk], cwd=str(repo_dir))
        self._git(['reset', '--hard', f'origin/{trunk}'], cwd=str(repo_dir))
        self._git(['clean', '-fd'], cwd=str(repo_dir))
        self._write_trust_settings(repo_dir)
        return str(repo_dir)

    @staticmethod
    def _github_token():
        """The token every GitHub access of the worker uses — clone, REST and ``gh``."""
        from core.models import GitHubConfiguration

        return GitHubConfiguration.load().github_token

    def _clone_url(self, project):
        """Build an authenticated https clone URL for the project's repo."""
        token = self._github_token()
        owner = project.github_owner
        repo = project.github_repo
        host = 'github.com'
        if token:
            return f"https://x-access-token:{token}@{host}/{owner}/{repo}.git"
        return f"https://{host}/{owner}/{repo}.git"

    def _write_trust_settings(self, repo_dir, review=False):
        """Let the provider write its trust/permission files into the checkout."""
        self.provider.prepare_checkout(repo_dir, review=review)

    # ------------------------------------------------------------------ #
    # Branch + PR (the up-front trick)
    # ------------------------------------------------------------------ #
    def _create_branch_and_pr(self, job, repo_dir):
        """Cut ``fix/{item-slug}`` off the item's base, empty commit, push, PR.

        The base is ``main`` for a standalone item and the parent's epic branch
        for a sub-issue (#1076) — see ``_ensure_base_branch``. The PR is opened
        *before* Claude runs and its reference is written to the job + an
        ``ExternalIssueMapping`` (Kind=PR) immediately, so it stays
        deterministic regardless of what Claude does. Returns ``(branch,
        bootstrap_sha)`` — the latter is the empty bootstrap commit's SHA, used
        after the run to detect an empty PR (see ``_detect_completion_uncertain``).
        """
        item = job.item
        branch = self._branch_name(item)
        base = self._ensure_base_branch(job, repo_dir)

        # The base ref is local and current at this point: ``main`` from the
        # checkout reset, an epic branch from ``_ensure_base_branch``.
        self._git(['checkout', '-B', branch, base], cwd=repo_dir)
        self._git(
            ['commit', '--allow-empty', '-m',
             f"chore: start Claude work on item #{item.id}"],
            cwd=repo_dir,
        )
        bootstrap_sha = self._git(['rev-parse', 'HEAD'], cwd=repo_dir).strip()
        self._git(
            ['push', '--force-with-lease', '-u', 'origin', branch],
            cwd=repo_dir,
        )

        job.branch_name = branch
        job.save(update_fields=['branch_name'])

        self._open_pr(job, branch, repo_dir, base)
        return branch, bootstrap_sha

    def _branch_name(self, item):
        """Deterministic, collision-free branch name for an item."""
        slug = slugify(item.title)[:50].strip('-')
        return f"fix/{slug}-{item.id}" if slug else f"fix/item-{item.id}"

    def _ensure_base_branch(self, job, repo_dir):
        """Materialise the branch this job's work branch is cut from (#1076).

        Returns a *local* ref name, already checked out and current.

        For an item without a parent this is plain ``main`` — the checkout was
        just hard-reset to ``origin/<default branch>``, so there is nothing to do and the
        pre-#1076 path is bit-for-bit unchanged.

        For a sub-issue it is the parent's epic branch, which is created here
        on first use (nobody creates it up front) and otherwise brought up to
        date with ``main`` before the sub-issue branches off it. Pulling
        ``main`` in *now* rather than later is what keeps each layer starting
        from the newest foundation instead of accumulating drift across a
        chain that may run for days.
        """
        base = resolve_base_branch(job.item)
        trunk = get_default_branch(job.project)
        if base == trunk:
            return trunk
        return self._materialise_epic_branch(job, repo_dir, base)

    def _materialise_epic_branch(self, job, repo_dir, base):
        """Create or refresh epic branch ``base`` locally and on the remote.

        Split out of ``_ensure_base_branch`` because the epic node's start step
        (#1079) needs exactly this and nothing else: the node has no work
        branch to cut and no PR to open, it just has to make sure the branch
        its chain will target exists before releasing the first layer.
        """
        trunk = get_default_branch(job.project)
        if self._remote_branch_exists(repo_dir, base):
            self._git(['checkout', '-B', base, f'origin/{base}'], cwd=repo_dir)
            try:
                self._git(
                    ['merge', '--no-edit', f'origin/{trunk}'],
                    cwd=repo_dir,
                )
            except RuntimeError as exc:
                # A conflict between main and the epic branch needs a human;
                # continuing would silently build the next layer on a stale
                # base. Abort the half-done merge so the checkout stays usable.
                self._git(['merge', '--abort'], cwd=repo_dir)
                raise RuntimeError(
                    f"Epic-Branch '{base}' konnte nicht mit "
                    f"'{trunk}' zusammengeführt werden: {exc}"
                ) from exc
            self._save_progress(job, f"Epic-Branch {base} auf main-Stand gebracht")
        else:
            self._git(
                ['checkout', '-B', base, f'origin/{trunk}'],
                cwd=repo_dir,
            )
            self._save_progress(job, f"Epic-Branch {base} angelegt")

        self._git(['push', '-u', 'origin', base], cwd=repo_dir)
        return base

    def _remote_branch_exists(self, repo_dir, branch):
        """True if ``origin/<branch>`` exists in the (freshly fetched) checkout."""
        output = self._git(
            ['ls-remote', '--heads', 'origin', branch], cwd=repo_dir,
        )
        return bool(output.strip())

    def _open_pr(self, job, branch, repo_dir, base=None):
        """Open the PR and record it on the job + ExternalIssueMapping.

        Always a **draft**, whatever the base: a run that breaks off half-way
        must never leave a PR that reads as finished — and against an epic
        branch, never one that could be merged. What happens to the PR once
        the run is clean depends on the base (see ``_process_job_inner``):
        ``main`` waits for a human, an epic branch is merged by the worker.

        A retried job reuses the exact same deterministic branch name as its
        earlier attempt (``_branch_name`` is keyed on the item, not the job),
        so an earlier attempt may already have a PR open on it. Checking for
        that PR up front makes retries idempotent instead of hitting GitHub's
        422 "A pull request already exists for ..." on every re-run.

        If creation still races and hits that 422 (or any other API error),
        re-check for an existing PR before falling back to ``gh pr list
        --head`` and finally giving up.
        """
        from core.services.github.service import GitHubService

        service = GitHubService()
        base = base or get_default_branch(job.project)

        mapping = self._find_existing_pr(job, branch, service)
        reused = mapping is not None

        if mapping is None:
            try:
                mapping = service.create_draft_pr_for_item(
                    job.item,
                    branch_name=branch,
                    base=base,
                    title=job.item.title,
                    body=self._pr_body(job, base),
                    draft=True,
                )
            except Exception as exc:  # noqa: BLE001 — a retry may hit an already-open PR
                logger.warning(
                    "PR API call failed for job #%s (%s); looking for an "
                    "existing PR on %s",
                    job.pk, exc, branch,
                )
                mapping = (
                    self._find_existing_pr(job, branch, service)
                    or self._pr_from_gh_fallback(job, branch, repo_dir)
                )
                if mapping is None:
                    raise
                reused = True

        self._apply_pr_mapping(job, mapping, reused=reused)

    # ------------------------------------------------------------------ #
    # Epic integration (worker merges sub-issue PRs itself)
    # ------------------------------------------------------------------ #
    def _integrate_into_epic(self, job, repo_dir, base):
        """Merge a clean sub-issue PR into its epic branch, then release the chain.

        Done here, deterministically, and not by Claude: a merge is a
        decision on facts (base, checks, mergeability) the worker can read for
        itself, and the next layer must not start until it really happened.
        Not GitHub auto-merge either — that needs branch protection with
        required checks on ``feature/*``, which the epic branches deliberately
        do not have.

        The job stays ``running`` until everything below is through, which is
        what keeps the merge webhook and the poll sweep from releasing the
        next layer, or opening the epic PR, while the worker is still at it.

        Any stop — red or missing checks, a conflict, a failed merge — fails
        the job with the reason, which halts the chain and marks the epic
        blocked. There is no retry: a human looks first.
        """
        from core.services.claude_queue.epic import is_last_open_sub_issue
        from core.services.claude_queue.orchestration import after_sub_integrated

        error = self._merge_sub_pr(job, repo_dir, base)
        if error:
            self._fail_job(job, error=f"Integration in {base} gestoppt: {error}")
            self.stdout.write(self.style.ERROR(
                f"Job #{job.pk} not integrated: {error}"
            ))
            return

        self._save_progress(job, f"PR #{job.pr_number} in {base} gemergt")
        self._record_merge(job)

        if is_last_open_sub_issue(job.item):
            # Last layer: bring the epic branch up to date with main *before*
            # the epic PR exists, so the one human review sees what will
            # actually land. A conflict needs a human, so it ends the epic.
            try:
                self._git(['fetch', 'origin', '--prune'], cwd=repo_dir)
                self._materialise_epic_branch(job, repo_dir, base)
            except RuntimeError as exc:
                job.transition_to(ClaudeQueueJobStatus.DONE)
                self._block_epic(
                    job, f"Epic-PR nicht angelegt: {exc}", fail=True,
                )
                return

        job.transition_to(ClaudeQueueJobStatus.DONE)
        self.stdout.write(self.style.SUCCESS(
            f"Job #{job.pk} done, PR #{job.pr_number} merged into {base}"
        ))
        try:
            after_sub_integrated(job.item)
        except Exception:  # noqa: BLE001 — the next poll sweep advances anyway
            logger.exception("Advancing the epic after job #%s failed", job.pk)

    def _merge_sub_pr(self, job, repo_dir, base):
        """``gh pr ready`` → ``gh pr checks --watch`` → ``gh pr merge``.

        Returns None once the PR is merged, otherwise a short, user-facing
        reason why it was not. Idempotent: a PR found already merged (e.g. a
        recovered run) counts as merged.
        """
        pr = job.pr_number
        if not pr:
            return "Kein PR am Job hinterlegt."

        info, err = self._gh_json(
            job,
            ['pr', 'view', str(pr), '--json', 'state,isDraft,baseRefName,mergeable'],
            repo_dir,
        )
        if err:
            return f"PR #{pr} konnte nicht gelesen werden: {err}"
        if info.get('baseRefName') != base:
            # Never merge on an assumption: only a PR that really targets the
            # epic branch is the worker's to merge.
            return (
                f"PR #{pr} zielt auf '{info.get('baseRefName')}' statt auf "
                f"den Epic-Branch '{base}'."
            )
        if info.get('state') == 'MERGED':
            return None
        if info.get('state') != 'OPEN':
            return f"PR #{pr} ist nicht offen ({info.get('state')})."
        if info.get('mergeable') == 'CONFLICTING':
            return f"Merge-Konflikt: PR #{pr} lässt sich nicht konfliktfrei in '{base}' mergen."

        if info.get('isDraft'):
            proc = self._gh(job, ['pr', 'ready', str(pr)], repo_dir)
            if proc.returncode != 0:
                return f"`gh pr ready` fehlgeschlagen: {self._gh_message(proc)}"

        error = self._wait_for_checks(job, repo_dir, pr)
        if error:
            return error

        self._save_progress(job, f"CI grün – merge PR #{pr} in {base}")
        proc = self._gh(job, ['pr', 'merge', str(pr), '--squash', '--delete-branch'], repo_dir)
        if proc.returncode != 0:
            # gh merges on the server first and cleans up the local branch
            # afterwards; a failed cleanup must not read as a failed merge.
            info, _ = self._gh_json(job, ['pr', 'view', str(pr), '--json', 'state'], repo_dir)
            if info.get('state') != 'MERGED':
                return f"`gh pr merge` fehlgeschlagen: {self._gh_message(proc)}"
        return None

    def _wait_for_checks(self, job, repo_dir, pr):
        """Block until PR ``pr``'s checks finished. None if green, else the reason.

        No checks at all is a stop, not a pass: CI is the only gate between
        the layers of an epic, and a merge without it would stack the next
        layer on something nobody has built.
        """
        self._save_progress(job, f"Warte auf CI-Checks von PR #{pr}")
        for attempt in range(NO_CHECKS_ATTEMPTS):
            try:
                proc = self._gh(
                    job, ['pr', 'checks', str(pr), '--watch', '--fail-fast'],
                    repo_dir, timeout=CHECKS_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired:
                return (
                    f"CI-Checks von PR #{pr} nach {CHECKS_TIMEOUT_SECONDS // 60} "
                    f"Minuten nicht abgeschlossen."
                )
            if proc.returncode == 0:
                return None
            message = self._gh_message(proc)
            if 'no checks reported' not in message.lower():
                return f"CI-Checks von PR #{pr} nicht grün: {message}"
            if attempt + 1 < NO_CHECKS_ATTEMPTS:
                self._sleep(NO_CHECKS_WAIT_SECONDS)
        return (
            f"Keine CI-Checks an PR #{pr} – ohne grüne Checks wird nicht "
            f"automatisch gemergt."
        )

    def _record_merge(self, job):
        """Record the merge now instead of waiting for the webhook.

        Same processing as the webhook (Integrated status, PR description,
        RAG re-index); the webhook arriving later is a no-op. Best-effort: if
        GitHub cannot be read right now, the webhook still delivers it.
        """
        from core.services.github.service import GitHubService

        try:
            GitHubService().apply_pr_state_from_github(job.item, job.pr_number)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not record the merge of PR #%s (job #%s) yet: %s",
                job.pr_number, job.pk, exc,
            )

    def _gh_env(self, job):
        """Environment for a ``gh`` call on ``job``'s repo.

        * ``GH_TOKEN``: the same token clone and REST already use. Without it
          ``gh`` falls back to whatever account happens to be logged in on the
          host (``gh auth login``) — a second credential that may not even see
          the repo (e.g. an organisation that has not approved the GitHub CLI
          app), so a PR exists via REST yet ``gh pr view`` answers "Could not
          resolve to a Repository".
        * ``GH_REPO``: the project's ``github_owner``/``github_repo``, the repo
          the PR was created in — never gh's guess from the checkout's git
          remotes. Passed via the environment rather than ``--repo`` so the
          project's configured values never become part of a command line.
        """
        project = job.project
        env = dict(os.environ, GH_REPO=f'{project.github_owner}/{project.github_repo}')
        token = self._github_token()
        if token:
            env['GH_TOKEN'] = token
        return env

    def _gh(self, job, args, repo_dir, timeout=60):
        """Run a ``gh`` command for ``job``'s repo. Raises only on timeout."""
        command = ['gh', *args]
        try:
            return subprocess.run(
                command, cwd=repo_dir, capture_output=True, text=True,
                encoding='utf-8', errors='replace',
                timeout=timeout, env=self._gh_env(job),
            )
        except subprocess.TimeoutExpired:
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            return subprocess.CompletedProcess(command, 1, '', str(exc))

    def _gh_json(self, job, args, repo_dir):
        """Run a ``gh … --json`` read. Returns ``(data, error)``."""
        try:
            proc = self._gh(job, args, repo_dir)
        except subprocess.TimeoutExpired:
            return {}, 'Zeitüberschreitung'
        if proc.returncode != 0:
            return {}, self._gh_message(proc)
        try:
            return json.loads(proc.stdout or '{}'), None
        except json.JSONDecodeError as exc:
            return {}, f'Antwort nicht lesbar: {exc}'

    @staticmethod
    def _gh_message(proc, limit=500):
        text = (proc.stderr or '').strip() or (proc.stdout or '').strip()
        return text[-limit:] or f'Exit-Code {proc.returncode}'

    def _sleep(self, seconds):
        time.sleep(seconds)

    def _mark_pr_ready(self, job, repo_dir):
        """Flip the job's draft PR to *ready for review* once the work is done (#1114).

        The bootstrap PR against ``main`` is opened as a **draft** (see
        ``_open_pr``) so a half-finished run never looks review-ready. Once the
        job completes successfully the draft has served its purpose: mark it
        ready so the only remaining human steps are review and merge — no manual
        ``gh pr ready`` afterwards.

        Guarded and idempotent, so retries and non-draft PRs are safe no-ops:
        - skips when the job has no recorded PR at all,
        - reads the PR first and only flips it when it is *still an open draft*.
          A re-run finds the PR already ready and short-circuits here instead
          of erroring on ``gh pr ready``.

        Best-effort: a failed flip is logged but never fails an
        otherwise-successful job — for ``main`` a human merges anyway. (An
        epic-branch PR goes through ``_integrate_into_epic`` instead, where a
        failed flip does stop the chain.) Uses the ``gh`` CLI like the
        PR-fallback path — the draft→ready transition is a GraphQL mutation the
        REST layer used elsewhere cannot express.
        """
        pr_number = job.pr_number
        if not pr_number:
            return

        try:
            proc = subprocess.run(
                ['gh', 'pr', 'view', str(pr_number), '--json', 'state,isDraft'],
                cwd=repo_dir, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=60,
                env=self._gh_env(job),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("PR status lookup failed for job #%s: %s", job.pk, exc)
            return

        if proc.returncode != 0:
            logger.warning(
                "Could not read PR #%s status (job #%s): %s",
                pr_number, job.pk, (proc.stderr or proc.stdout).strip(),
            )
            return

        try:
            info = json.loads(proc.stdout or '{}')
        except json.JSONDecodeError as exc:
            logger.warning(
                "Could not parse PR #%s status (job #%s): %s", pr_number, job.pk, exc,
            )
            return

        if info.get('state') != 'OPEN' or not info.get('isDraft'):
            # Already ready-for-review, merged, or closed — nothing to do.
            return

        try:
            proc = subprocess.run(
                ['gh', 'pr', 'ready', str(pr_number)],
                cwd=repo_dir, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=60,
                env=self._gh_env(job),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Mark-ready call failed for job #%s: %s", job.pk, exc)
            return

        if proc.returncode != 0:
            logger.warning(
                "Could not mark PR #%s ready for review (job #%s): %s",
                pr_number, job.pk, (proc.stderr or proc.stdout).strip(),
            )
            return

        note = f"PR #{pr_number} auf Ready for review gesetzt"
        self._save_progress(job, note)
        self.stdout.write(f"  {note}")

    def _find_existing_pr(self, job, branch, service):
        """Best-effort lookup of an already-open PR for ``branch`` via the API.

        Returns None (never raises) so a lookup hiccup still lets the normal
        create-PR path run instead of aborting the job.
        """
        try:
            return service.find_open_pr_for_branch(job.item, branch)
        except Exception as exc:  # noqa: BLE001 — fall through to PR creation
            logger.warning(
                "Existing-PR lookup failed for job #%s (%s)", job.pk, exc,
            )
            return None

    def _apply_pr_mapping(self, job, mapping, *, reused):
        """Record the PR on the job, logging whether it was reused or created."""
        job.pr_number = mapping.number
        job.pr_url = mapping.html_url
        job.save(update_fields=['pr_number', 'pr_url'])
        if reused:
            note = f"Reusing existing PR #{mapping.number} for branch {job.branch_name}"
            self._save_progress(job, note)
            self.stdout.write(f"  {note}: {mapping.html_url}")
        else:
            self.stdout.write(f"  Draft PR #{mapping.number}: {mapping.html_url}")

    def _pr_from_gh_fallback(self, job, branch, repo_dir):
        """Resolve an existing PR for ``branch`` via the ``gh`` CLI.

        Records an ``ExternalIssueMapping`` (Kind=PR) so the reference is stored
        through the same infra as the primary path. Returns the mapping or None.
        """
        from core.models import ExternalIssueKind, ExternalIssueMapping

        try:
            proc = subprocess.run(
                ['gh', 'pr', 'list', '--head', branch,
                 '--state', 'all', '--json', 'number,url,id', '--limit', '1'],
                cwd=repo_dir, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=60,
                env=self._gh_env(job),
            )
            if proc.returncode != 0:
                logger.warning("gh pr list failed: %s", proc.stderr.strip())
                return None
            entries = json.loads(proc.stdout or '[]')
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            logger.warning("gh fallback error for job #%s: %s", job.pk, exc)
            return None

        if not entries:
            return None

        entry = entries[0]
        # gh's `id` is the GraphQL node id (a string); ExternalIssueMapping needs
        # a numeric github_id, so derive a stable one from the PR number if the
        # numeric database id is unavailable.
        github_id = entry.get('id')
        if not isinstance(github_id, int):
            github_id = None
        mapping, _ = ExternalIssueMapping.objects.update_or_create(
            item=job.item,
            kind=ExternalIssueKind.PR,
            number=entry['number'],
            defaults={
                'github_id': github_id if github_id is not None
                else -entry['number'],
                'state': 'open',
                'html_url': entry['url'],
            },
        )
        return mapping

    def _pr_body(self, job, base=None):
        item = job.item
        base = base or get_default_branch(job.project)
        lines = [
            "Automated PR opened by the Claude queue worker for "
            f"Agira item #{item.id}.",
            '',
            f"Model: {job.get_model_display()}",
            f"Job: #{job.pk}",
        ]
        if base != get_default_branch(job.project):
            position = sub_issue_position(item)
            lines += [
                f"Epic: #{item.parent_id} — Sub-Issue {position} "
                f"(Order {item.epic_order})",
                f"Target: `{base}` (Epic-Branch – der Worker mergt nach "
                f"grüner CI per Squash)",
            ]
        return '\n'.join(lines)

    def _update_pr_body(self, job, *, summary=None, error=None, pr_body_file=None,
                        uncertain_reason=None):
        """Replace the draft PR body with Claude's structured PR text (or a failure note).

        Runs through ``GitHubService`` — the same infra that opened the PR — so
        there is no parallel gh path. Idempotent: always overwrites the body
        rather than appending, so re-runs don't duplicate content. Best-effort;
        a PR body update failure must not affect the job's own terminal status.
        The success body is what gets indexed into Weaviate as RAG context, so
        an empty/generic body here is a real loss, not just a readability nit.

        On success, prefers the fixed-structure text Claude wrote to
        ``pr_body_file``; falls back to the raw ``result_text`` summary when
        that file is missing or empty (e.g. an older/uncooperative run).

        ``uncertain_reason`` (#1115): when the run completed but its outcome
        looks doubtful (background/wait/ask signal, empty diff), the PR is left
        as a draft — so the body leads with a visible warning banner naming the
        reason, giving an operator opening the PR on GitHub the same
        "needs a manual look" signal the queue badge carries.
        """
        if not job.pr_number:
            return

        header = self._pr_body(job)
        if error is not None:
            body = f"{header}\n\n---\n\n**Run failed:** {error.strip()}"
        else:
            structured = self._read_pr_body_file(pr_body_file) if pr_body_file else None
            if structured:
                body = f"{header}\n\n---\n\n{structured}"
            else:
                text = (summary or '').strip() or '_No summary provided._'
                body = f"{header}\n\n---\n\n## Claude Summary\n\n{text}"
            if uncertain_reason:
                banner = (
                    "> [!WARNING]\n"
                    "> **Lauf möglicherweise unvollständig – manuelle Sichtung nötig.**\n"
                    f"> {uncertain_reason.strip()}\n"
                    ">\n"
                    "> Der headless Worker hat diesen Lauf als nicht eindeutig "
                    "abgeschlossen erkannt und den PR bewusst als *Draft* belassen."
                )
                body = f"{banner}\n\n{body}"

        try:
            from core.services.github.service import GitHubService

            GitHubService().update_pr_body(job.item, number=job.pr_number, body=body)
        except Exception as exc:  # noqa: BLE001 — best-effort, don't fail the job over this
            logger.warning("Failed to update PR #%s body for job #%s: %s", job.pr_number, job.pk, exc)

    # ------------------------------------------------------------------ #
    # PR_BODY_FILE lifecycle
    # ------------------------------------------------------------------ #
    def _pr_body_file_path(self, job):
        """Path for the per-job PR body file, outside any repo checkout."""
        return Path(tempfile.gettempdir()) / f"claude-pr-body-{job.pk}.md"

    def _init_pr_body_file(self, path):
        """Create an empty PR body file before the run so Claude can write to it."""
        try:
            path.write_text('')
        except OSError as exc:
            logger.warning("Could not create PR body file %s: %s", path, exc)

    def _read_pr_body_file(self, path):
        """Read the PR body file's stripped content, or ``None`` if missing/empty."""
        try:
            content = path.read_text(encoding='utf-8', errors='replace').strip()
        except OSError:
            return None
        return content or None

    def _cleanup_pr_body_file(self, path):
        """Remove the PR body file after the run; missing file is not an error."""
        try:
            path.unlink()
        except OSError:
            pass

    def _push_branch(self, repo_dir, branch):
        """Push the branch after the Claude run (best-effort)."""
        try:
            self._git(['push', 'origin', branch], cwd=repo_dir)
        except Exception as exc:  # noqa: BLE001 — non-fatal; Claude may have pushed
            logger.warning("Post-run push of %s failed: %s", branch, exc)

    def _commit_uncommitted_work(self, repo_dir, job):
        """Auto-commit any working-tree changes Claude left uncommitted.

        The prompt asks Claude to commit its own changes, but a run can edit
        files and stop short of ``git commit`` — that work would otherwise be
        silently discarded by the next job's ``reset --hard``/``clean -fd``.
        Deliberately unconditional (not gated on "no commit exists yet"): a
        run that made a partial commit and then left further edits
        uncommitted must not lose that tail either.

        ``.claude/settings.local.json`` is the worker's own trust-settings
        file (written by ``_write_trust_settings``), never Claude's work, so
        it is staged and then explicitly unstaged before checking whether
        anything worth committing remains.

        Best-effort: any git failure here (e.g. a bad ``repo_dir`` in tests)
        is swallowed and treated as "nothing to rescue" rather than failing
        the job. Returns True if a rescue commit was made.
        """
        try:
            self._git(['add', '-A'], cwd=repo_dir)
            self._git(['reset', '--', '.claude/settings.local.json'], cwd=repo_dir)
            proc = subprocess.run(
                ['git', 'diff', '--cached', '--quiet'], cwd=repo_dir, timeout=60,
            )
            if proc.returncode == 0:
                self._git(['reset'], cwd=repo_dir)
                return False

            self._git(
                ['commit', '-m',
                 f"chore(#{job.item_id}): auto-commit uncommitted work from Claude run"],
                cwd=repo_dir,
            )
            return True
        except Exception as exc:  # noqa: BLE001 — best-effort rescue, must not fail the job
            logger.warning("Auto-commit rescue failed for %s: %s", repo_dir, exc)
            return False

    # ------------------------------------------------------------------ #
    # Completion-uncertain detection
    # ------------------------------------------------------------------ #
    def _detect_completion_uncertain(self, repo_dir, bootstrap_sha, result_text):
        """Return a short reason if a "successful" run's outcome looks doubtful.

        A run that exits cleanly and emits a result event is not automatically
        trustworthy: Claude may have hit something that needed a human call (a
        false premise, an out-of-scope finding) and, headless, had no channel to
        ask — so it stalled, waited, or punted to a background/wakeup mechanism
        instead. That pause is signal, not a defect to paper over, so it must
        stay visible instead of being flattened into a plain "Done".

        Three independent checks, outcome first because it is the reliable one:

        1. Outcome: is the branch's diff against the bootstrap commit empty? An
           empty PR is a strong "nothing really landed" signal regardless of
           what Claude's text claims.
        2. Test report: did Claude end with the ``TESTS ROT`` line? Claude runs
           and documents the tests itself; red ones must not be merged into an
           epic or marked review-ready.
        3. Prose: does the final result text contain a background/wait/ask
           marker? Catches cases the outcome check misses (partial commits plus
           an open question).

        Returns ``None`` when no signal fires.
        """
        if self._is_empty_diff(repo_dir, bootstrap_sha):
            return "Leerer PR: keine Änderungen über den Start-Commit hinaus."

        if TESTS_RED_LINE.search(result_text or ''):
            return "Claude meldet rote Tests (siehe „Test-Hinweise“ im PR)."

        marker = self._find_background_marker(result_text)
        if marker:
            return (
                "Claude-Text deutet auf Warten/Hintergrund-Auslagerung/Rückfrage "
                f"hin (Hinweis: „{marker}“)."
            )

        return None

    def _is_empty_diff(self, repo_dir, bootstrap_sha):
        """True if the checkout has no changes relative to ``bootstrap_sha``."""
        try:
            proc = subprocess.run(
                ['git', 'diff', '--quiet', bootstrap_sha, 'HEAD'],
                cwd=repo_dir, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Empty-diff check failed for %s: %s", repo_dir, exc)
            return False
        return proc.returncode == 0

    def _find_background_marker(self, result_text):
        """Return the first background/wait/ask marker found in ``result_text``."""
        text = (result_text or '').strip()
        if not text:
            return None
        lowered = text.lower()
        for marker in BACKGROUND_MARKERS:
            if marker in lowered:
                return marker
        if text.endswith('?'):
            return 'endet mit einer Frage'
        return None

    # ------------------------------------------------------------------ #
    # Claude Code invocation + stream parsing
    # ------------------------------------------------------------------ #
    def _run_cli(self, job, repo_dir, timeout, idle_timeout, pr_body_file,
                 *, auth_mode=ClaudeQueueJobAuthMode.OAUTH):
        """Run Claude Code headless in ``repo_dir`` and parse its event stream.

        ``auth_mode`` selects the child-process credentials (subscription OAuth
        vs. API key); it is prepared per subprocess so a globally exported
        ``ANTHROPIC_API_KEY`` can never silently override an OAuth run.

        Returns a result dict with ``session_id``/``num_turns``/
        ``total_cost_usd``/``is_error``/``result_text``/``saw_result``/
        ``returncode``/``stderr``. Raises ``subprocess.TimeoutExpired`` when the
        wall-clock budget is exhausted.
        """
        args = self._build_claude_args(job)
        prompt = self._build_job_prompt(job)
        env = self._build_env(job, pr_body_file, auth_mode=auth_mode, timeout=timeout)
        self._tools_in_flight = set()

        # The prompt goes via stdin, not argv: a review prompt embeds the whole
        # PR diff and a single argv entry is capped at ~128 KB on Linux
        # (``[Errno 7] Argument list too long``). ``claude -p`` reads stdin
        # when no prompt argument is given.
        proc = subprocess.Popen(
            args,
            cwd=repo_dir,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8', errors='replace',
            bufsize=1,
        )
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except (BrokenPipeError, OSError) as exc:
            logger.warning("Writing prompt to claude stdin failed: %s", exc)
        try:
            result = self._consume_stream(
                job, self._iter_events(proc, timeout, idle_timeout)
            )
        except subprocess.TimeoutExpired:
            self._kill(proc)
            raise

        result['stderr'] = proc.stderr.read() if proc.stderr else ''
        result['returncode'] = proc.wait()
        return result

    def _build_job_prompt(self, job):
        """The prompt text for ``job`` (fed to the CLI via stdin, see ``_run_cli``)."""
        if job.is_review:
            return self._review_prompt
        if job.is_triage:
            return self._triage_prompt
        if job.is_readiness:
            return self._readiness_prompt
        return self._build_prompt(job.item)

    def _build_claude_args(self, job):
        return self.provider.build_args(job)

    def _build_env(self, job, pr_body_file, *, auth_mode=ClaudeQueueJobAuthMode.OAUTH,
                   timeout=DEFAULT_TIMEOUT_SECONDS):
        return self.provider.build_env(
            job, pr_body_file, auth_mode=auth_mode, timeout=timeout,
        )

    # ------------------------------------------------------------------ #
    # Auth mode + reactive limit handling
    # ------------------------------------------------------------------ #
    def _run_cli_with_auth(self, job, repo_dir, timeout, idle_timeout, pr_body_file):
        """Run Claude under the configured auth, reacting to a subscription limit.

        Default path is the subscription (OAuth). If that run reports a usage
        limit, either fall back to the API key (only when the job is flagged for
        it and a key is configured) or raise ``_SubscriptionLimitWait`` so the
        caller parks the job until the quota rolls over. Any other outcome —
        including a credential failure — is returned as-is for the normal
        success/failure handling.
        """
        if self.provider.name == 'openai':
            # API-key only: no subscription to fall back from, so a limit
            # always parks (insufficient_quota is classified as auth error).
            self._set_auth_mode(job, ClaudeQueueJobAuthMode.API_KEY)
            result = self._run_cli(
                job, repo_dir, timeout, idle_timeout, pr_body_file,
                auth_mode=ClaudeQueueJobAuthMode.API_KEY,
            )
            if not self._is_auth_error(result) and self._is_limit_error(result):
                raise _SubscriptionLimitWait(
                    reset_at=self._parse_limit_reset(result),
                    detail=self._limit_detail(result),
                )
            return result

        auth_mode = self._resolve_auth_mode(job)
        self._set_auth_mode(job, auth_mode)
        result = self._run_cli(
            job, repo_dir, timeout, idle_timeout, pr_body_file, auth_mode=auth_mode,
        )

        # A bad credential is not a limit — let the caller fail it clearly.
        if self._is_auth_error(result):
            return result

        if auth_mode == ClaudeQueueJobAuthMode.OAUTH and self._is_limit_error(result):
            if job.allow_api_key_fallback and self._api_key_available(job):
                self._save_progress(
                    job, 'Abo-Limit erreicht – Fallback auf API-Key (Job-Flag gesetzt).'
                )
                self.stdout.write(self.style.WARNING(
                    f"Job #{job.pk} hit the subscription limit; falling back to the API key"
                ))
                self._set_auth_mode(job, ClaudeQueueJobAuthMode.API_KEY)
                return self._run_cli(
                    job, repo_dir, timeout, idle_timeout, pr_body_file,
                    auth_mode=ClaudeQueueJobAuthMode.API_KEY,
                )
            raise _SubscriptionLimitWait(
                reset_at=self._parse_limit_reset(result),
                detail=self._limit_detail(result),
            )

        return result

    def _agent_label(self):
        """Display name of the current job's coding agent for messages."""
        return 'Codex' if self.provider.name == 'openai' else 'Claude'

    def _check_credential(self, job):
        """Fail fast if the job's provider has no usable credential."""
        if self.provider.name == 'openai':
            resolve_openai_credential(job.auth_user)
        else:
            resolve_claude_credential(job.auth_user, self._resolve_auth_mode(job))

    def _resolve_auth_mode(self, job):
        """Return the auth mode this run must use.

        The job carries the item's per-issue choice, frozen at enqueue time
        (#1083); ``settings.CLAUDE_AUTH_MODE`` is only the host-wide fallback
        for jobs from before that field existed.
        """
        configured = (
            job.requested_auth_mode
            or getattr(settings, 'CLAUDE_AUTH_MODE', 'oauth')
            or 'oauth'
        ).strip().lower()
        if configured == ClaudeQueueJobAuthMode.API_KEY:
            return ClaudeQueueJobAuthMode.API_KEY
        return ClaudeQueueJobAuthMode.OAUTH

    def _set_auth_mode(self, job, auth_mode):
        """Persist the auth mode used for the current attempt on the job."""
        job.auth_mode = auth_mode
        job.save(update_fields=['auth_mode'])

    def _api_key_available(self, job):
        """True if an API-key run for this job's user could be served at all."""
        try:
            resolve_claude_credential(job.auth_user, ClaudeQueueJobAuthMode.API_KEY)
        except MissingClaudeCredential:
            return False
        return True

    def _park_for_limit(self, job, wait):
        """Move a limit-hit job to ``WAITING_LIMIT`` until the quota rolls over.

        Records the (best-effort) reset time so the claim query re-picks it then,
        and writes a visible "waiting" note. Deliberately does **not** touch
        ``error_text`` or release the item: waiting is not a failure.
        """
        reset_at = wait.reset_at or (
            timezone.now() + timedelta(seconds=DEFAULT_LIMIT_BACKOFF_SECONDS)
        )
        when = timezone.localtime(reset_at).strftime('%Y-%m-%d %H:%M')
        note = f"Kontingent/Rate-Limit erreicht – wartet auf Rollover (frühestens {when})."
        job.limit_reset_at = reset_at
        job.progress_text = note[:2000]
        job.transition_to(ClaudeQueueJobStatus.WAITING_LIMIT)
        self.stdout.write(self.style.WARNING(
            f"Job #{job.pk} waiting for subscription quota until {when}"
        ))

    def _is_limit_error(self, result):
        return self.provider.is_limit_error(result)

    def _is_auth_error(self, result):
        return self.provider.is_auth_error(result)

    def _limit_detail(self, result):
        return self.provider.limit_detail(result)

    def _auth_error_message(self, result, job=None):
        return self.provider.auth_error_message(result, job)

    def _parse_limit_reset(self, result):
        return self.provider.parse_limit_reset(result)

    def _build_prompt(self, item):
        """Build the task prompt Claude works from."""
        parts = [f"# Task: {item.title}", '']
        if item.description:
            parts += [item.description, '']
        if item.solution_description:
            parts += ['## Expected solution', item.solution_description, '']
        for section in (
            build_clarifications_section(item),
            build_open_questions_section(item),
        ):
            if section:
                parts += [section, '']
        parts.append(
            "Implement the change in this repository. Make focused edits and "
            "commit them to the current branch with git. Do not push."
        )
        parts.append(FOREGROUND_INSTRUCTIONS)
        parts.append(TEST_RESULT_INSTRUCTIONS)
        parts.append(COMMIT_MESSAGE_INSTRUCTIONS.format(item_id=item.id))
        parts += ['', PR_BODY_FILE_INSTRUCTIONS]
        return '\n'.join(parts)

    def _iter_events(self, proc, timeout, idle_timeout):
        """Yield stdout lines, enforcing the wall-clock budget + idle watchdog.

        On an idle window with no output, sends one SIGINT (the watchdog) and
        grants a short grace period for the final result event; a second idle
        window escalates to a timeout. "Done" is process EOF, never mere stream
        silence.

        While a tool call is in flight (``_tools_in_flight``, maintained by
        ``_consume_stream``) silence is expected — a foreground test run emits
        nothing until it ends — so the watchdog waits and only the wall-clock
        budget applies.
        """
        deadline = time.monotonic() + timeout
        interrupted = False
        stdout = proc.stdout

        while True:
            now = time.monotonic()
            if now >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout)

            wait = min(idle_timeout, deadline - now)
            rlist, _, _ = select.select([stdout], [], [], max(0.1, wait))

            if rlist:
                line = stdout.readline()
                if line == '':  # EOF — process finished writing
                    break
                yield line
                continue

            # No output within the idle window.
            if proc.poll() is not None:
                break  # process already exited; drain done
            if getattr(self, '_tools_in_flight', None) and not interrupted:
                continue  # a long foreground tool call; let it finish
            if not interrupted:
                logger.warning(
                    "No Claude event for %ss; sending SIGINT (watchdog).",
                    idle_timeout,
                )
                self._signal(proc, signal.SIGINT)
                interrupted = True
                deadline = min(deadline, time.monotonic() + INTERRUPT_GRACE_SECONDS)
            else:
                raise subprocess.TimeoutExpired(proc.args, timeout)

    def _consume_stream(self, job, lines):
        """Parse the provider's output stream, updating ``job`` as events arrive."""
        in_flight = self.__dict__.setdefault('_tools_in_flight', set())
        return self.provider.parse_stream(job, lines, in_flight)

    def _track_tool_calls(self, event):
        """Keep ``_tools_in_flight`` in step with tool_use/tool_result blocks."""
        in_flight = self.__dict__.setdefault('_tools_in_flight', set())
        self.provider._track_tool_calls(event, in_flight)

    def _save_progress(self, job, text, extra_fields=None):
        save_progress(job, text, extra_fields)

    # ------------------------------------------------------------------ #
    # Subprocess helpers
    # ------------------------------------------------------------------ #
    def _git(self, args, cwd):
        """Run a git command, raising with captured stderr on failure."""
        proc = subprocess.run(
            ['git', *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding='utf-8', errors='replace',
            timeout=300,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git {' '.join(args)} failed ({proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()}"
            )
        return proc.stdout

    @staticmethod
    def _signal(proc, sig):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass

    def _kill(self, proc):
        """Escalate to SIGKILL and reap the process."""
        self._signal(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    # ------------------------------------------------------------------ #
    # Failure / item release
    # ------------------------------------------------------------------ #
    def _fail_job(self, job, error):
        """Transition a running job to ``failed`` and release its item."""
        job.error_text = error
        try:
            job.transition_to(ClaudeQueueJobStatus.FAILED)
        except ValidationError:
            # Already terminal (e.g. cancelled meanwhile) — just persist the note.
            job.save(update_fields=['error_text'])
        self._release_item(job)
        if job.item.parent_id is not None and not job.is_epic_node and not job.is_review and not job.is_triage \
                and not job.is_readiness:
            # A failed layer halts its chain on its own (the epic node reads
            # the sub-entry's status); this makes the stop visible on the epic.
            self._block_epic(
                job, f"Sub-Issue #{job.item_id} fehlgeschlagen: {error}",
            )

    def _block_epic(self, job, reason, *, fail=False):
        """Mark the epic of sub-issue run ``job`` blocked. Never fails the caller."""
        from core.services.claude_queue.orchestration import block_epic_for_sub

        try:
            block_epic_for_sub(job, reason, fail=fail)
        except Exception:  # noqa: BLE001 — the job outcome is already recorded
            logger.exception("Could not mark the epic of job #%s blocked", job.pk)
        self.stdout.write(self.style.WARNING(f"  Epic blocked: {reason}"))

    def _release_item(self, job):
        """Don't let the item starve in ``Working`` after a failed job.

        Move it back to ``Backlog`` (the human-triage lane / "needs attention")
        so a person can pick it up again.
        """
        item = job.item
        if item.status == ItemStatus.WORKING:
            item.status = ItemStatus.BACKLOG
            item.save(update_fields=['status'])
            self.stdout.write(
                f"  Released item #{item.id} back to Backlog"
            )

    # ------------------------------------------------------------------ #
    # Crash recovery
    # ------------------------------------------------------------------ #
    def recover_orphans(self, timeout):
        """Resolve running jobs left behind by a worker that is no longer here.

        Runs once at startup, before the first claim. A ``running`` job whose
        supervisor is gone would otherwise hold its repo lane forever — the
        per-repo concurrency gate in ``claim_next_job`` treats *any* ``running``
        job as making that whole repo busy (see ``busy_repos``), so a single
        zombie can block a lane indefinitely. Two dispositions (see
        ``_orphan_disposition``):

        * **Reclaim** — the owning worker process on this host is provably dead
          (hard kill / crash mid-run, #1110). The work itself is not at fault,
          so the job goes back to ``queued`` and simply runs again; its item
          stays in ``Working``.
        * **Fail** — the job outlived its timeout or never recorded an owner.
          We cannot prove a clean interrupt, so it is failed and its item
          released, exactly as before.
        """
        running = ClaudeQueueJob.objects.filter(status=ClaudeQueueJobStatus.RUNNING)
        reclaimed = 0
        failed = 0
        for job in running:
            disposition = self._orphan_disposition(job, timeout)
            if disposition is None:
                continue
            action, reason = disposition
            if action == 'reclaim':
                self.stdout.write(self.style.WARNING(
                    f"Reclaiming orphaned job #{job.pk} to the queue: {reason}"
                ))
                self._reclaim_job(job, reason)
                reclaimed += 1
            else:
                self.stdout.write(self.style.WARNING(
                    f"Recovering orphaned job #{job.pk}: {reason}"
                ))
                self._fail_job(job, error=f"Crash recovery: {reason}")
                failed += 1
        if reclaimed or failed:
            self.stdout.write(self.style.SUCCESS(
                f"Crash recovery: requeued {reclaimed}, failed {failed} "
                f"orphaned job(s)"
            ))

    def _orphan_disposition(self, job, timeout):
        """Classify a running job for crash recovery.

        Returns ``None`` for a job that is still legitimately running, or an
        ``(action, reason)`` pair where ``action`` is:

        * ``'reclaim'`` — the worker that owned this job is provably dead: its
          PID on *this* host no longer exists. That is the hard-kill-mid-run
          case (systemd stop, SIGKILL, crash), so the job is put back to
          ``queued`` and runs again rather than being failed or left to block
          its repo lane.
        * ``'fail'`` — the job outlived its wall-clock timeout, or is running
          with no owner recorded at all. Neither proves a clean interrupt (the
          owner may be a live process on another host we cannot probe, or the
          run blew its budget), so it is failed and its item released.
        """
        # Authoritative: a job owned by a dead process on *this* host was cut
        # off mid-run — reclaim it so it runs again instead of stranding its
        # repo lane behind a zombie ``running`` row.
        if job.worker_host == socket.gethostname() and job.worker_pid:
            if not self._pid_alive(job.worker_pid):
                return 'reclaim', 'worker process no longer running'

        # Ran longer than its own timeout could allow: a live worker would have
        # enforced it locally, so its supervisor is gone. We can't probe a
        # foreign host's PID, and a run that already blew its budget must not
        # restart into the same wall — fail it.
        if job.started_at is not None:
            age = (timezone.now() - job.started_at).total_seconds()
            if age > timeout + STALE_BUFFER_SECONDS:
                return 'fail', f"running for {int(age)}s, exceeds timeout of {timeout}s"

        # Running with no owner recorded — nobody is driving it. An anomaly (a
        # claim always records its owner), so fail rather than assume a rerun is
        # safe.
        if not job.worker_pid:
            return 'fail', 'running with no worker owner recorded'

        return None

    def _reclaim_job(self, job, reason):
        """Return an interrupted running job to the queue so it runs again.

        Clears the dead worker's ownership and moves the job back to ``queued``;
        the next poll re-claims it like any fresh entry (``transition_to`` then
        re-stamps ``started_at``, so the age check measures the new run, not the
        killed one). Deliberately leaves the item in ``Working`` and does not
        set ``error_text`` — an interrupted run is not a failed one.
        """
        job.worker_host = ''
        job.worker_pid = None
        job.progress_text = (
            f"Reclaim nach Worker-Neustart ({reason}); zurück in die Queue."
        )[:2000]
        job.transition_to(ClaudeQueueJobStatus.QUEUED)

    @staticmethod
    def _pid_alive(pid):
        """Return True if a process with ``pid`` currently exists."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Exists but owned by another user.
            return True
        except OSError:
            return False
        return True

    # ------------------------------------------------------------------ #
    # Daemon plumbing
    # ------------------------------------------------------------------ #
    def _configure_unbuffered_output(self):
        """Make stdout/stderr line-buffered so logs surface immediately (#1110).

        Under systemd (and any pipe) Python block-buffers stdout, so the start
        banner and the ``Claimed job``/recovery lines can sit unflushed for many
        minutes — the worker looks dead in ``journalctl`` while it is in fact
        just idle-polling. That false "the worker crashed" trail is exactly what
        cost so much time in the #1109 debug session. Reconfiguring the streams
        to line buffering flushes every newline-terminated ``write`` as it
        happens — the same effect as ``PYTHONUNBUFFERED=1`` / ``python -u``, but
        without depending on the deployment unit remembering to set it.

        Best-effort: a stream that can't be reconfigured (a ``StringIO`` in
        tests, an already-detached stream) is left as-is.
        """
        for stream in (sys.stdout, sys.stderr):
            reconfigure = getattr(stream, 'reconfigure', None)
            if reconfigure is None:
                continue
            try:
                reconfigure(line_buffering=True)
            except (ValueError, OSError):
                pass

    def _install_signal_handlers(self):
        def _handler(signum, _frame):
            self.stdout.write(f"\nReceived signal {signum}, finishing up...")
            self._stop = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, _handler)

    def _interruptible_sleep(self, seconds):
        """Sleep in short slices so a stop signal is honored promptly."""
        deadline = time.monotonic() + seconds
        while not self._stop and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
