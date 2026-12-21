"""One run: every configured source, its tasks, and what came out of them.

The shape follows the legacy tool — take the mandatory tasks plus a random sample,
search each one, skip whatever the database already knows, download what is new, and
stop at the daily quota — with three things done properly:

* the work goes through the :class:`~ricercar.sources.base.Source` protocol, so
  nothing here knows which tracker it is talking to;
* failures are graded rather than retried blindly (see :mod:`ricercar.retry`): a
  timeout is retried, an expired session is logged in again, and a page whose
  selectors no longer match is **saved** (page, screenshot, trace — see
  :mod:`ricercar.diagnostics`) and the task is skipped;
* an interrupt (Ctrl-C, SIGTERM) finishes the torrent in hand, records the state,
  says so in the notification, and stops — the next run resumes where this one
  stopped (see :mod:`ricercar.state`).

When resuming, only the tasks left unfinished from the previous run are picked —
random sampling is skipped until all pending work is cleared.  This prevents the
task set from growing monotonically across successive interrupted runs.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import signal
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import FrameType
from typing import Any

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeout
from rich.progress import Progress, TaskID

from ricercar.browser import BrowserSession, managed_browser
from ricercar.browser.navigation import CF_WAIT_TIMEOUT
from ricercar.categories import CategoryDiff, check_categories
from ricercar.config import SearchTask, Settings, get_settings
from ricercar.diagnostics import Recorder
from ricercar.discovery import DiscoveredUploader
from ricercar.history import TaskHistory, TaskYield, configured_task_keys
from ricercar.log import get_logger
from ricercar.models import SearchHit
from ricercar.notify import Notifier
from ricercar.notify.progress import (
    ProgressReporter,
    ProgressSnapshot,
    current_activity,
    report_activity,
)
from ricercar.parser import TorrentError, parse_file
from ricercar.progress import new_progress
from ricercar.repository import TorrentRepository
from ricercar.retry import Policies, call
from ricercar.sources import Source, enabled_sources
from ricercar.sources.base import (
    SelectorsBrokenError,
    SessionExpiredError,
    SiteUnderMaintenanceError,
    TorrentUnavailableError,
)
from ricercar.state import StateStore, task_key
from ricercar.testing import FixtureRouter

MAX_TASK_FAILURES = 2
"""How many tasks may fail in a row before the rest of a source is skipped.

One broken page is a bad page; two in a row mean the site changed, and continuing
would only produce more copies of the same evidence.
"""

MAX_MAINTENANCE_FAILURES = 3
"""How many tasks may exhaust maintenance retries in a row before skipping the source.

Each exhausted task already waited through the full exponential maintenance back-off
(default ~18 minutes), so three in a row mean a prolonged outage — stop burning
remaining tasks and leave them for the next scheduled cycle.
"""

MIN_SEARCH_PAGE_TIMEOUT = 300.0
"""Minimum seconds to wait for one search page, including its initial form submission."""

MIN_DOWNLOAD_TIMEOUT = 180.0
"""Minimum seconds to wait for one torrent fetch attempt before treating CDP as hung."""

LISTED_STALE = 9999
"""How many dead-looking tasks the end-of-run warning names before it says "… and N more".

The list is 5,969 tasks long in the real configuration, so a warning that named all of
them would be a wall of text; ``ricercar tasks --stale`` prints every one of them.
"""

PAUSE_TICK = 0.5
"""Seconds between checks while waiting out ``quota.page_delay_seconds``.

