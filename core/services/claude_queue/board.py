"""Derived board state of a queue job (Kanban view of the Agent Queue).

A job's real state is spread over several fields: ``status``, ``kind``,
``completion_uncertain``/``completion_confirmed_at``, ``pr_number``/``pr_state``,
``review_verdict``/``review_report`` and ``review_followup_item``. The board
collapses them into ONE overarching state per job, so "what is running, what
failed, what still needs a merge, how did the reviews turn out" can be read at a
glance. Nothing is persisted: the state is recomputed on every access and so
cannot go stale or disagree with the fields it is derived from.

The "Done" in the review/merge columns is only a mnemonic; the columns do not
repeat it.

States and columns are not 1:1: every state that asks a human to take a look
(unclear result, review deviation with or without follow-up issue, passed with
hints) shares the single column "Überprüfen", and the card names the reason
(``REVIEW_REASONS``). This keeps the board readable on a Full HD screen.
"""

from dataclasses import dataclass
from typing import Dict, Iterable, List

from core.models import (
    ClaudeQueueJob,
    ClaudeQueueJobStatus,
    ClaudeQueueReviewVerdict,
    ItemStatus,
)

# Board state keys.
QUEUED = 'queued'
RUNNING = 'running'
FAILED = 'failed'
UNCERTAIN = 'uncertain'
MERGE_MISSING = 'merge_missing'
DONE = 'done'
REVIEW_DEVIATION = 'review_deviation'
REVIEW_DEVIATION_FOLLOWUP = 'review_deviation_followup'
REVIEW_PASS_HINTS = 'review_pass_hints'
REVIEW_PASS = 'review_pass'

# Column key of the shared attention column.
TO_CHECK = 'to_check'


@dataclass(frozen=True)
class BoardColumn:
    key: str
    label: str
    icon: str
    css: str  # bootstrap colour name, used for header accent
    hint: str
    capped: bool = False  # finished columns only show the newest N cards
    quiet: bool = False  # nothing to do for a human; hideable via the board switch


# Display order, one flat row of columns.
COLUMNS: Dict[str, BoardColumn] = {c.key: c for c in [
    BoardColumn(QUEUED, 'Queued', 'bi-hourglass-split', 'secondary',
                'Wartet auf den Worker (auch: geblockt in der Epic-Kette)'),
    BoardColumn(RUNNING, 'Running', 'bi-play-circle', 'primary',
                'Läuft, wartet auf Abo-Kontingent oder Epic wird orchestriert'),
    BoardColumn(FAILED, 'Failed', 'bi-exclamation-triangle', 'danger',
                'Fehlgeschlagen oder abgebrochen'),
    BoardColumn(TO_CHECK, 'Überprüfen', 'bi-eye', 'warning',
                'Mensch muss draufschauen: Ergebnis unklar/ggf. unvollständig, Review-Abweichung '
                '(mit oder ohne Folge-Issue) oder Review bestanden mit Hinweisen. '
                'Der Grund steht auf der Kachel.'),
    BoardColumn(MERGE_MISSING, 'Merge fehlt', 'bi-git', 'info',
                'Umsetzung fertig, PR ist noch nicht gemergt'),
    BoardColumn(REVIEW_PASS, 'Passed', 'bi-patch-check', 'success',
                'Review ohne Befund bestanden', capped=True, quiet=True),
    BoardColumn(DONE, 'Erledigt', 'bi-check-lg', 'success',
                'Erledigt: Umsetzung gemergt (bzw. ohne PR) oder Review abgehakt (Hinweise gelesen, Folge-Issue/Item geschlossen, Befund überschrieben)', capped=True, quiet=True),
]}


@dataclass(frozen=True)
class ReviewReason:
    label: str
    icon: str
    css: str  # bootstrap badge classes
    hint: str


# Why a card sits in "Überprüfen"; shown as a badge on the card.
REVIEW_REASONS: Dict[str, ReviewReason] = {
    UNCERTAIN: ReviewReason(
        'Unklar / ggf. unvollständig', 'bi-question-circle', 'bg-warning text-dark',
        'Fertig, aber das Ergebnis sieht unvollständig aus bzw. das Review-Urteil ist unklar'),
    REVIEW_DEVIATION: ReviewReason(
        'Abweichung', 'bi-exclamation-diamond', 'bg-danger',
        'Review fand Abweichungen, noch kein Folge-Issue'),
    REVIEW_DEVIATION_FOLLOWUP: ReviewReason(
        'Abweichung + Folge-Issue', 'bi-link-45deg', 'bg-danger',
        'Review fand Abweichungen, ein Folge-Issue wurde angelegt – bis dieses geschlossen ist'),
    REVIEW_PASS_HINTS: ReviewReason(
        'Passed mit Hinweisen', 'bi-lightbulb', 'bg-success',
        'Review bestanden, mit nicht blockierenden Hinweisen'),
}

