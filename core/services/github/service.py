"""
GitHub Service

Main service for GitHub integration with Agira Items.
"""

import logging
from typing import Optional
from django.db import transaction
from django.utils import timezone

from core.models import (
    GitHubConfiguration,
    Project,
    Item,
    ItemStatus,
    ExternalIssueMapping,
    ExternalIssueKind,
    ClaudeQueueJob,
    ClaudeQueueJobStatus,
    Activity,
    User,
)
from core.services.claude_queue.branch import get_default_branch, is_epic_branch
from core.services.claude_queue.epic import (
    all_sub_issues_merged,
    ensure_epic_pr,
    is_epic,
)
from core.services.integrations.base import (
    IntegrationBase,
    IntegrationDisabled,
    IntegrationNotConfigured,
)
from .client import GitHubClient

logger = logging.getLogger(__name__)



class GitHubService(IntegrationBase):
    """
    GitHub service for issue and PR management.
    
    Features:
    - Create issues from Agira items
    - Sync GitHub issues/PRs to Agira
    - Maintain ExternalIssueMapping
    - Log activities
    """
    
    def __init__(self):
        """Initialize GitHub service."""
        self._client = None
        self._config = None
    
    def _get_config(self) -> GitHubConfiguration:
        """Get GitHub configuration singleton."""
        if self._config is None:
            self._config = GitHubConfiguration.load()
        return self._config
    
    def is_enabled(self) -> bool:
        """Check if GitHub integration is enabled."""
        config = self._get_config()
        return config.enable_github
    
    def is_configured(self) -> bool:
        """Check if GitHub has required configuration."""
        config = self._get_config()
        return bool(config.github_token)
    
    def _get_client(self, user: Optional[User] = None) -> GitHubClient:
        """
        Get GitHub API client.

        Args:
            user: Optional User object. If provided and has a GitHub PAT, uses user's token.
                 Otherwise falls back to global token.

        Returns:
            Configured GitHub client

        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured and user has no PAT
            ValueError: If user is required but has no PAT configured
        """
        self._check_availability()

        # Determine which token to use
        token = None
        config = self._get_config()

        if user and user.has_github_pat():
            # Use user-specific PAT
            token = user.github_pat
            logger.debug(f"Using GitHub PAT for user {user.username}")
        elif config.github_token:
            # Fall back to global token
            token = config.github_token
            logger.debug("Using global GitHub token")
        else:
            # No token available
            raise IntegrationNotConfigured("No GitHub token available (neither user PAT nor global token)")

        # Create a new client instance with the selected token
        # We don't cache the client anymore since the token can vary per user
        return GitHubClient(
            token=token,
            base_url=config.github_api_base_url,
        )
    
    def _get_repo_info(self, item: Item) -> tuple[str, str]:
        """
        Get GitHub owner and repo from item's project.
        
        Args:
            item: Agira item
            
        Returns:
            Tuple of (owner, repo)
            
        Raises:
            ValueError: If project doesn't have GitHub repo configured
        """
        project = item.project
        
        if not project.github_owner or not project.github_repo:
            raise ValueError(
                f"Project '{project.name}' does not have GitHub repository configured"
            )
        
        return project.github_owner, project.github_repo
    
    def _map_state(self, github_data: dict, kind: str) -> str:
        """
        Map GitHub state to our state format.
        
        Args:
            github_data: GitHub issue/PR data
            kind: 'issue' or 'pr'
            
        Returns:
            State string ('open', 'closed', or 'merged' for PRs)
        """
        state = github_data.get('state', 'open')
        
        # For PRs, check if merged
        if kind == 'pr' and github_data.get('merged_at'):
            return 'merged'

        return state

    @staticmethod
    def _parse_github_timestamp(value) -> "Optional[datetime]":
        """
        Parse a GitHub ISO 8601 timestamp (e.g. '2026-07-03T10:00:00Z').

        Returns a timezone-aware datetime, or None if the value is missing or
        unparseable. GitHub uses a trailing 'Z'; datetime.fromisoformat wants
        an explicit offset before Python 3.11, so we normalise it.
        """
        if not value or not isinstance(value, str):
            return None
        from datetime import datetime
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            logger.debug(f"Could not parse GitHub timestamp: {value!r}")
            return None

    def _log_activity(
        self,
        item: Item,
        verb: str,
        summary: str,
        actor=None
    ):
        """
        Log activity for an item.
        
        Args:
            item: Agira item
            verb: Activity verb (e.g., 'github.issue_created')
            summary: Activity summary
            actor: User performing the action (optional)
        """
        try:
            from django.contrib.contenttypes.models import ContentType
            from django.core.exceptions import ObjectDoesNotExist
            
            Activity.objects.create(
                target_content_type=ContentType.objects.get_for_model(Item),
                target_object_id=item.id,
                verb=verb,
                actor=actor,
                summary=summary,
            )
        except (ObjectDoesNotExist, ValueError, TypeError) as e:
            # Activity logging is non-critical, log and continue
            logger.warning(f"Failed to log activity: {e}")
    
    def can_create_issue_for_item(self, item: Item) -> bool:
        """
        Check if a GitHub issue can be created for the given item.
        
        An issue can be created if the item's status is one of:
        - Backlog
        - Working
        - Testing
        
        Args:
            item: Item to check
            
        Returns:
            True if issue can be created, False otherwise
        """
        allowed_statuses = [
            ItemStatus.BACKLOG,
            ItemStatus.WORKING,
            ItemStatus.TESTING,
        ]
        
        return item.status in allowed_statuses
    
    def create_issue_for_item(
        self,
        item: Item,
        *,
        title: Optional[str] = None,
        body: Optional[str] = None,
        labels: Optional[list[str]] = None,
        actor=None,
        change_status_to_working: bool = True,
        user: Optional[User] = None,
    ) -> ExternalIssueMapping:
        """
        Create a GitHub issue for an Agira item.

        Args:
            item: Agira item to create issue for
            title: Issue title (default: item.title)
            body: Issue body (default: rendered from item.description)
            labels: List of label names
            actor: User creating the issue
            change_status_to_working: If True, changes item status to WORKING (default: True)
            user: User whose GitHub PAT should be used. If None, uses global token.

        Returns:
            Created ExternalIssueMapping

        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
            ValueError: If project doesn't have GitHub repo or user has no PAT when required
        """
        client = self._get_client(user=user)
        owner, repo = self._get_repo_info(item)
        
        # Prepare issue data
        issue_title = title or item.title
        issue_body = body
        
        if issue_body is None:
            # Build default body from item
            parts = []
            
            if item.description:
                parts.append(item.description)
            
            # Add metadata
            parts.append(f"\n---\n**Agira Item ID:** {item.id}")
            parts.append(f"**Project:** {item.project.name}")
            parts.append(f"**Type:** {item.type.name}")
            
            issue_body = '\n\n'.join(parts)
        
        # Create issue in GitHub without assignee
        # The item will be assigned locally in Agira to track that Copilot is working on it
        try:
            github_issue = client.create_issue(
                owner=owner,
                repo=repo,
                title=issue_title,
                body=issue_body,
                labels=labels,
            )
        except Exception as e:
            # If the API request fails completely, log and re-raise
            logger.error(
                f"Error creating GitHub issue for item {item.id} in {owner}/{repo}: {e}"
            )
            raise
        
        # Store old status for later use (before any changes)
        old_status = item.status
        
        # Assign item locally to Copilot user in Agira and optionally change status to WORKING
        try:
            copilot_user = User.objects.get(username='Copilot')
            
            # Use transaction and select_for_update to prevent race conditions
            with transaction.atomic():
                # Re-fetch the item with a lock to ensure consistency
                locked_item = Item.objects.select_for_update().get(pk=item.pk)
                locked_item.assigned_to = copilot_user
                
                # Change status to WORKING if requested and not already WORKING
                if change_status_to_working and locked_item.status != ItemStatus.WORKING:
                    old_status = locked_item.status
                    locked_item.status = ItemStatus.WORKING
                    logger.info(
                        f"Changed item {item.id} status from {old_status} to WORKING"
                    )
                
                locked_item.save()
            
            # Refresh the item object from database to get the updated values
            # This ensures the returned item object reflects the database state
            item.refresh_from_db()
            
            logger.info(
                f"Assigned item {item.id} to Copilot user locally in Agira"
            )
        except User.DoesNotExist:
            logger.warning(
                f"Copilot user does not exist in Agira. Item {item.id} not assigned locally. "
                f"Please create a user with username 'Copilot' to enable local assignment tracking."
            )
            
            # Even without Copilot user, we can still change the status if requested
            if change_status_to_working and item.status != ItemStatus.WORKING:
                old_status = item.status
                item.status = ItemStatus.WORKING
                item.save()
                logger.info(
                    f"Changed item {item.id} status from {old_status} to WORKING"
                )
        
        # Create mapping
        state = self._map_state(github_issue, 'issue')
        
        mapping = ExternalIssueMapping.objects.create(
            item=item,
            github_id=github_issue['id'],
            number=github_issue['number'],
            kind=ExternalIssueKind.ISSUE,
            state=state,
            html_url=github_issue['html_url'],
        )
        
        # Log activity for issue creation
        self._log_activity(
            item=item,
            verb='github.issue_created',
            summary=f"Created GitHub issue #{github_issue['number']}: {issue_title}",
            actor=actor,
        )
        
        # Log activity for status change if it occurred
        if change_status_to_working and old_status != item.status and item.status == ItemStatus.WORKING:
            from core.services.activity import ActivityService
            activity_service = ActivityService()
            activity_service.log_status_change(
                item=item,
                from_status=old_status,
                to_status=ItemStatus.WORKING,
                actor=actor,
            )
        
        logger.info(
            f"Created GitHub issue #{github_issue['number']} for item {item.id}"
        )
        
        return mapping
    
    def create_draft_pr_for_item(
        self,
        item: Item,
        *,
        branch_name: str,
        base: Optional[str] = None,
        title: Optional[str] = None,
        body: Optional[str] = None,
        actor=None,
        user: Optional[User] = None,
        draft: bool = True,
    ) -> ExternalIssueMapping:
        """
        Create a pull request for an Agira item and record the mapping.

        Used by the Claude queue worker to open the PR *before* Claude runs, so
        the PR reference is deterministic regardless of what Claude reports. The
        head branch must already exist on the remote (the worker pushes an empty
        commit first). Reuses the standard ``ExternalIssueMapping`` (Kind=PR)
        rather than a parallel tracking mechanism.

        Draft is the default: a half-finished run must never look
        review-ready. The worker flips it to ready once the run is clean — for
        ``main`` a human then reviews and merges, for an epic branch the worker
        merges it itself on green CI.

        Args:
            item: Agira item the PR belongs to
            branch_name: Head branch (already pushed), e.g. 'fix/item-42'
            base: Base branch to target (default: the project's default branch)
            title: PR title (default: item.title)
            body: PR body (markdown)
            actor: User performing the action (optional)
            user: User whose GitHub PAT should be used (default: global token)
            draft: Open as a draft PR (default: True)

        Returns:
            Created ExternalIssueMapping (kind=PR)

        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
            ValueError: If project doesn't have GitHub repo configured
        """
        client = self._get_client(user=user)
        owner, repo = self._get_repo_info(item)

        pr_title = title or item.title
        base = base or get_default_branch(item.project)
        github_pr = client.create_pull_request(
            owner=owner,
            repo=repo,
            title=pr_title,
            head=branch_name,
            base=base,
            body=body,
            draft=draft,
        )

        mapping = ExternalIssueMapping.objects.create(
            item=item,
            github_id=github_pr['id'],
            number=github_pr['number'],
            kind=ExternalIssueKind.PR,
            state=self._map_state(github_pr, 'pr'),
            html_url=github_pr['html_url'],
        )

        kind_label = 'draft PR' if draft else 'PR'
        self._log_activity(
            item=item,
            verb='github.pr_created',
            summary=f"Created {kind_label} #{github_pr['number']} → {base}: {pr_title}",
            actor=actor,
        )

        logger.info(
            f"Created {kind_label} #{github_pr['number']} for item {item.id} "
            f"(branch {branch_name} → {base})"
        )

        return mapping

    def find_open_pr_for_branch(
        self,
        item: Item,
        branch_name: str,
        user: Optional[User] = None,
    ) -> Optional[ExternalIssueMapping]:
        """
        Look up an already-open pull request for ``branch_name`` via the API.

        Makes draft-PR creation idempotent: a retried Claude queue job reuses
        the same deterministic branch name as its earlier attempt (see
        ``run_claude_worker._branch_name``), so by the time a retry gets here a
        PR from that earlier attempt may already be open. Checking first (and
        re-checking if creation still races and 422s) lets the worker reuse
        that PR instead of failing on GitHub's "pull request already exists"
        validation error.

        Args:
            item: Agira item the PR would belong to
            branch_name: Head branch to look up, e.g. 'fix/item-42'
            user: User whose GitHub PAT should be used (default: global token)

        Returns:
            The matching ExternalIssueMapping (kind=PR), or None if no open PR
            targets that branch.
        """
        client = self._get_client(user=user)
        owner, repo = self._get_repo_info(item)

        prs = client.list_prs(owner, repo, state='open', head=f'{owner}:{branch_name}')
        if not prs:
            return None

        github_pr = prs[0]
        mapping, _ = ExternalIssueMapping.objects.update_or_create(
            item=item,
            kind=ExternalIssueKind.PR,
            number=github_pr['number'],
            defaults={
                'github_id': github_pr['id'],
                'state': self._map_state(github_pr, 'pr'),
                'html_url': github_pr['html_url'],
            },
        )
        return mapping

    def update_pr_body(
        self,
        item: Item,
        *,
        number: int,
        body: str,
        actor=None,
        user: Optional[User] = None,
    ) -> None:
        """
        Overwrite the body of an existing pull request.

        Used by the Claude queue worker to replace the bootstrap draft-PR body
        with Claude's run summary once a job finishes, so the PR text is
        meaningful content (also indexed into Weaviate for RAG) instead of a
        static placeholder.

        Args:
            item: Agira item the PR belongs to
            number: PR number to update
            body: New PR body (markdown), replaces the existing body entirely
            actor: User performing the action (optional)
            user: User whose GitHub PAT should be used (default: global token)

        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
            ValueError: If project doesn't have GitHub repo configured
        """
        client = self._get_client(user=user)
        owner, repo = self._get_repo_info(item)

        client.update_pr(owner=owner, repo=repo, number=number, body=body)

        self._log_activity(
            item=item,
            verb='github.pr_body_updated',
            summary=f"Updated GitHub PR #{number} body",
            actor=actor,
        )

        logger.info(f"Updated PR #{number} body for item {item.id}")

    def sync_mapping(self, mapping: ExternalIssueMapping) -> ExternalIssueMapping:
        """
        Synchronize an ExternalIssueMapping with GitHub.
        
        Updates state, html_url, and last_synced_at from GitHub.
        
        Args:
            mapping: ExternalIssueMapping to sync
            
        Returns:
            Updated mapping
            
        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
        """
        client = self._get_client()
        owner, repo = self._get_repo_info(mapping.item)
        
        # Fetch from GitHub
        if mapping.kind == ExternalIssueKind.ISSUE:
            github_data = client.get_issue(owner, repo, mapping.number)
        else:  # PR
            github_data = client.get_pr(owner, repo, mapping.number)
        
        # Update mapping
        old_state = mapping.state
        mapping.state = self._map_state(github_data, mapping.kind.lower())
        mapping.html_url = github_data['html_url']
        mapping.github_id = github_data['id']
        mapping.last_synced_at = timezone.now()
        mapping.save()
        
        # Log activity if state changed
        if old_state != mapping.state:
            kind_name = 'issue' if mapping.kind == ExternalIssueKind.ISSUE else 'PR'
            self._log_activity(
                item=mapping.item,
                verb=f'github.{mapping.kind.lower()}_state_changed',
                summary=f"GitHub {kind_name} #{mapping.number} changed from {old_state} to {mapping.state}",
            )
        
        logger.info(
            f"Synced mapping {mapping.id}: {mapping.kind} #{mapping.number} -> {mapping.state}"
        )
        
        return mapping

    def apply_pr_webhook_event(self, pull_request_data: dict) -> dict:
        """
        Apply a GitHub `pull_request` webhook event to the matching mapping.

        The item is found via ``ExternalIssueMapping.github_id`` (written by the
        PR bootstrap) — no guessing from branch name or PR body. Re-delivery of
        the same event is safe: the item only advances Working → Testing while
        it is still Working, and all other writes are plain overwrites of the
        latest known state.

        Since #1076 the merge's *base* branch matters: a sub-issue merging into
        its epic branch is only *integrated* — it reaches Testing together
        with its siblings when the epic PR lands on ``main``. See
        ``_status_after_merge`` and ``_release_integrated_sub_issues``.

        Args:
            pull_request_data: The `pull_request` object from the webhook payload

        Returns:
            Dict describing the outcome: matched, mapping_id, item_id,
            old_state, new_state, item_transitioned, epic_pr_opened
        """
        github_id = pull_request_data.get('id')
        result = {
            'matched': False,
            'mapping_id': None,
            'item_id': None,
            'old_state': None,
            'new_state': None,
            'item_transitioned': False,
            'pr_body_indexed': False,
            'epic_pr_opened': False,
        }

        try:
            mapping = ExternalIssueMapping.objects.select_related('item').get(
                github_id=github_id,
                kind=ExternalIssueKind.PR,
            )
        except ExternalIssueMapping.DoesNotExist:
            logger.info(f"No ExternalIssueMapping for PR github_id={github_id}; ignoring webhook event")
            return result

        item = mapping.item
        old_state = mapping.state
        new_state = self._map_state(pull_request_data, 'pr')

        mapping.state = new_state
        mapping.html_url = pull_request_data.get('html_url') or mapping.html_url
        mapping.last_synced_at = timezone.now()

        # On merge the description is frozen and shipped in the payload for free.
        # Capture it (+ merge metadata) onto the mapping so the post_save signal
        # re-indexes the Weaviate object's `text` from the final PR body — the
        # bootstrap placeholder chunk becomes the real reasoning chunk. Done in
        # this one save() so a single re-index carries all of it, and so we
        # never race the signal's own upsert.
        if new_state == 'merged':
            merged_at = self._parse_github_timestamp(pull_request_data.get('merged_at'))
            if merged_at:
                mapping.merged_at = merged_at
            sha = pull_request_data.get('merge_commit_sha')
            if sha:
                mapping.merge_commit_sha = sha
            # A null/blank body must not blank an existing description. Worker PRs
            # always carry a body; hand-made PRs in the same repo may not.
            body = pull_request_data.get('body')
            if isinstance(body, str) and body.strip():
                mapping.pr_body = body
                result['pr_body_indexed'] = True
                # Mirror the same final body onto the item as the "PR-Description"
                # tab's source. Read-only copy of a terminal state, so it never
                # goes stale even though the item itself keeps changing.
                item.pr_description = body
                item.save(update_fields=['pr_description'])

        mapping.save()

        # Mirror onto the job so the PR status is visible right next to the run
        # (a forgotten commit/merge shows up there instead of only on GitHub).
        ClaudeQueueJob.objects.filter(item=item, pr_number=mapping.number).update(pr_state=new_state)

        result.update({
            'matched': True,
            'mapping_id': mapping.id,
            'item_id': item.id,
            'old_state': old_state,
            'new_state': new_state,
        })

        if old_state != new_state:
            self._log_activity(
                item=item,
                verb='github.pr_state_changed',
                summary=f"GitHub PR #{mapping.number} changed from {old_state} to {new_state}",
            )

        base_ref = ((pull_request_data.get('base') or {}).get('ref') or '')

        if new_state == 'merged' and item.status == ItemStatus.WORKING:
            to_status = self._status_after_merge(item, base_ref)
            if to_status is not None:
                self._transition_after_merge(item, to_status)
                result['item_transitioned'] = True
                if to_status == ItemStatus.TESTING:
                    self._schedule_auto_review(item, result)

        if new_state == 'merged':
            if self._is_main(item, base_ref) and is_epic(item):
                result['sub_issues_released'] = self._release_integrated_sub_issues(item)
            result['epic_pr_opened'] = self._maybe_open_epic_pr(item)
            result['epic_advanced'] = self._advance_epic_chain(item)

        return result

    def apply_pr_state_from_github(self, item: Item, number: int) -> dict:
        """Read PR ``number`` back from GitHub and apply it like a webhook event.

        Used by the queue worker right after it merged a sub-issue PR itself,
        so the merge is recorded — status, PR description, RAG re-index, chain
        nudge — without depending on the webhook arriving. The REST ``pulls``
        object has the same shape as the webhook's ``pull_request`` payload, and
        a later webhook delivery of the same merge is a no-op.
        """
        client = self._get_client()
        owner, repo = self._get_repo_info(item)
        return self.apply_pr_webhook_event(client.get_pr(owner, repo, number))

    @staticmethod
    def _is_main(item: Item, base_ref: str) -> bool:
        # An unknown base is treated as the trunk — the pre-#1076 behaviour.
        # The trunk is the project's default branch (``main``, ``master``, ...).
        return not base_ref or base_ref == get_default_branch(item.project)

    def _schedule_auto_review(self, item: Item, result: dict) -> None:
        """Enqueue a read-only review once the Testing transition is committed.

        Never raises: any failure is logged and recorded as an activity so the
        webhook still answers successfully.
        """
        if not item.project.auto_review_after_merge:
            return

        def _enqueue():
            try:
                from core.services.claude_queue.enqueue import enqueue_review_for_claude
                job, _created = enqueue_review_for_claude(item, actor=None)
            except Exception as e:
                logger.warning("Auto review for item %s not enqueued: %s", item.id, e)
                self._log_activity(
                    item=item,
                    verb="item.auto_review_failed",
                    summary=f"Automatisches Review nicht eingereiht: {e}",
                )
                return
            result["auto_review_job_id"] = job.id
            self._log_activity(
                item=item,
                verb="item.auto_review_enqueued",
                summary=f"Automatisches Review eingereiht (Job #{job.id})",
            )

        transaction.on_commit(_enqueue)

    def _status_after_merge(self, item: Item, base_ref: str) -> Optional[str]:
        """The status a merged PR moves its Working item to, or None (#1076).

        * ``main``: Testing, as before — single issues and the epic itself.
        * An epic branch (``feature/*``): a sub-issue becomes *Integrated*, not
          Testing. Its layer is in the epic, but nothing has reached ``main``
          and nobody has reviewed it yet; it moves on with its siblings when
          the epic PR merges.
        * Any other branch: Testing, as before.

        An epic stays Working on any merge but its own one into ``main``: it
        is the container whose branch collects the layers.
        """
        if self._is_main(item, base_ref):
            return ItemStatus.TESTING
        if is_epic(item):
            return None
        if is_epic_branch(base_ref):
            return ItemStatus.INTEGRATED
        return ItemStatus.TESTING

    def _transition_after_merge(self, item: Item, to_status: str) -> None:
        from core.services.activity import ActivityService

        old_item_status = item.status
        item.status = to_status
        item.save()
        ActivityService().log_status_change(
            item=item,
            from_status=old_item_status,
            to_status=to_status,
        )

    def _release_integrated_sub_issues(self, epic: Item) -> int:
        """Move the epic's Integrated sub-issues to Testing (#1076).

        Triggered by the epic PR landing on ``main``: that is the moment the
        layers become real for everyone, together. Only Integrated children
        move — one somebody already moved on by hand, or one that never made it
        into the epic, is left where it is. Returns how many moved.
        """
        moved = 0
        for sub_issue in epic.children.filter(status=ItemStatus.INTEGRATED):
            self._transition_after_merge(sub_issue, ItemStatus.TESTING)
            moved += 1
        return moved

    def _maybe_open_epic_pr(self, item: Item) -> bool:
        """Open the final epic → ``main`` draft PR once the epic is complete.

        Triggered by the merge of the *last* sub-issue: at that moment the epic
        branch holds the whole assembled slice and there is nothing left to
        wait for. Returns True if a PR was opened or already existed.

        Best-effort by design — this is the hand-off to the human review, and
        failing to create it must not fail the webhook that reported a
        perfectly good merge.
        """
        epic = item.parent
        if epic is None or not all_sub_issues_merged(epic):
            return False
        if self._worker_owns_epic_pr(item):
            return False
        return ensure_epic_pr(epic) is not None

    @staticmethod
    def _worker_owns_epic_pr(item: Item) -> bool:
        """Whether the queue, not this webhook, opens the epic PR for ``item``.

        It does whenever an epic node drives the chain, and while the worker is
        still busy with ``item``'s run: in both cases the worker first brings
        the epic branch up to date with ``main`` (stopping on a conflict) and
        only then opens the epic PR. Opening it from here would race that.
        """
        from core.services.claude_queue.orchestration import active_epic_job_for

        if active_epic_job_for(item) is not None:
            return True
        return ClaudeQueueJob.objects.filter(
            item=item, status=ClaudeQueueJobStatus.RUNNING,
        ).exists()

    def _advance_epic_chain(self, item: Item) -> bool:
        """Nudge the queue's epic chain now that a merge is confirmed (#1079).

        Strictly a nudge. The orchestrator is the queue, which re-derives the
        same decision on every worker poll — this only shortens the gap between
        "the layer landed" and "the next one is released" from a poll interval
        to a moment. It must therefore never fail the webhook: a merge was
        reported correctly whether or not the chain moved.
        """
        from core.services.claude_queue.orchestration import (
            ADVANCE_FINISHED,
            ADVANCE_RELEASED,
            advance_epic_for_item,
        )

        try:
            return advance_epic_for_item(item) in (ADVANCE_RELEASED, ADVANCE_FINISHED)
        except Exception:  # noqa: BLE001 — best effort, see docstring
            logger.exception(
                "Could not advance the epic chain after item #%s merged", item.id
            )
            return False

    def sync_item(self, item: Item) -> int:
        """
        Synchronize all ExternalIssueMappings for an item.
        
        Args:
            item: Agira item to sync
            
        Returns:
            Number of mappings updated
        """
        from core.services.integrations.base import IntegrationError
        
        mappings = item.external_mappings.all()
        count = 0
        
        for mapping in mappings:
            try:
                self.sync_mapping(mapping)
                count += 1
            except IntegrationError as e:
                # Log integration errors but continue with other mappings
                logger.error(
                    f"Failed to sync mapping {mapping.id}: {e}"
                )
            except Exception as e:
                # Catch unexpected errors to prevent partial failures
                logger.exception(
                    f"Unexpected error syncing mapping {mapping.id}: {e}"
                )
        
        return count
    
    def upsert_mapping_from_github(
        self,
        item: Item,
        *,
        number: int,
        kind: str,
    ) -> ExternalIssueMapping:
        """
        Create or update mapping from existing GitHub issue/PR.
        
        Useful when a GitHub issue/PR already exists and needs to be
        mapped to an Agira item.
        
        Args:
            item: Agira item to map to
            number: GitHub issue/PR number
            kind: 'issue' or 'pr'
            
        Returns:
            Created or updated ExternalIssueMapping
            
        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
            ValueError: If project doesn't have GitHub repo or invalid kind
        """
        client = self._get_client()
        owner, repo = self._get_repo_info(item)
        
        # Validate kind
        if kind not in ['issue', 'pr']:
            raise ValueError(f"Invalid kind: {kind}. Must be 'issue' or 'pr'")
        
        # Fetch from GitHub
        if kind == 'issue':
            github_data = client.get_issue(owner, repo, number)
            mapping_kind = ExternalIssueKind.ISSUE
        else:
            github_data = client.get_pr(owner, repo, number)
            mapping_kind = ExternalIssueKind.PR
        
        github_id = github_data['id']
        state = self._map_state(github_data, kind)
        html_url = github_data['html_url']
        
        # Try to find existing mapping
        mapping = None
        
        # First, try by github_id (most reliable)
        try:
            mapping = ExternalIssueMapping.objects.get(github_id=github_id)
            # Update item if different
            if mapping.item != item:
                mapping.item = item
        except ExternalIssueMapping.DoesNotExist:
            pass
        
        # Second, try by (item, kind, number)
        if mapping is None:
            try:
                mapping = ExternalIssueMapping.objects.get(
                    item=item,
                    kind=mapping_kind,
                    number=number,
                )
            except ExternalIssueMapping.DoesNotExist:
                pass
        
        # Create or update
        if mapping is None:
            mapping = ExternalIssueMapping.objects.create(
                item=item,
                github_id=github_id,
                number=number,
                kind=mapping_kind,
                state=state,
                html_url=html_url,
            )
            action = 'created'
        else:
            mapping.state = state
            mapping.html_url = html_url
            mapping.github_id = github_id
            mapping.number = number
            mapping.kind = mapping_kind
            mapping.last_synced_at = timezone.now()
            mapping.save()
            action = 'updated'
        
        logger.info(
            f"{action.capitalize()} mapping for item {item.id}: "
            f"{kind} #{number} (GitHub ID {github_id})"
        )

        # Transient (non-model) attribute so callers that need to distinguish
        # create vs. update — without changing this method's long-established
        # return type — can read it off the returned instance.
        mapping.was_created = (action == 'created')

        return mapping
    
    def import_closed_issues_for_project(
        self,
        project: Project,
        *,
        actor=None,
    ) -> dict:
        """
        Import all closed GitHub issues for a project.
        
        Creates Items with status Closed for each GitHub issue that doesn't
        already have a mapping, links related PRs, and indexes in Weaviate.
        
        Args:
            project: Project to import issues for
            actor: User performing the import (optional)
            
        Returns:
            Dictionary with import statistics:
                - issues_found: Total closed issues found
                - issues_imported: New issues imported
                - prs_linked: PRs linked to issues
                - errors: List of error messages
                
        Raises:
            IntegrationDisabled: If GitHub is disabled
            IntegrationNotConfigured: If GitHub is not configured
            ValueError: If project doesn't have GitHub repo configured
        """
        if not project.github_owner or not project.github_repo:
            raise ValueError(
                f"Project '{project.name}' does not have GitHub repository configured"
            )
        
        client = self._get_client()
        owner = project.github_owner
        repo = project.github_repo
        
        stats = {
            'issues_found': 0,
            'issues_imported': 0,
            'prs_linked': 0,
            'errors': [],
        }
        
        try:
            # Fetch all closed issues with pagination
            page = 1
            per_page = 100
            
            while True:
                issues = client.list_issues(
                    owner=owner,
                    repo=repo,
                    state='closed',
                    per_page=per_page,
                    page=page,
                )
                
                if not issues:
                    break
                
                for github_issue in issues:
                    # Skip pull requests (they have 'pull_request' key)
                    if 'pull_request' in github_issue:
                        continue
                    
                    stats['issues_found'] += 1
                    
                    try:
                        # Check if mapping already exists
                        github_id = github_issue['id']
                        number = github_issue['number']
                        
                        existing_mapping = ExternalIssueMapping.objects.filter(
                            github_id=github_id
                        ).first()
                        
                        if existing_mapping:
                            # Issue already imported, just link PRs
                            logger.info(
                                f"Issue #{number} already exists for item {existing_mapping.item.id}"
                            )
                            # Link PRs for this issue
                            prs_linked = self._link_prs_to_issue(
                                existing_mapping,
                                client,
                                owner,
                                repo,
                            )
                            stats['prs_linked'] += prs_linked
                            continue
                        
                        # Create new item for this issue
                        item = self._create_item_from_github_issue(
                            project=project,
                            github_issue=github_issue,
                            actor=actor,
                        )
                        
                        # Create mapping
                        state = self._map_state(github_issue, 'issue')
                        mapping = ExternalIssueMapping.objects.create(
                            item=item,
                            github_id=github_id,
                            number=number,
                            kind=ExternalIssueKind.ISSUE,
                            state=state,
                            html_url=github_issue['html_url'],
                        )
                        
                        stats['issues_imported'] += 1
                        
                        # Log activity
                        self._log_activity(
                            item=item,
                            verb='github.issue_imported',
                            summary=f"Imported closed GitHub issue #{number}",
                            actor=actor,
                        )
                        
                        logger.info(
                            f"Imported closed issue #{number} as item {item.id}"
                        )
                        
                        # Link PRs for this issue
                        prs_linked = self._link_prs_to_issue(
                            mapping,
                            client,
                            owner,
                            repo,
                        )
                        stats['prs_linked'] += prs_linked
                        
                        # Index in Weaviate
                        try:
                            from core.services.weaviate.service import upsert_instance
                            from core.services.weaviate import is_available
                            
                            if is_available():
                                upsert_instance(item)
                                upsert_instance(mapping)
                        except Exception as e:
                            logger.warning(
                                f"Failed to index item {item.id} in Weaviate: {e}"
                            )
                    
                    except Exception as e:
                        error_msg = f"Error importing issue #{github_issue.get('number', 'unknown')}: {str(e)}"
                        stats['errors'].append(error_msg)
                        logger.error(error_msg, exc_info=True)
                
                # Check if there are more pages
                if len(issues) < per_page:
                    break
                
                page += 1
        
        except Exception as e:
            error_msg = f"Error fetching issues from GitHub: {str(e)}"
            stats['errors'].append(error_msg)
            logger.error(error_msg, exc_info=True)
        
        return stats
    
    def _create_item_from_github_issue(
        self,
        project: Project,
        github_issue: dict,
        actor=None,
    ) -> Item:
        """
        Create an Agira Item from a GitHub issue.
        
        Args:
            project: Project to create item in
            github_issue: GitHub issue data
            actor: User creating the item (optional)
            
        Returns:
            Created Item
        """
        # Extract data from GitHub issue
        title = github_issue.get('title', 'Untitled Issue')
        body = github_issue.get('body', '')
        
        # Build description with metadata
        description_parts = []
        
        if body:
            description_parts.append(body)
        
        # Add GitHub metadata
        description_parts.append(f"\n---\n**GitHub Issue:** #{github_issue.get('number')}")
        description_parts.append(f"**Repository:** {project.github_owner}/{project.github_repo}")
        description_parts.append(f"**URL:** {github_issue.get('html_url')}")
        
        description = '\n\n'.join(description_parts)
        
        # Get default item type
        # Try to find appropriate type based on common naming conventions
        from core.models import ItemType
        
        # Try different common item type names in order of preference
        type_preferences = ['Feature', 'Bug', 'Task', 'Story']
        item_type = None
        
        for type_name in type_preferences:
            item_type = ItemType.objects.filter(is_active=True, name=type_name).first()
            if item_type:
                break
        
        # If none of the preferred types exist, use any active type
        if not item_type:
            item_type = ItemType.objects.filter(is_active=True).first()
        
        if not item_type:
            raise ValueError("No active ItemType found. Please create one first.")
        
        # Create the item
        item = Item.objects.create(
            project=project,
            title=title,
            description=description,
            type=item_type,
            status=ItemStatus.CLOSED,
            assigned_to=actor if actor else None,
        )
        
        return item
    
    def _link_prs_to_issue(
        self,
        mapping: ExternalIssueMapping,
        client: GitHubClient,
        owner: str,
        repo: str,
    ) -> int:
        """
        Link PRs to an issue via timeline events.
        
        Args:
            mapping: Issue mapping
            client: GitHub client
            owner: Repository owner
            repo: Repository name
            
        Returns:
            Number of PRs linked
        """
        try:
            timeline = client.get_issue_timeline(owner, repo, mapping.number)
            
            pr_numbers = set()
            
            # Look for cross-referenced PRs in timeline
            for event in timeline:
                event_type = event.get('event')
                
                # Check for cross-reference events
                if event_type == 'cross-referenced':
                    source = event.get('source', {})
                    if source.get('type') == 'issue':
                        # In GitHub, PRs are also issues
                        issue_data = source.get('issue', {})
                        if 'pull_request' in issue_data:
                            # This is a PR
                            pr_number = issue_data.get('number')
                            if pr_number:
                                pr_numbers.add(pr_number)
            
            # Create mappings for each found PR
            linked_count = 0
            for pr_number in pr_numbers:
                try:
                    # Check if PR mapping already exists
                    existing = ExternalIssueMapping.objects.filter(
                        item=mapping.item,
                        number=pr_number,
                        kind=ExternalIssueKind.PR,
                    ).first()
                    
                    if existing:
                        continue
                    
                    # Use upsert_mapping_from_github to create/update PR mapping
                    self.upsert_mapping_from_github(
                        item=mapping.item,
                        number=pr_number,
                        kind='pr',
                    )
                    linked_count += 1
                    
                    logger.info(f"Linked PR #{pr_number} to item {mapping.item.id}")
                
                except Exception as e:
                    logger.warning(f"Failed to link PR #{pr_number}: {e}")
            
            return linked_count
        
        except Exception as e:
            logger.warning(f"Failed to fetch timeline for issue #{mapping.number}: {e}")
            return 0