Short enough that an interrupt is noticed at once, long enough that the countdown is not
redrawn thousands of times.
"""


async def wait_between_pages(
    delay: float,
    *,
    stop: Callable[[], bool],
    on_tick: Callable[[float], None] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: Callable[[], float] = time.monotonic,
) -> float:
    """Wait out *delay* seconds, unless *stop* asks to give up first.

    Returns the seconds actually waited. *on_tick* is handed the time left on every tick,
    which is what puts a countdown on the progress line: a minute of silence looks like a
    hang, and waiting out a minute of Ctrl-C is worse than the thing being guarded
    against.

    ``sleep`` and ``now`` are injectable so the wait can be tested without waiting (the
    same shape :func:`ricercar.retry.call` uses for its backoff).
    """
    started = now()
    deadline = started + delay
    if delay > 0:
        report_activity("Waiting between pages", wait_seconds=delay)
    while (remaining := deadline - now()) > 0:
        if stop():
            break
        if on_tick is not None:
            on_tick(remaining)
        await sleep(min(remaining, PAUSE_TICK))
    if delay > 0:
        report_activity("Page delay complete")
    return now() - started


def describe_task(task: SearchTask) -> str:
    """A search task in one line, for logs and progress bars."""
    parts = [task.text or "(everything)"]
    if task.author:
        parts.append(f"by {task.author}")
    if task.category is not None:
        parts.append(f"in category {task.category}")
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class PlannedSearch:
    """One search to run, and the configured task it came from.

    A configured task can stand for many searches (see :meth:`Source.expand`), and the
    history is kept per *configured* task — that is the thing you would delete from the
    config — while progress, resume and the quota deal in searches. So each search keeps
    both: itself, and the task that asked for it.
    """

    task: SearchTask
    origin: str
    """Task key of the configured task."""
    label: str
    """That task in one line, for the history and the report."""

    @property
    def key(self) -> str:
        """Task key of the search itself, as the resume state knows it."""
        return task_key(self.task)


_TASK_KEY_RE = re.compile(
    r"^text=(?P<text>.*)\|author=(?P<author>.*)\|category=(?P<category>[^|]*)$",
    re.DOTALL,
)


def _task_from_key(key: str) -> SearchTask:
    """Reverse :func:`task_key` — reconstruct a :class:`SearchTask` from its key.

    Key format: ``text=<text>|author=<author>|category=<category>`` where empty
    fields mean the value was ``None``/``""``/``0``. Handles ``|`` inside ``text``
    or ``author`` (such as an uploader handle like ``sp|Grunt``) without truncating.
    """
    match = _TASK_KEY_RE.match(key)
    if match is not None:
        text = match.group("text")
        raw_author = match.group("author")
        raw_category = match.group("category")
        author: str | None = raw_author if raw_author else None
        category: int | None = int(raw_category) if raw_category.isdigit() else None
        return SearchTask(text=text, author=author, category=category)

    text = ""
    author = None
    category = None
    for part in key.split("|"):
        if part.startswith("text="):
            text = part.removeprefix("text=")
        elif part.startswith("author="):
            raw = part.removeprefix("author=")
            author = raw if raw else None
        elif part.startswith("category="):
            raw = part.removeprefix("category=")
            category = int(raw) if raw.isdigit() else None
    return SearchTask(text=text, author=author, category=category)


def _origin_from_key(key: str) -> str:
    """Return the origin (parent task key) for a concrete search key.

    The concrete key carries the *expanded* category, while the origin is the
    unexpanded task key with an empty/default category.  Stripping the category
    part leaves the origin.
    """
    return re.sub(r"\|category=[^|]*$", "", key)


def _describe_from_key(key: str) -> str:
    """A human-readable label for a concrete search key."""
    return describe_task(_task_from_key(key))


@dataclass(slots=True)
class _TaskRun:
    """What one configured task contributed to the run in progress."""

    label: str
    searches: int = 0
    hits: int = 0
    stored: int = 0


class Shutdown:
    """A flag the signal handlers set, so a run can stop at the next safe point."""

    def __init__(self) -> None:
        self.requested = False
        self.reason = ""
        self._previous: dict[int, Any] = {}

    def request(self, reason: str) -> None:
        """Ask the run to stop (also the way a test or the scheduler asks)."""
        if not self.requested:
            self.reason = reason
        self.requested = True

    def install(self) -> None:
        """Catch SIGINT/SIGTERM for the duration of a run.

        Signals can only be handled from the main thread (the scheduler runs a run in
        a worker), and whatever was installed before — apscheduler's own handlers, for
        instance — is put back by :meth:`restore`.
        """
        if threading.current_thread() is not threading.main_thread():
            return
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self._previous[sig] = signal.signal(sig, self._handle)
            except (ValueError, OSError, AttributeError):
                continue

    def restore(self) -> None:
        """Put the previous handlers back."""
        for sig, handler in self._previous.items():
            signal.signal(sig, handler)
        self._previous.clear()

    def _handle(self, signum: int, _frame: FrameType | None) -> None:
        try:
            self.request(signal.Signals(signum).name)
        except ValueError:  # pragma: no cover - a signal without a name
            self.request(str(signum))


@dataclass(slots=True)
class SourceOutcome:
    """What one source contributed to a run."""

    source: str
    tasks: int = 0
    done: int = 0
    hits: int = 0
    """Result rows seen."""
    known: int = 0
    """Rows the database already had (URL) or content it already had (MD5)."""
    downloaded: int = 0
    """Download attempts, including failures and duplicate content."""
    stored: int = 0
    """New rows written."""
    budget: int = 0
    """Estimated cumulative storage allowance at the last quota check."""
    not_stored_details: list[str] = field(default_factory=list)
    stored_torrents: list[str] = field(default_factory=list)
    stored_by_author: dict[str, list[str]] = field(default_factory=dict)
    completed_tasks: list[str] = field(default_factory=list)
    new_authors: list[str] = field(default_factory=list)
    """Uploader handles seen for the first time this run."""
    category_diff: CategoryDiff | None = None
    """Set when the live category list diverges from the bundled snapshot."""
    structure_changed: bool = False
    """Set when a confirmed site structure change (categories or selectors) halted the run."""
    selector_issues: list[str] = field(default_factory=list)
    """Unique structural selector issues observed when the site stopped matching selectors."""
    selector_suggestions: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    """Auto-detected replacement selector candidates: ``{key: (current, suggested, reason)}``."""
    structure_evidence_dir: str = ""
    """Path to the saved failure capture directory for a confirmed structure change."""
    failures: int = 0
    """Task-level failures: a search page, session or browser that could not be used.
    A single torrent that could not be stored is reported in ``not_stored_details``
    instead, and does not make the task failed or keep it pending.
    """
    failure_details: list[str] = field(default_factory=list)
    task_status: dict[str, str] = field(default_factory=dict)
    task_results: dict[str, list[str]] = field(default_factory=dict)
    stale: int = 0
    """Tasks that have found nothing for long enough to be worth removing."""
    elapsed: float = 0.0
    skipped: str = ""
    """Why the source did nothing: a used-up quota, no tasks, or a failure."""
    aborted: bool = False
    """Whether the source could not be driven at all (no browser, no session)."""

    def describe(self) -> str:
        if self.skipped:
            return f"{self.source}: skipped — {self.skipped}"
        dead = f", {self.stale} task(s) look dead" if self.stale else ""
        cats = ", categories changed" if self.category_diff else ""
        na = f", {len(self.new_authors)} new uploader(s)" if self.new_authors else ""
        return (
            f"{self.source}: {self.done}/{self.tasks} task(s), {self.stored} stored "
            f"({self.downloaded} download attempts, {self.known} already known, {self.hits} seen), "
            f"{na}{cats}, {self.failures} failure(s){dead}, "
            f"{self.elapsed:.0f}s"
        )


@dataclass(slots=True)
class RunOutcome:
    """What a whole run did."""

    sources: list[SourceOutcome] = field(default_factory=list)
    interrupted: bool = False
    elapsed: float = 0.0

    @property
    def stored(self) -> int:
        return sum(outcome.stored for outcome in self.sources)

    @property
    def failures(self) -> int:
        return sum(outcome.failures for outcome in self.sources)

    @property
    def stale(self) -> int:
        """How many tasks look dead across every source (see :mod:`ricercar.history`)."""
        return sum(outcome.stale for outcome in self.sources)

    @property
    def failed(self) -> bool:
        """Whether a source could not be driven at all (as opposed to having nothing to do)."""
        return any(outcome.aborted for outcome in self.sources)

    @property
    def structure_changed(self) -> bool:
        """Whether any source halted due to a confirmed site structure change."""
        return any(outcome.structure_changed for outcome in self.sources)

    def describe(self) -> str:
        head = "interrupted, " if self.interrupted else ""
        return (
            f"{head}{self.stored} new torrent(s) in {self.elapsed:.0f}s "
            f"across {len(self.sources)} source(s), {self.failures} failure(s)"
        )


class Runner:
    """Runs the configured sources once.

    Everything it needs is injectable, so a run can be driven offline, limited to a
    few torrents, or against a fake source without touching the configuration.
    """

    def __init__(
        self,
        cfg: Settings | None = None,
        *,
        sources: Sequence[Source] | None = None,
        offline: Path | None = None,
        limit: int | None = None,
        resume: bool | None = None,
        shutdown: Shutdown | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        self.cfg = cfg or get_settings()
        self.sources = list(sources) if sources is not None else enabled_sources(self.cfg)
        self.offline = offline
        self.limit = limit
        self.resume = self.cfg.run.resume if resume is None else resume
        self.shutdown = shutdown or Shutdown()
        self.policies = Policies.from_config(self.cfg.retry)
        self.state = StateStore(Path(self.cfg.run.state_file))
        self.history = TaskHistory(Path(self.cfg.run.task_history_file))
        self.recorder = Recorder(
            Path(self.cfg.diagnostics.failures_dir),
            save_traces=self.cfg.diagnostics.save_traces,
            save_screenshots=self.cfg.diagnostics.save_screenshots,
            save_page_html=self.cfg.diagnostics.save_page_html,
        )
        self.notifier = notifier if notifier is not None else Notifier.from_config(self.cfg.notify)
        self.repo = TorrentRepository(self.cfg.db_path)
        from ricercar.discovery import DiscoveredUploaders

        self.discovered = DiscoveredUploaders(Path(self.cfg.run.discovered_uploaders_file))

    # ── Entry point ─────────────────────────────────────────────────────

    async def run(self) -> RunOutcome:
        """Search every configured source once and report what happened."""
        log = get_logger()
        started = time.monotonic()
        outcome = RunOutcome()
        self.shutdown.install()
        try:
            with self.repo, new_progress() as progress:
                try:
                    for source in self.sources:
                        if self.shutdown.requested:
                            log.warning(
                                "Interrupted ({}) — not starting {}",
                                self.shutdown.reason,
                                source.name,
                            )
                            break
                        outcome.sources.append(await self._run_source(source, progress))
                finally:
                    self.state.save()
                    self.history.save()
                    self.discovered.save()
        finally:
            self.shutdown.restore()

        outcome.interrupted = self.shutdown.requested
        outcome.elapsed = time.monotonic() - started
        log.info("Run finished: {}", outcome.describe())
        if outcome.stale:
            log.warning(
                "{} task(s) have found nothing for at least {} day(s) — review the task "
                "list with `ricercar tasks`",
                outcome.stale,
                self.cfg.run.stale_task_days,
            )
        return outcome

    # ── One source ──────────────────────────────────────────────────────

    async def _run_source(self, source: Source, progress: Progress) -> SourceOutcome:
        log = get_logger()
        started = time.monotonic()
        outcome = SourceOutcome(source=source.name)

        budget = self._budget(source)
        outcome.budget = budget
        tasks = self._tasks_for(source)
        outcome.tasks = len(tasks)

        if not budget:
            outcome.skipped = "the daily quota is used up"
            log.warning(
                "{}: not running — {} torrent(s) of today's {} are already stored",
                source.name,
                self.repo.count_today_from(source.host),
                source.settings.quota.limit_torrents_one_day,
            )
            return outcome
        if not tasks:
            outcome.skipped = "no tasks to run"
            log.warning("{}: not running — no tasks left to do", source.name)
            return outcome

        log.info(
            "{}: {} task(s), room for {} more torrent(s)",
            source.name,
            len(tasks),
            budget,
        )
        await self.notifier.run_started(
            source.name,
            [plan.task for plan in tasks],
            budget=budget,
            run_limit=self.limit,
        )

        stale: list[TaskYield] = []
        task_results = outcome.task_results
        outcome.task_status = {plan.key: "not run" for plan in tasks}
        categories_changed: bool = False
        reporter = ProgressReporter(
            self.notifier,
            self.cfg.notify,
            source.name,
            tasks=len(tasks),
            budget=budget,
            run_limit=self.limit,
            snapshot=lambda: ProgressSnapshot(
                completed=tuple(outcome.completed_tasks),
                attempted=outcome.downloaded,
                stored=outcome.stored,
                torrents=tuple(outcome.stored_torrents),
                not_stored=tuple(outcome.not_stored_details),
                issues=tuple(outcome.failure_details),
                budget=outcome.budget,
            ),
        )
        reporter.start()
        try:
            async with managed_browser(source, self.cfg) as session:
                # Check whether the forum-section structure has changed.  We ask the
                # live site (or the offline fixtures) for the current category list and
                # compare it with the bundled snapshot.  If something has changed the
                # pipeline skips the search and reports the difference through the
                # notifier.
                check_page = await session.context.new_page()
                try:
                    report_activity("Checking category list and login")
                    await call(
                        f"{source.name} categories check",
                        lambda: source.ensure_logged_in(check_page),
                        policies=self.policies,
                    )
                    from ricercar.sources.rutracker.categories import (  # noqa: PLC0415
                        fetch_categories,
                    )

                    live = await fetch_categories(check_page)
                    diff = check_categories(live)
                    if diff is not None:
                        outcome.category_diff = diff
                        outcome.structure_changed = True
                        categories_changed = True
                        log.warning(
                            "{}: category structure changed — skipping search, "
                            "run `ricercar categories check` for details",
                            source.name,
                        )
                except Exception as exc:
                    reason = (
                        "login/session"
                        if isinstance(exc, SessionExpiredError)
                        else type(exc).__name__
                    )
                    outcome.failure_details.append(
                        f"Category check failed ({reason}); "
                        "the category structure could not be verified. Search was attempted anyway."
                    )
                    log.warning("{}: failed to check categories, continuing anyway", source.name)
                finally:
                    await check_page.close()

                if not categories_changed:
                    stale, task_results = await self._drive(
                        source, session, tasks, budget, outcome, progress
                    )
        except SessionExpiredError as exc:
            outcome.failures += 1
            outcome.aborted = True
            outcome.skipped = "no usable session"
            outcome.failure_details.append(
                "Login failed: no usable session. Complete Cloudflare verification and "
                "sign in in the attached browser, then retry."
            )
            log.error("{}: {}", source.name, exc)
        except SiteUnderMaintenanceError as exc:
            outcome.failures += 1
            outcome.aborted = True
            outcome.skipped = "tracker unavailable (maintenance or 5xx error)"
            outcome.failure_details.append(
                f"Tracker returned maintenance or gateway error during setup ({exc}). "
                "The next scheduled run will try again."
            )
            log.error("{}: {}", source.name, exc)
        except (PlaywrightError, OSError) as exc:
            outcome.failures += 1
            outcome.aborted = True
            outcome.skipped = "browser/network navigation failed"
            outcome.failure_details.append(
                f"Browser/network navigation failed ({type(exc).__name__}). "
                "Check tracker access and the attached browser; the run could not complete."
            )
            log.error("{}: {}", source.name, exc)
        except RuntimeError as exc:
            # The browser is not running, or it has no tab open.
            outcome.failures += 1
            outcome.aborted = True
            outcome.skipped = str(exc).splitlines()[0]
            outcome.failure_details.append(
                "Browser connection or run setup failed. Check that the browser is running "
                "and its configured CDP endpoint is reachable."
            )
            log.error("{}: {}", source.name, exc)
        finally:
            await reporter.stop()
            outcome.stale = len(stale)
            outcome.elapsed = time.monotonic() - started
            if outcome.aborted:
                for key, status in outcome.task_status.items():
                    if status in ("not run", "incomplete"):
                        outcome.task_status[key] = "blocked"
            reviews = self._task_reviews(source, outcome)
            completed_keys = {stat.key for _, stat, status in reviews if status == "completed"}
            stale = [stat for stat in stale if stat.key in completed_keys]
            outcome.stale = len(stale)
            unfinished_labels = {
                plan.label for plan in tasks if outcome.task_status.get(plan.key) != "completed"
            }
            for label in unfinished_labels:
                if label in task_results and not task_results[label]:
                    del task_results[label]
            # Build per-task history stats from the cache for all tasks (used by
            # notify to report last-hit times for tasks that found nothing).
            _task_history: dict[str, TaskYield] = {}
            _yields = self.history.yields(source.name)
            for plan in tasks:
                if (
                    plan.label not in unfinished_labels
                    and (stat := _yields.get(plan.origin)) is not None
                ):
                    _task_history[plan.label] = stat
            await self.notifier.run_finished(
                source.name,
                tasks=len(tasks),
                downloaded=outcome.downloaded,
                stored=outcome.stored,
                new_authors=outcome.new_authors,
                budget=outcome.budget,
                run_limit=self.limit,
                category_diff=outcome.category_diff,
                selector_issues=outcome.selector_issues,
                selector_suggestions=outcome.selector_suggestions,
                structure_evidence_dir=outcome.structure_evidence_dir,
                elapsed=outcome.elapsed,
                interrupted=self.shutdown.requested,
                failures=outcome.failures,
                failure_details=outcome.failure_details,
                not_stored_details=outcome.not_stored_details,
                stale=[stat.description or stat.key for stat in stale],
                stale_days=self.cfg.run.stale_task_days,
                task_results=task_results,
                task_history=_task_history or None,
                task_reviews=reviews,
                candidate_uploaders=self._candidate_uploaders(source),
                uncovered_stored_authors=self._uncovered_stored_authors(source, outcome),
                stale_runs=self.cfg.run.stale_task_runs,
            )
        return outcome

    def _task_reviews(
        self,
        source: Source,
        outcome: SourceOutcome,
    ) -> list[tuple[SearchTask, TaskYield, str]]:
        history = self.history.yields(source.name)
        configured = {
            task_key(task): task
            for task in (*source.settings.must_complete_tasks, *source.settings.tasks)
        }
        reviews = []
        for key, task in configured.items():
            states = {
                outcome.task_status.get(task_key(concrete), "not run")
                for concrete in source.expand(task)
            }
            if "failed" in states:
                status = "failed"
            elif "blocked" in states:
                status = "blocked"
            elif "incomplete" in states or ("completed" in states and "not run" in states):
                status = "incomplete"
            elif states == {"completed"}:
                status = "completed"
            else:
                status = "not run"
            reviews.append((task, history.get(key, TaskYield(key=key)), status))
        return reviews

    def _candidate_uploaders(self, source: Source) -> list[DiscoveredUploader]:
        configured = (*source.settings.must_complete_tasks, *source.settings.tasks)
        candidates = []
        for uploader in self.discovered.unconfirmed(source.name):
            matches = [
                task
                for task in configured
                if task.author
                and task.author.casefold() == uploader.author.casefold()
                and not task.text
            ]
            sections: set[int] = set()
            for task in matches:
                if isinstance(task.category, int):
                    sections.add(task.category)
                else:
                    sections.update(source.settings.categories.values())
            if (not uploader.sections_seen and matches) or (
                uploader.sections_seen and set(uploader.sections_seen).issubset(sections)
            ):
                continue
            candidates.append(uploader)
        return candidates

    def _uncovered_stored_authors(
        self, source: Source, outcome: SourceOutcome
    ) -> dict[str, list[str]]:
        """Authors who contributed newly stored torrents this run and lack an author task."""
        if not outcome.stored_by_author:
            return {}
        configured = (*source.settings.must_complete_tasks, *source.settings.tasks)
        covered_authors = {
            task.author.casefold() for task in configured if task.author and not task.text
        }
        return {
            author: list(names)
            for author, names in outcome.stored_by_author.items()
            if author.casefold() not in covered_authors
        }

    async def _drive(
        self,
        source: Source,
        session: BrowserSession,
        plans: Sequence[PlannedSearch],
        budget: int,
        outcome: SourceOutcome,
        progress: Progress,
    ) -> tuple[list[TaskYield], dict[str, list[str]]]:
        """Work through the searches in two tabs: results, and downloads.

        Returns ``(stale_tasks, task_results)`` where *stale_tasks* are tasks that look
        dead after this run (see :mod:`ricercar.history`) and *task_results* maps each
        task label to the torrent names it stored.
        """
        log = get_logger()
        results_page = await session.context.new_page()
        topic_page = await session.context.new_page()
        # Order matters: Rich displays bars in creation order — torrents (quota) on top,
        # then tasks, then per-task sub-bars (browsing, downloading).
        torrents_bar = progress.add_task(f"{source.name}: torrents", total=budget)
        tasks_bar = progress.add_task(f"{source.name}: tasks", total=len(plans))
        failures_in_a_row = 0
        maintenance_in_a_row = 0
        run_yields: dict[str, _TaskRun] = {}
        task_results = outcome.task_results
        connected_at = time.monotonic()
        rotation_seconds = self.cfg.browser.artifact_rotation_hours * 3600
        try:
            await self._prepare(source, session, results_page, topic_page)

            for plan in plans:
                task = plan.task
                if self.shutdown.requested:
                    log.warning(
                        "Interrupted ({}) — stopping after this torrent", self.shutdown.reason
                    )
                    break
                remaining = self._budget(source, stored=outcome.stored)
                outcome.budget = outcome.stored + remaining
                progress.update(torrents_bar, total=outcome.budget, completed=outcome.stored)
                if remaining <= 0:
                    reason = (
                        "the per-run limit is reached"
                        if self.limit is not None and outcome.stored >= self.limit
                        else "the rolling 24-hour quota is used up"
                    )
                    log.info("{}: {}", source.name, reason)
                    break
                log.debug(
                    "{}: room for {} more torrent(s); {} stored this run",
                    source.name,
                    remaining,
                    outcome.stored,
                )

                if time.monotonic() - connected_at >= rotation_seconds:
                    report_activity("Recycling browser temporary artifacts")
                    await self.recorder.stop()
                    await results_page.close()
                    await topic_page.close()
                    await session.reconnect(source.settings.connect_url, self.cfg)
                    connected_at = time.monotonic()
                    results_page = await session.context.new_page()
                    topic_page = await session.context.new_page()
                    await self._prepare(source, session, results_page, topic_page)

                seen_before = outcome.hits
                stored_before = outcome.stored
                outcome.task_status[plan.key] = "incomplete"
                progress_label = describe_task(task)
                report_activity("Starting search", task=progress_label)
                task_torrents: list[str] = []
                try:
                    finished, task_torrents = await self._run_task(
                        source,
                        plan,
                        results_page,
                        topic_page,
                        remaining,
                        outcome,
                        progress,
                        torrents_bar,
                    )
                except SelectorsBrokenError as exc:
                    outcome.task_status[plan.key] = "failed"
                    failures_in_a_row += 1
                    maintenance_in_a_row = 0
                    outcome.failures += 1
                    outcome.failure_details.append(
                        f"Search page structure was not recognized: {plan.label}."
                    )
                    captured = await self.recorder.capture(
                        results_page, "selectors", issues=exc.issues
                    )
                    log.error(
                        "{}: the page does not match the selectors any more — {}",
                        source.name,
                        "; ".join(exc.issues),
                    )
                    if failures_in_a_row >= MAX_TASK_FAILURES:
                        outcome.skipped = "the site stopped matching the selectors"
                        await self._record_structure_change(
                            source, results_page, outcome, exc.issues, captured
                        )
                        log.error(
                            "{}: {} task(s) failed in a row; skipping the rest of this source",
                            source.name,
                            failures_in_a_row,
                        )
                        break
                    continue
                except SiteUnderMaintenanceError as exc:
                    outcome.task_status[plan.key] = "failed"
                    maintenance_in_a_row += 1
                    outcome.failures += 1
                    outcome.failure_details.append(
                        "Tracker maintenance or access challenge persisted after retries: "
                        f"{plan.label}."
                    )
                    log.warning(
                        "{}: {} — the site is under maintenance, gave up after {} attempt(s)",
                        source.name,
                        describe_task(task),
                        self.policies.maintenance.attempts,
                    )
                    await self.recorder.capture(results_page, "maintenance", note=str(exc))
                    # Maintenance is not a selector failure, so do not count it towards
                    # failures_in_a_row — that counter guards against a site redesign.
                    # However, if several consecutive tasks exhaust the full maintenance
                    # back-off, abort the source cleanly for the next scheduled cycle.
                    if maintenance_in_a_row >= MAX_MAINTENANCE_FAILURES:
                        outcome.skipped = "the site remained under maintenance"
                        log.error(
                            "{}: {} task(s) exhausted maintenance retries in a row; "
                            "skipping the rest of this source until the next run",
                            source.name,
                            maintenance_in_a_row,
                        )
                        break
                    continue
                except PlaywrightTimeout as exc:
                    outcome.task_status[plan.key] = "failed"
                    maintenance_in_a_row = 0
                    issues = await self._diagnose(source, results_page)
                    outcome.failures += 1
                    outcome.failure_details.append(
                        f"Search timed out after retries: {plan.label}. "
                        "Check network access, Cloudflare verification and the browser session."
                    )
                    captured = None
                    try:
                        async with asyncio.timeout(30):
                            captured = await self.recorder.capture(
                                results_page,
                                "selectors" if issues else "timeout",
                                issues=issues,
                                note=str(exc),
                            )
                    except TimeoutError:
                        log.warning(
                            "{}: browser did not respond while saving timeout evidence for {}",
                            source.name,
                            describe_task(task),
                        )
                    if issues:
                        failures_in_a_row += 1
                        log.error(
                            "{}: giving up on {} — {}",
                            source.name,
                            describe_task(task),
                            "; ".join(issues),
                        )
                        if failures_in_a_row >= MAX_TASK_FAILURES:
                            outcome.skipped = "the site stopped matching the selectors"
                            await self._record_structure_change(
                                source, results_page, outcome, issues, captured
                            )
                            break
                    else:
                        failures_in_a_row = 0
                        log.warning(
                            "{}: {} timed out, moving on to the next task",
                            source.name,
                            describe_task(task),
                        )
                    continue
                else:
                    failures_in_a_row = 0
                    maintenance_in_a_row = 0
                    if task_torrents:
                        task_results.setdefault(plan.label, []).extend(task_torrents)
                    if outcome.hits > seen_before or outcome.stored > stored_before:
                        observed = run_yields.setdefault(plan.origin, _TaskRun(plan.label))
                        observed.hits += outcome.hits - seen_before
                        observed.stored += outcome.stored - stored_before
                    if not finished:
                        log.warning(
                            "{}: {} was cut short — it stays on the list for the next run",
                            source.name,
                            describe_task(task),
                        )
                        continue
                    outcome.task_status[plan.key] = "completed"
                    # The search produced a page, so it counts towards the task's yield —
                    # a search that failed above does not, and must not look like "found
                    # nothing".
                    counted = run_yields.setdefault(plan.origin, _TaskRun(plan.label))
                    counted.searches += 1
                    outcome.done += 1
                    outcome.completed_tasks.append(progress_label)
                    report_activity("Search completed", task=progress_label)
                    self.state.mark_completed(source.name, task)
                    progress.advance(tasks_bar)
                    task_results.setdefault(plan.label, [])
        finally:
            origins = {plan.origin for plan in plans}
            unfinished = {
                plan.origin for plan in plans if outcome.task_status.get(plan.key) != "completed"
            }
            self._record_yields(source, run_yields, origins - unfinished)
            progress.remove_task(tasks_bar)
            progress.remove_task(torrents_bar)
            await self.recorder.stop()
            await results_page.close()
            await topic_page.close()

        return (
            self._report_stale(
                source,
                self.history.stale(
                    source.name,
                    min_runs=self.cfg.run.stale_task_runs,
                    min_days=self.cfg.run.stale_task_days,
                ),
            ),
            task_results,
        )

    def _record_yields(
        self,
        source: Source,
        run_yields: dict[str, _TaskRun],
        successful_origins: set[str],
    ) -> None:
        """Add this run's numbers to the history of each configured task."""
        for origin, counted in run_yields.items():
            self.history.record(
                source.name,
                origin,
                counted.label,
                searches=counted.searches,
                hits=counted.hits,
                stored=counted.stored,
                successful=origin in successful_origins,
            )

    def _report_stale(self, source: Source, stale: list[TaskYield]) -> list[TaskYield]:
        """Say which tasks have stopped finding anything, and return them.

        Only tasks the config still lists: warning about one that was already removed
        would be noise, and the report is where leftovers belong.
        """
        configured = configured_task_keys(source.settings)
        stale = [stat for stat in stale if stat.key in configured]
        if not stale:
            return stale

        log = get_logger()
        days = self.cfg.run.stale_task_days
        shown = stale[:LISTED_STALE]
        more = len(stale) - len(shown)
        log.warning(
            "{}: {} task(s) have found nothing in the last {} day(s) — consider removing "
            "them (`ricercar tasks`, or `ricercar tasks --stale` for the whole list): {}",
            source.name,
            len(stale),
            days,
            "; ".join(stat.description or stat.key for stat in shown)
            + (f"; … and {more} more" if more else ""),
        )
        return stale

    # ── One task ────────────────────────────────────────────────────────

    async def _run_task(
        self,
        source: Source,
        plan: PlannedSearch,
        results_page: Page,
        topic_page: Page,
        budget: int,
        outcome: SourceOutcome,
        progress: Progress,
        torrents_bar: TaskID,
    ) -> tuple[bool, list[str]]:
        """Search one task and store whatever is new.

        The work is split into two phases:
        1. **Browse** — paginate through every results page and collect all new hits.
        2. **Download** — download the collected hits in one pass, with a dedicated
           progress bar showing ``downloaded / total new``.

        Returns ``(finished, torrent_names)`` where *finished* is whether the task ran
        to the end (as opposed to being cut short by a signal or the quota), and
        *torrent_names* are the ``info.name`` values of the torrents actually stored
        this run.

        A task cut short by an interrupt or by the quota is *not* finished, so it is not
        recorded in the state and the next run repeats it — cheaply, because what was
        already stored is skipped by URL.

        A torrent that cannot be fetched or parsed is recorded as *not stored* and does
        not fail the task: the search itself succeeded, and one unusable topic is not a
        reason to keep the whole search pending for the next run.

        Raises:
            SelectorsBrokenError: the results page is not what the source expects.
            PlaywrightTimeout: the search never produced a usable page.
            SessionExpiredError: no session could be established even after logging
                in again.
        """
        log = get_logger()
        task = plan.task
        logged_in_again = False
        pages_bar_label = f"  browsing: {describe_task(task)}"
        # No total yet: how many pages this search has is the pager's to say, and it
        # says it on the first page that arrives. `max_pages` is only the ceiling.
        pages_bar = progress.add_task(pages_bar_label, total=None)
        downloads_bar: TaskID | None = None

        async def browse() -> tuple[bool, list[SearchHit]]:
            """Paginate through all results, return new (not yet stored) hits."""
            nonlocal downloads_bar
            progress.update(pages_bar, completed=0)
            pages = source.search(results_page, task, max_pages=source.settings.max_pages)
            page_index = 0
            new_hits: list[SearchHit] = []
            # Cover a stuck CDP call even when Playwright's own timeout never fires.
            page_timeout = max(
                MIN_SEARCH_PAGE_TIMEOUT,
                (
                    4 * self.cfg.browser.navigation_timeout
                    + 2 * self.cfg.browser.action_timeout
                    + CF_WAIT_TIMEOUT
                )
                / 1000,
            )

            while True:
                page_index += 1
                async with self.recorder.chunk(f"{describe_task(task)} — page {page_index}"):
                    try:
                        report_activity(f"Reading search page {page_index}")
                        try:
                            try:
                                async with asyncio.timeout(page_timeout):
                                    results = await pages.__anext__()
                            except TimeoutError as exc:
                                raise PlaywrightTimeout(
                                    f"Search page {page_index} exceeded {page_timeout:.0f}s"
                                ) from exc
                        except PlaywrightTimeout:
                            activity = current_activity()
                            phase, elapsed = (
                                activity if activity is not None else ("unavailable", 0.0)
                            )
                            log.warning(
                                "{}: search page {} for {} timed out; "
                                "last operation: {} for {:.0f}s (page deadline {:.0f}s)",
                                source.name,
                                page_index,
                                describe_task(task),
                                phase,
                                elapsed,
                                page_timeout,
                            )
                            raise
                    except StopAsyncIteration:
                        return True, new_hits

                    hits = results.hits
                    if results.total is not None:
                        progress.update(
                            pages_bar, total=min(results.total, source.settings.max_pages)
                        )
                    progress.advance(pages_bar)
                    new_authors = self.state.remember_authors(
                        source.name, [hit.author for hit in hits]
                    )
                    outcome.new_authors.extend(new_authors)
                    for hit in hits:
                        if hit.author:
                            cat = task.category
                            self.discovered.record(
                                source.name,
                                hit.author,
                                section=cat if isinstance(cat, int) else None,
                                topic=hit.url,
                                title=hit.title,
                            )
                        outcome.hits += 1
                        if self.shutdown.requested:
                            return False, new_hits
                        # Check whether the database already has this URL.
                        if (known := self.repo.stored(hit.url)) is not None:
                            outcome.known += 1
                            log.debug("Already stored: {} — added {}", hit.url, known.add_date)
                            continue
                        new_hits.append(hit)

                # Pause before paginating to the next results page.
                await self._pace(source, progress, torrents_bar)

            return True, new_hits  # pragma: no cover — loop above returns

        async def download_all(new_hits: list[SearchHit]) -> tuple[bool, list[str]]:
            """Download every hit in *new_hits*, respecting budget and shutdown."""
            nonlocal downloads_bar
            desc = f"    downloading: 0/{len(new_hits)}"
            downloads_bar = progress.add_task(desc, total=len(new_hits))
            stored: list[str] = []
            processed = 0
            try:
                for idx, hit in enumerate(new_hits):
                    if self.shutdown.requested:
                        break
                    if len(stored) >= budget:
                        break
                    progress.update(
                        downloads_bar,
                        description=f"    downloading: {idx}/{len(new_hits)} | {hit.title[:40]}",
                    )
                    await self._pace(source, progress, torrents_bar)
                    cat = task.category
                    name = await self._download_hit(
                        source,
                        topic_page,
                        hit,
                        outcome,
                        section=cat if isinstance(cat, int) else None,
                    )
                    processed += 1
                    if name is not None:
                        stored.append(name)
                        progress.advance(torrents_bar)
                    progress.advance(downloads_bar)
                return processed == len(new_hits) and not self.shutdown.requested, stored
            finally:
                progress.remove_task(downloads_bar)
                downloads_bar = None

        try:
            while True:
                active_page = results_page
                try:
                    finished, new_hits = await call(
                        f"browse: {describe_task(task)}", browse, policies=self.policies
                    )
                    if not finished:
                        return False, []
                    if not new_hits:
                        return True, []
                    active_page = topic_page
                    return await download_all(new_hits)
                except SessionExpiredError as exc:
                    if logged_in_again:
                        raise
                    logged_in_again = True
                    log.warning("{}: {} — logging in again", source.name, exc)
                    await self.recorder.capture(active_page, "session-expired", note=str(exc))
                    await call(
                        f"{source.name} login",
                        lambda: source.ensure_logged_in(results_page),
                        policies=self.policies,
                    )
        finally:
            progress.remove_task(pages_bar)
            if downloads_bar is not None:
                progress.remove_task(downloads_bar)

    async def _pace(
        self,
        source: Source,
        progress: Progress,
        bar: TaskID,
    ) -> None:
        """Wait ``delay_between_actions`` seconds before the next tracker action.

        Called **before** every action that will reach the tracker — a new results page, a
        download, a pagination click.  The delay is shown as a brief countdown on the given
        progress bar.  Ctrl-C ends the wait immediately.
        """
        delay = source.settings.quota.delay_between_actions
        if delay <= 0:
            return
        report_activity("Waiting between tracker actions", wait_seconds=delay)

        def countdown(left: float) -> None:
            progress.update(bar, description=f"  waiting {math.ceil(left)}s")

        try:
            await wait_between_pages(
                delay,
                stop=lambda: self.shutdown.requested,
                on_tick=countdown,
            )
        finally:
            progress.update(bar, description="  waiting…")
            report_activity("Tracker action delay complete")

    async def _download_hit(
        self,
        source: Source,
        topic_page: Page,
        hit: SearchHit,
        outcome: SourceOutcome,
        *,
        section: int | None = None,
    ) -> str | None:
        """Fetch, parse and store one torrent. Returns the torrent name when stored.

        A problem with this one torrent — unavailable, an unrecognised topic page, a
        download timeout, an unparseable file — is recorded in ``not_stored_details``
        and does not count as a run failure. It says nothing about the search that
        found the topic, so the task is allowed to complete.

        Raises:
            SessionExpiredError: the topic page shows a login form or a challenge, so
                the search must sign in again before trying again.
            PlaywrightError: a browser/network fault worth retrying at task level.
        """
        log = get_logger()
        outcome.downloaded += 1
        report_activity("Downloading torrent")

        def not_stored(reason: str) -> None:
            detail = f"{hit.title} ({hit.url}): {reason}"
            outcome.not_stored_details.append(detail)
            log.warning("Not stored: {}", detail)
            report_activity("Download attempt finished without storage")

        download_timeout = max(
            MIN_DOWNLOAD_TIMEOUT,
            (2 * self.cfg.browser.navigation_timeout + 60_000 + CF_WAIT_TIMEOUT) / 1000,
        )

        async def _fetch_with_deadline() -> tuple[Any, Path]:
            try:
                async with asyncio.timeout(download_timeout):
                    return await source.fetch_torrent(topic_page, hit, self.cfg.download_dir)
            except TimeoutError as exc:
                raise PlaywrightTimeout(
                    f"Torrent fetch for {hit.topic_id} exceeded {download_timeout:.0f}s"
                ) from exc

        try:
            info, path = await call(
                f"torrent {hit.topic_id}",
                _fetch_with_deadline,
                policies=self.policies,
            )
        except TorrentUnavailableError as exc:
            not_stored(f"Torrent unavailable: {exc}")
            return None
        except SelectorsBrokenError as exc:
            not_stored(f"Page structure was not recognized: {'; '.join(exc.issues)}")
            await self.recorder.capture(topic_page, "topic-page", issues=exc.issues, note=hit.url)
            return None
        except SiteUnderMaintenanceError as exc:
            not_stored(f"Tracker error/maintenance on download after retries: {exc}")
            await self.recorder.capture(topic_page, "maintenance", note=f"{hit.url}: {exc}")
            return None
        except PlaywrightTimeout as exc:
            not_stored(f"Download timed out after retries: {exc}")
            await self.recorder.capture(topic_page, "download-timeout", note=f"{hit.url}: {exc}")
            return None
        except (SessionExpiredError, PlaywrightError) as exc:
            not_stored(f"Download did not complete ({type(exc).__name__}): {exc}")
            raise

        try:
            meta = parse_file(path)
        except TorrentError as exc:
            not_stored(f"Downloaded torrent could not be parsed: {exc}")
            return None

        log.debug("  topic: {} (downloadable={})", info.title[:70], info.downloadable)
        for issue in meta.issues:
            log.warning("  torrent issue: {}", issue)
        if not meta.url:
            # Not every torrent carries a `comment`; fall back to where we got it.
            meta = replace(meta, url=hit.url)

        if not self.repo.add(meta, path.read_bytes()):
            outcome.known += 1
            # The same content under a different topic is the case worth naming: the row
            # that won is not the one this download came from, and when it was added is
            # the answer to "why was this not stored?".
            same = self.repo.stored_content(meta.md5)
            if same is None:  # pragma: no cover - only when another writer won the race
                not_stored(f"Already stored (duplicate content): {meta.name!r}")
            else:
                not_stored(
                    f"Already stored as {same.name!r}; added {same.add_date}: "
                    f"{same.url} (duplicate content)"
                )
            return None

        outcome.stored += 1
        outcome.stored_torrents.append(meta.name)
        if hit.author:
            outcome.stored_by_author.setdefault(hit.author, []).append(meta.name)
            self.discovered.record_stored(
                source.name,
                hit.author,
                section=section,
                topic=hit.url,
                title=meta.name or hit.title,
            )
        report_activity("Torrent stored")
        log.info(
            "Stored {!r} — {} bytes, {} file(s), md5 {}",
            meta.name,
            meta.size,
            meta.file_count,
            meta.md5,
        )
        return meta.name

    # ── Preparation ─────────────────────────────────────────────────────

    async def _prepare(
        self,
        source: Source,
        session: BrowserSession,
        results_page: Page,
        topic_page: Page,
    ) -> None:
        """Start tracing, install the offline routes, and make sure we are logged in."""
        await self.recorder.start(session.context)

        if self.offline is not None:
            await self._go_offline(source, results_page, topic_page, offline=self.offline)
            return

        await call(
            f"{source.name} login",
            lambda: source.ensure_logged_in(results_page),
            policies=self.policies,
        )

    async def _go_offline(
        self,
        source: Source,
        results_page: Page,
        topic_page: Page,
        *,
        offline: Path,
    ) -> None:
        """Serve the source's pages from fixtures and refuse everything else.

        The catch-all is registered *before* the fixture routes (Playwright matches
        the most recently added route first), so anything the fixtures do not cover —
        an image, an advert, a redirect to the tracker itself — is aborted instead of
        quietly going online. That is what makes "offline" a fact rather than a hope.
        """
        log = get_logger()
        router = FixtureRouter(offline)
        for pattern, fixture in source.fixture_routes().items():
            router.register(pattern, fixture)

        async def refuse(route: Any) -> None:
            log.debug("Offline: refusing {}", route.request.url[:100])
            await route.abort("blockedbyclient")

        for page in (results_page, topic_page):
            await page.route("**/*", refuse)
            await router.apply(page)

        log.warning(
            "Offline mode: {} route(s) from {} — everything else is refused, and no "
            "login is attempted",
            len(router.patterns()),
            offline,
        )

    # ── Planning helpers ────────────────────────────────────────────────

    def _budget(self, source: Source, *, stored: int = 0) -> int:
        """Current rolling allowance, capped by what is left of this source's run limit."""
        room = max(
            source.settings.quota.limit_torrents_one_day - self.repo.count_today_from(source.host),
            0,
        )
        return room if self.limit is None else min(room, max(self.limit - stored, 0))

    def _tasks_for(self, source: Source) -> list[PlannedSearch]:
        """The searches to run for this source, and the task each of them came from.

        A configured task may stand for several searches (see :meth:`Source.expand`), so
        what comes back is the concrete ones — what the progress bars, the resume state
        and the quota then count. Tasks finished earlier today are dropped when resuming,
        which is what makes an interrupted run pick up where it stopped.

        When resuming, **only** the tasks that were allocated earlier but not yet
        completed are run — no new tasks (not even ``must_complete``) are added, so the
        set of pending work shrinks monotonically instead of accumulating across runs.
        Only when there is *nothing* unfinished does normal sampling kick in.
        """
        log = get_logger()
        chosen: list[SearchTask] = []
        pool: list[SearchTask] = []

        if self.resume:
            done = self.state.completed_today(source.name)
            allocated = self.state.source(source.name).allocated
            unfinished = allocated - done

            if unfinished:
                log.info(
                    "{}: resuming — {} task(s) were allocated but not finished yet",
                    source.name,
                    len(unfinished),
                )
                # Rebuild PlannedSearches directly from the stored keys rather than
                # matching against config tasks: the stored keys are the *expanded*
                # concrete searches (e.g. "text=|author=xxx|category=794"), while
                # the config only has the unexpanded original
                # ("text=|author=xxx|category=").  Matching against the config would
                # find nothing and produce an empty task list — the bug this fixes.
                configured_origins: dict[str, tuple[str, str]] = {}
                for task in (*source.settings.must_complete_tasks, *source.settings.tasks):
                    for concrete in source.expand(task):
                        configured_origins.setdefault(
                            task_key(concrete),
                            (task_key(task), describe_task(task)),
                        )
                resume_plans = {
                    key: PlannedSearch(
                        _task_from_key(key),
                        configured_origins.get(key, (_origin_from_key(key), ""))[0],
                        configured_origins.get(key, ("", _describe_from_key(key)))[1],
                    )
                    for key in sorted(unfinished)
                }
                tasks = list(resume_plans.values())
                _remaining = [plan for plan in tasks if plan.key not in done]
                if len(_remaining) != len(tasks):
                    log.info(
                        "{}: resuming — {} of {} pending task(s) were just finished",
                        source.name,
                        len(tasks) - len(_remaining),
                        len(tasks),
                    )
                tasks = _remaining
                self.state.mark_allocated(source.name, {plan.key for plan in tasks})
                return tasks
            else:
                # Nothing unfinished — proceed as normal for the rest of the day.
                chosen = list(source.settings.must_complete_tasks)
                pool = list(source.settings.tasks)
        else:
            chosen = list(source.settings.must_complete_tasks)
            pool = list(source.settings.tasks)

        if pool:
            chosen.extend(random.sample(pool, min(source.settings.random_choice, len(pool))))

        # A configured task can stand for several searches (see Source.expand), so the
        # bookkeeping downstream — progress, resume state, quota, history — deals in the
        # concrete ones. Expanding before deduplicating also collapses the overlap between
        # a task for "every section" and one that names a section inside it; when two
        # tasks share a search, it counts towards the one that asked for it first.
        plans: dict[str, PlannedSearch] = {}
        for task in chosen:
            origin, label = task_key(task), describe_task(task)
            for concrete in source.expand(task):
                plans.setdefault(task_key(concrete), PlannedSearch(concrete, origin, label))
        tasks = list(plans.values())
        if len(tasks) != len(chosen):
            log.info(
                "{}: {} configured task(s) are {} search(es) to run",
                source.name,
                len(chosen),
                len(tasks),
            )

        if self.resume:
            done = self.state.completed_today(source.name)
            remaining = [plan for plan in tasks if plan.key not in done]
            if len(remaining) != len(tasks):
                log.info(
                    "{}: resuming — {} of {} task(s) were already done today",
                    source.name,
                    len(tasks) - len(remaining),
                    len(tasks),
                )
            tasks = remaining

        # Remember which tasks were allocated today, so the next run's resume
        # knows what was left unfinished.
        self.state.mark_allocated(source.name, {plan.key for plan in tasks})
        return tasks

    async def _diagnose(self, source: Source, page: Page) -> tuple[str, ...]:
        """Ask the source what is wrong with *page* (empty when nothing is)."""
        try:
            async with asyncio.timeout(30):
                html = await page.content()
        except (PlaywrightError, TimeoutError) as exc:  # pragma: no cover - page is gone
            get_logger().debug("Could not read the page for a diagnosis: {}", exc)
            return ()
        return source.diagnose(html)

    async def _record_structure_change(
        self,
        source: Source,
        page: Page,
        outcome: SourceOutcome,
        issues: Sequence[str],
        captured: Any,
    ) -> None:
        """Mark *outcome* as structure-changed and probe for candidate selector fixes."""
        import yaml  # noqa: PLC0415

        outcome.structure_changed = True
        for issue in issues:
            if issue not in outcome.selector_issues:
                outcome.selector_issues.append(issue)
        directory = getattr(captured, "directory", None)
        if directory is not None:
            outcome.structure_evidence_dir = str(directory)

        suggester = getattr(source, "suggest_selector_fixes", None)
        if not callable(suggester):
            return
        try:
            async with asyncio.timeout(10):
                html = await page.content()
        except (PlaywrightError, TimeoutError):
            return
        if not isinstance(html, str) or not html:
            return
        suggestions = suggester(html)
        if not isinstance(suggestions, dict) or not suggestions:
            return
        outcome.selector_suggestions.update(suggestions)
        if isinstance(directory, Path) and directory.is_dir():
            from contextlib import suppress  # noqa: PLC0415

            override_map = {key: suggested for key, (_, suggested, _) in suggestions.items()}
            with suppress(OSError):
                (directory / "suggested-selectors.yml").write_text(
                    yaml.safe_dump(override_map, sort_keys=False, allow_unicode=True),
                    encoding="utf-8",
                )


def run_sources(*, cfg: Settings | None = None, **kwargs: Any) -> RunOutcome:
    """Run once from a synchronous context (the CLI and the scheduler both do)."""
    return asyncio.run(Runner(cfg, **kwargs).run())


__all__ = [
    "MAX_TASK_FAILURES",
    "RunOutcome",
    "Runner",
    "Shutdown",
    "SourceOutcome",
    "describe_task",
    "run_sources",
]