# Board state -> column key (identity unless the state shares a column).
STATE_COLUMN: Dict[str, str] = {state: TO_CHECK for state in REVIEW_REASONS}

# States whose cards are capped inside a column that is otherwise not capped:
# "Passed mit Hinweisen" piles up over time, the other reasons must never be hidden.
_CAPPED_STATES = {REVIEW_PASS_HINTS}


def column_for_state(state: str) -> str:
    return STATE_COLUMN.get(state, state)


_QUEUED_STATUSES = (ClaudeQueueJobStatus.QUEUED, ClaudeQueueJobStatus.BLOCKED)
_RUNNING_STATUSES = (
    ClaudeQueueJobStatus.RUNNING,
    ClaudeQueueJobStatus.ORCHESTRATING,
    ClaudeQueueJobStatus.WAITING_LIMIT,
)
_FAILED_STATUSES = (ClaudeQueueJobStatus.FAILED, ClaudeQueueJobStatus.CANCELLED)


def _finding_resolved(job) -> bool:
    if job.review_overridden_at:
        return True
    if job.item.status == ItemStatus.CLOSED:
        return True
    followup = job.review_followup_item
    return followup is not None and followup.status == ItemStatus.CLOSED


def derive_board_state(job: ClaudeQueueJob, hint_count=None) -> str:
    """Return the board state key of ``job``.

    ``hint_count`` may be passed when the caller already knows it, to avoid
    re-parsing the review report; otherwise it is read from the job.
    """
    status = job.status
    if status in _QUEUED_STATUSES:
        return QUEUED
    if status in _RUNNING_STATUSES:
        return RUNNING
    if status in _FAILED_STATUSES:
        return FAILED

    # status == DONE from here on.
    if job.is_review:
        verdict = job.review_verdict
        if verdict == ClaudeQueueReviewVerdict.PASS:
            n = job.review_hint_count if hint_count is None else hint_count
            if n and job.review_hints_acknowledged_at:
                return DONE
            return REVIEW_PASS_HINTS if n else REVIEW_PASS
        if verdict in (ClaudeQueueReviewVerdict.DEVIATIONS, ClaudeQueueReviewVerdict.UNCLEAR):
            # A finding that has been dealt with leaves the attention columns:
            # overridden by a human, the item closed anyway, or the follow-up
            # issue (which carries its own review) closed.
            if _finding_resolved(job):
                return DONE
            if verdict == ClaudeQueueReviewVerdict.UNCLEAR:
                return UNCERTAIN
            return REVIEW_DEVIATION_FOLLOWUP if job.review_followup_item_id else REVIEW_DEVIATION
        # A review that finished without any verdict.
        return UNCERTAIN

    if job.completion_uncertain and not job.is_completion_confirmed:
        return UNCERTAIN
    # A finished triage/readiness check is read-only: no PR, nothing to merge.
    if job.is_triage or job.is_readiness:
        return DONE
    if job.pr_number and job.pr_state not in ('merged', 'closed'):
        return MERGE_MISSING
    # A PR closed without a merge can never be merged any more (there was no
    # implementation, or it was finished by hand): "Merge fehlt" would stay
    # true forever, so it counts as dealt with. The card says "PR geschlossen".
    return DONE


@dataclass
class Board:
    columns: List[BoardColumn]
    cards: Dict[str, list]
    hidden: Dict[str, int]

    @property
    def lanes(self):
        return [
            {'column': c, 'jobs': self.cards[c.key], 'hidden': self.hidden[c.key]}
            for c in self.columns
        ]


def build_board(jobs: Iterable[ClaudeQueueJob], cap: int = 15) -> Board:
    """Sort ``jobs`` (newest first) into columns; capped columns keep ``cap`` cards.

    Capping counts per state, so in "Überprüfen" only the "Passed mit Hinweisen"
    cards are capped and unclear runs or deviations are always shown.
    """
    cards = {key: [] for key in COLUMNS}
    hidden = {key: 0 for key in COLUMNS}
    per_state: Dict[str, int] = {}
    for job in jobs:
        state = derive_board_state(job)
        column = column_for_state(state)
        job.board_state = state
        job.board_reason = REVIEW_REASONS.get(state)
        if COLUMNS[column].capped or state in _CAPPED_STATES:
            if per_state.get(state, 0) >= cap:
                hidden[column] += 1
                continue
            per_state[state] = per_state.get(state, 0) + 1
        cards[column].append(job)
    return Board(columns=list(COLUMNS.values()), cards=cards, hidden=hidden)
