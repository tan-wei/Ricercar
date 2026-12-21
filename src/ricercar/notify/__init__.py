"""Notifications, delivered through apprise (email, Discord, Telegram, Slack, …).

The legacy tool sent two messages per run — one when it started, one when it
finished — and that shape is kept here, with the tracker named in the subject
instead of a hardcoded ``[Rutracker]``. Anything apprise understands
(``mailto://``, ``discord://``, ``telegram://``, ``slack://``, ``json://`` …)
works by putting its URL in ``notify.urls``.

No URL configured means notifications are off, not an error. URLs are secrets —
they carry webhook tokens — so they are never logged: only how many there are, and
the scheme of one apprise rejects.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping, Sequence
from datetime import datetime

import apprise

from ricercar.categories import CategoryDiff
from ricercar.config import NotifyConfig, SearchTask, get_settings
from ricercar.discovery import DiscoveredUploader
from ricercar.history import TaskYield
from ricercar.log import get_logger


def _stamp(when: datetime | None) -> str:
    """Human-readable moment for a message subject."""
    return (when or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


LISTED_TASKS = 9999
"""How many tasks a start notification lists before it stops counting them out.

One configured task can stand for dozens of searches — one per configured section — and
a run can be thousands of them: an email that enumerates them all is a wall of text
nobody reads.
"""

LISTED_DEAD = 9999
"""How many dead-looking tasks a finish notification names.

The interesting ones are few and the list can be hundreds long (the real configuration
has thousands of tasks, many of which have not found anything in years).
"""

LISTED_TORRENTS = 9999
"""How many torrent names a per-task listing shows before truncating.

A task can yield dozens of new torrents in one run — enough names to be informative,
but stopping well short of a wall of text.
"""

INSUFFICIENT_TABLE_LIMIT = 20
"""Maximum rows rendered in the ``Insufficient Observation`` table before summarizing.

Configs with thousands of randomly sampled tasks otherwise drown the finish email in
thousands of ``not run`` rows.
"""

QUIET_TABLE_LIMIT = 30
"""Maximum rows in the standalone zero-download table when task reviews are absent."""

RECOMMENDED_YAML_LIMIT = 5
"""How many top candidate uploaders to include in the copy-paste YAML snippet."""


def _category_name(task: SearchTask, source: str) -> str:
    """The human-readable section name for a task's category, or the id as a fallback."""
    if task.category is None or not source:
        return str(task.category) if task.category is not None else ""
    cfg = get_settings().sources.get(source)
    if cfg is None:
        return str(task.category)
    # categories is dict[str, int]; reverse lookup.
    for name, cat_id in cfg.categories.items():
        if cat_id == task.category:
            return name
    return str(task.category)


def _describe(task: SearchTask, source: str = "") -> str:
    """One line per search task, the way the legacy notification listed them."""
    filters = []
    if task.author:
        filters.append(f"author={task.author}")
    if task.category is not None:
        cat = _category_name(task, source)
        filters.append(f"category={cat}")
    text = task.text or "(no text)"
    return f"{text} [{', '.join(filters)}]" if filters else text


def _listing(tasks: Sequence[SearchTask], source: str = "") -> str:
    """The searches a run will do, trimmed to something worth reading."""
    lines = [f"- {_describe(task, source)}" for task in tasks[:LISTED_TASKS]]
    if len(tasks) > LISTED_TASKS:
        lines.append(f"- … and {len(tasks) - LISTED_TASKS} more")
    return "\n".join(lines) or "- (no tasks configured)"


def _quota_summary(budget: int | None, stored: int, run_limit: int | None) -> list[str]:
    if budget is None:
        budget = run_limit
    elif run_limit is not None:
        budget = min(budget, run_limit)
    if budget is None:
        return []
    return [
        f"Download allowance: up to {budget} new torrent(s); "
        f"room for {max(budget - stored, 0)} more."
    ]


def _display_label(label: str, source: str) -> str:
    return re.sub(
        r"\bin category (\d+)\b",
        lambda match: (
            "in category " + _category_name(SearchTask(category=int(match.group(1))), source)
        ),
        label,
    )


def _yaml_quote(value: str) -> str:
    """Quote a YAML scalar safely for copy-paste config snippets."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _suggested_yaml_entries(uploader: DiscoveredUploader) -> list[str]:
    """Suggest section-scoped entries for 1–2 sections, or global author for 3+."""
    author = _yaml_quote(uploader.author)
    if 1 <= len(uploader.sections_seen) <= 2:
        entries: list[str] = []
        for section in sorted(uploader.sections_seen):
            entries.append(f"  - author: {author}\n    category: {section}")
        return entries
    return [f"  - author: {author}"]


def _is_zero_result_author(task: SearchTask, stat: TaskYield, status: str) -> bool:
    """An author-only task that completed cleanly yet has never matched any result."""
    return (
        status == "completed"
        and bool(task.author)
        and not task.text
        and stat.runs >= 1
        and stat.hits == 0
        and stat.last_hit is None
    )


def _task_review(
    source: str,
    reviews: Sequence[tuple[SearchTask, TaskYield, str]],
    candidates: Sequence[DiscoveredUploader],
    days: int,
    runs: int,
    uncovered_stored_authors: dict[str, list[str]] | None = None,
) -> list[str]:
    groups: dict[str, list[str]] = {}
    zero_result_authors: list[str] = []
    not_run_count = 0
    for task, stat, status in reviews:
        if status in ("failed", "incomplete", "blocked"):
            group = "Needs Attention"
            reason = "Failed, blocked or incomplete; do not use this run as evidence for removal"
        elif status == "not run":
            group = "Insufficient Observation"
            not_run_count += 1
            reason = "Not run this cycle; sample successfully before judging"
        elif _is_zero_result_author(task, stat, status):
            group = "Consider Removing"
            reason = (
                f"0 search results across all configured sections (never matched in "
                f"{stat.runs} completed run(s)) — author may be misspelled, renamed, "
                "or have no releases here"
            )
        elif stat.stale(min_runs=runs, min_days=days):
            group = "Consider Removing"
            reason = f"No search results for at least {days} days; verify filters before removing"
        elif stat.unrewarding(min_runs=runs, min_days=days):
            group = "Consider Lower Frequency"
            reason = f"Has search results but no new stored torrents for at least {days} days"
        elif stat.last_stored and (stat.days_without_new() or 0) < days:
            group = "Worth Keeping"
            reason = "Recently stored new torrents"
        else:
            group = "Insufficient Observation"
            reason = f"Needs at least {days} days of observation and {runs} successful runs"
        hit = f"{stat.days_without_hit()}d ago" if stat.last_hit else "never"
        stored = f"{stat.days_without_new()}d ago" if stat.last_stored else "never"
        last_run = stat.last_run or "never"
        label = _describe(task, source).replace("|", "\\|").replace("\n", " ")
        row = (
            f"| {label} | {status} | {stat.age()} | {stat.runs} | {last_run} | {hit} | {stored} | "
            f"{stat.stored} | {reason} |"
        )
        if _is_zero_result_author(task, stat, status):
            zero_result_authors.append(row)
        else:
            groups.setdefault(group, []).append(row)
    if zero_result_authors:
        groups["Consider Removing"] = zero_result_authors + groups.get("Consider Removing", [])

    if not groups and not candidates and not uncovered_stored_authors:
        return []
    lines = [
        "## Task Adjustment Suggestions\n",
        (
            f"Observation threshold: {days} days and {runs} successful runs "
            "(author-only tasks that complete with 0 results across all sections are "
            "flagged for removal immediately). "
            "Statistics are lifetime totals per configured task, across its categories. "
            "Suggestions do not change the configuration.\n"
        ),
    ]
    for group in (
        "Needs Attention",
        "Consider Removing",
        "Consider Lower Frequency",
        "Worth Keeping",
        "Insufficient Observation",
    ):
        rows = groups.get(group, [])
        if not rows:
            continue
        if group == "Insufficient Observation" and len(rows) > INSUFFICIENT_TABLE_LIMIT:
            observing_count = len(rows) - not_run_count
            parts: list[str] = []
            if not_run_count:
                parts.append(f"{not_run_count} not run this cycle")
            if observing_count:
                parts.append(
                    f"{observing_count} still within the {days}-day / {runs}-run observation window"
                )
            lines.extend(
                [
                    f"### {group} ({len(rows)})\n",
                    f"{len(rows)} task(s) omitted ({', '.join(parts)}). "
                    "Run ``ricercar tasks`` to inspect the full list.\n",
                ]
            )
            continue
        lines.extend(
            [
                f"### {group} ({len(rows)})\n",
                "| Task | This Run | Observed Days | Successful Runs | Last Run | "
                "Last Hit | Last Stored | Total Stored | Reason |",
                "|------|----------|---------------|-----------------|----------|----------|-------------|--------------|--------|",
                *rows,
                "",
            ]
        )

    if uncovered_stored_authors:
        lines.append(
            f"### 🌟 Unmonitored Uploaders Who Contributed New Torrents This Run "
            f"({len(uncovered_stored_authors)})\n"
        )
        lines.append(
            "These uploaders released new torrents stored in this run and are not yet "
            "covered by an uploader-only task:\n"
        )
        for author, names in sorted(
            uncovered_stored_authors.items(), key=lambda kv: (-len(kv[1]), kv[0].casefold())
        ):
            preview = "; ".join(names[:2])
            extra = f" (+{len(names) - 2} more)" if len(names) > 2 else ""
            lines.append(f"- ``{author}`` ({len(names)} stored): {preview}{extra}")
        lines.append("")

    if candidates:
        lines.append(f"### Consider Adding ({len(candidates)})\n")
        lines.append(
            "Observed uploaders not already covered by uploader-only tasks, ranked by "
            "stored torrents and unique topics. Dismiss unwanted ones with "
            '``ricercar tasks --ignore-uploader "<author>"``.\n'
        )
        for uploader in candidates[:20]:
            sections = (
                ", ".join(
                    _category_name(SearchTask(category=section), source)
                    for section in uploader.sections_seen
                )
                or "unknown"
            )
            metrics: list[str] = []
            if uploader.stored:
                metrics.append(f"stored={uploader.stored}")
            if uploader.unique_topics:
                metrics.append(f"unique topics={uploader.unique_topics}")
            else:
                metrics.append(f"observed result rows={uploader.hits} (not unique torrents)")
            scope = (
                f"suggested: category-scoped ({len(uploader.sections_seen)} section(s))"
                if 1 <= len(uploader.sections_seen) <= 2
                else "suggested: all sections"
            )
            sample = ""
            if uploader.sample_titles:
                titles = "; ".join(t[:60] for t in uploader.sample_titles[:2])
                sample = f"; e.g. {titles}"
            lines.append(
                f"- {uploader.author}: {', '.join(metrics)}; sections={sections}; "
                f"first seen={uploader.first_seen[:10]}; last seen={uploader.last_seen[:10]}; "
                f"{scope}{sample}"
            )
        if len(candidates) > 20:
            lines.append(f"- ... and {len(candidates) - 20} more candidate(s) omitted")
        top_for_yaml = [
            u
            for u in candidates[:RECOMMENDED_YAML_LIMIT]
            if u.stored > 0 or u.unique_topics >= 3 or u.hits >= 3
        ]
        if top_for_yaml:
            yaml_lines: list[str] = []
            for uploader in top_for_yaml:
                yaml_lines.extend(_suggested_yaml_entries(uploader))
            lines.extend(
                [
                    "",
                    "Suggested YAML snippet for ``config/config.local.yml``:",
                    "",
                    "```yaml",
                    *yaml_lines,
                    "```",
                ]
            )
        lines.append("")
    return lines


class Notifier:
    """Sends run notifications to the configured apprise URLs."""

    def __init__(self, urls: Sequence[str] = ()) -> None:
        self._urls = tuple(url for url in urls if url)
        self._client = apprise.Apprise()
        for url in self._urls:
            if not self._accepts(url):
                get_logger().warning(
                    "Ignoring a notification URL apprise does not accept: {}://… "
                    "(see the apprise README for the URL formats)",
                    url.split("://", 1)[0],
                )

    def _accepts(self, url: str) -> bool:
        """Whether apprise can deliver to *url* — malformed URLs raise rather than return."""
        try:
            return bool(self._client.add(url))
        except Exception:
            return False

    @classmethod
    def from_config(cls, cfg: NotifyConfig | None = None) -> Notifier:
        """Build a notifier from ``notify.urls``."""
        cfg = cfg if cfg is not None else get_settings().notify
        return cls(cfg.urls)

    @property
    def enabled(self) -> bool:
        """Whether at least one URL was accepted."""
        return len(self._client) > 0

    @property
    def targets(self) -> int:
        """How many delivery targets apprise registered (the URLs are secrets).

        Counts what apprise will actually notify, so a URL it rejected is not
        counted — and one URL may expand to several targets.
        """
        return len(self._client)

    async def send(
        self,
        title: str,
        body: str,
        *,
        notify_type: apprise.NotifyType = apprise.NotifyType.INFO,
    ) -> bool:
        """Deliver one notification; ``False`` when it is off or failed.

        Messages are formatted as Markdown — apprise converts it to HTML for email
        and renders it natively for Discord, Slack, Telegram, etc.
        """
        log = get_logger()
        if not self.enabled:
            log.debug("Notifications are off — not sending {!r}", title)
            return False

        try:
            delivered = await asyncio.to_thread(
                self._client.notify,
                body,
                title,
                notify_type,
                body_format=apprise.NotifyFormat.MARKDOWN,
            )
        except RuntimeError as exc:
            log.warning("Could not send notification {!r} during shutdown: {}", title, exc)
            return False
        if delivered:
            log.info("Notified {} target(s): {}", self.targets, title)
        else:
            log.warning(
                "Notification failed for at least one of {} target(s): {}",
                self.targets,
                title,
            )
        return bool(delivered)

    async def run_started(
        self,
        source: str,
        tasks: Sequence[SearchTask],
        *,
        budget: int | None = None,
        run_limit: int | None = None,
        when: datetime | None = None,
    ) -> bool:
        """Announce a run and what it is about to search for."""
        capacity = f", up to {budget} torrent(s)" if budget is not None else ""
        quota = _quota_summary(budget, 0, run_limit)
        details = "\n\n" + "\n".join(quota) if quota else ""
        return await self.send(
            f"[{source}] Going to start {len(tasks)} task(s){capacity} at {_stamp(when)}",
            f"## {source}\n\n**{len(tasks)} task(s)**{details}\n\n{_listing(tasks, source)}",
        )

    async def run_progress(
        self,
        source: str,
        *,
        elapsed: float,
        period_elapsed: float,
        completed: Sequence[str],
        tasks_done: int,
        tasks: int,
        attempted: int,
        stored: int,
        stored_total: int,
        budget: int,
        torrents: Sequence[str],
        not_stored: Sequence[str],
        issues: Sequence[str],
        phase: str,
        current_task: str = "",
        idle_seconds: float = 0,
        run_limit: int | None = None,
    ) -> bool:
        """Report only work since the previous successfully delivered interval report."""
        lines = [
            f"## {source}: running for {elapsed / 3600:.1f}h",
            "",
            f"Current phase: {phase}",
            f"Current task: {_display_label(current_task, source) if current_task else '(none)'}",
            f"Last activity: {idle_seconds / 60:.0f} minute(s) ago.",
            "",
            f"**This period ({period_elapsed / 60:.0f} min): {len(completed)} task(s) "
            f"completed; {attempted} download attempt(s); {stored} new torrent(s) stored.**",
            f"Overall: {tasks_done}/{tasks} task(s) completed; "
            f"{stored_total} new torrent(s) stored.",
        ]
        lines.extend(_quota_summary(budget, stored_total, run_limit))
        for heading, entries in (
            ("Tasks Completed This Period", [_display_label(label, source) for label in completed]),
            ("Torrents Stored This Period", torrents),
            ("Download Attempts Not Stored This Period", not_stored),
            ("Issues This Period", issues),
        ):
            lines.extend(["", f"### {heading}", ""])
            lines.extend([f"- {entry}" for entry in entries] or ["- None."])
        return await self.send(
            f"[{source}] Running {elapsed / 3600:.1f}h: "
            f"{tasks_done}/{tasks} tasks, {stored_total} stored",
            "\n".join(lines),
            notify_type=apprise.NotifyType.WARNING if issues else apprise.NotifyType.INFO,
        )

    async def run_alert(
        self,
        source: str,
        *,
        alerts: Sequence[str],
        phase: str,
        current_task: str,
        elapsed: float,
    ) -> bool:
        """Deliver a rate-limited batch of actionable run alerts."""
        task = _display_label(current_task, source) if current_task else "(none)"
        return await self.send(
            f"[{source}] Run status alert after {elapsed / 3600:.1f}h",
            f"## {source}\n\nCurrent phase: {phase}\n\n"
            f"Current task: {task}\n\n" + "\n".join(f"- {alert}" for alert in alerts),
            notify_type=apprise.NotifyType.WARNING,
        )

    async def run_finished(
        self,
        source: str,
        *,
        tasks: int,
        downloaded: int,
        stored: int,
        new_authors: Sequence[str] = (),
        budget: int | None = None,
        run_limit: int | None = None,
        category_diff: CategoryDiff | None = None,
        selector_issues: Sequence[str] = (),
        selector_suggestions: Mapping[str, tuple[str, str, str]] | None = None,
        structure_evidence_dir: str = "",
        elapsed: float = 0.0,
        interrupted: bool = False,
        failures: int = 0,
        failure_details: Sequence[str] = (),
        not_stored_details: Sequence[str] = (),
        stale: Sequence[str] = (),
        stale_days: int = 0,
        task_results: dict[str, list[str]] | None = None,
        task_history: dict[str, TaskYield] | None = None,
        task_reviews: Sequence[tuple[SearchTask, TaskYield, str]] = (),
        candidate_uploaders: Sequence[DiscoveredUploader] = (),
        uncovered_stored_authors: dict[str, list[str]] | None = None,
        stale_runs: int = 5,
        when: datetime | None = None,
    ) -> bool:
        """Report what a run did — including what it did not get to.

        *stale* are tasks that have found nothing for *stale_days* day(s) and are worth
        removing from the config (see :mod:`ricercar.history`); they are named at the end,
        because a task list can go stale for months without anyone noticing.

        *task_results* maps a task label to the names of torrents it downloaded.  The
        names are the ``TorrentMetadata.name`` values — the ``info.name`` from each
        ``.torrent`` file, **not** the topic title.  The first few are listed per task
        and a summary of how many tasks did / did not find anything is shown.

        *task_history* maps a task label to its long-term :class:`TaskYield` stats.
        Only tasks that **did not** download anything this run are shown here, along
        with their time since last hit — so you can spot tasks that have gone quiet.

        *task_reviews* includes every configured task, its lifetime history and this
        cycle's execution status. *candidate_uploaders* excludes uploader-only tasks
        already covering the observed sections. Advice never edits configuration.

        *category_diff* describes how the live site's forum-section list diverges from
        the bundled snapshot.  When present the pipeline skipped the search and reports
        the difference here.  Run ``ricercar categories check`` for a full table, or
        ``ricercar categories refresh`` to update the snapshot after manually adjusting
        the config.
        """
        head = "Interrupted after storing" if interrupted else "Stored"
        lines: list[str] = []

        if failures or failure_details:
            lines.append("## Run Issues\n")
            status = f"{failures} failure(s)." if failures else "A preliminary check failed."
            lines.append(
                f"**{status} Results may be incomplete; "
                "zero downloads does not mean no new torrents were available.**\n"
            )
            lines.extend(f"- {_display_label(detail, source)}" for detail in failure_details)
            lines.append("\n---\n")

        # ── 1. Category changes banner (top of message, highlighted) ────
        if category_diff and category_diff.has_changes:
            lines.append("## ⚠️ Forum Section Structure Changed — Schedule Stopped\n")
            lines.append(
                "The live site's category list differs from the bundled snapshot. "
                "The pipeline skipped the search and **stopped the schedule** so you can "
                "review and apply the update before resuming.\n"
            )
            lines.append("| Change | ID | Name |")
            lines.append("|--------|----|------|")
            for fid, name in sorted(category_diff.added.items()):
                lines.append(f"| Added | {fid} | {name} |")
            for fid, name in sorted(category_diff.removed.items()):
                lines.append(f"| Removed | {fid} | {name} |")
            for fid, (old, new) in sorted(category_diff.changed.items()):
                lines.append(f"| Renamed | {fid} | '{old}' → '{new}' |")
            lines.append("")
            cfg_src = get_settings().sources.get(source)
            if cfg_src and cfg_src.categories:
                affected = [
                    f"`{name}` ({fid})"
                    for name, fid in cfg_src.categories.items()
                    if fid in category_diff.removed or fid in category_diff.changed
                ]
                if affected:
                    lines.append(
                        "**Affected configured categories in your config**: "
                        + ", ".join(affected)
                        + "\n"
                    )
            lines.append(
                "Run ``ricercar categories check`` for details, or "
                "``ricercar categories refresh`` to automatically update the snapshot "
                "after reviewing.\n"
            )
            lines.append("---\n")

        # ── 1b. HTML/Selector structure change banner ───────────────────
        if selector_issues or selector_suggestions:
            lines.append("## 🚨 Site HTML/Selector Structure Changed — Schedule Stopped\n")
            lines.append(
                "Consecutive tasks failed with structural selector mismatches. "
                "Scheduled runs have been **automatically stopped** until selectors are updated.\n"
            )
            if selector_issues:
                lines.append("### Detected Mismatches\n")
                for issue in selector_issues:
                    lines.append(f"- {issue}")
                lines.append("")
            if selector_suggestions:
                lines.append("### Suggested Selector Updates\n")
                lines.append("| Selector Key | Current | Suggested | Reason |")
                lines.append("|--------------|---------|-----------|--------|")
                yaml_lines: list[str] = []
                for key, (current, suggested, reason) in selector_suggestions.items():
                    lines.append(f"| ``{key}`` | ``{current}`` | ``{suggested}`` | {reason} |")
                    yaml_lines.append(f"{key}: {_yaml_quote(suggested)}")
                lines.extend(
                    [
                        "",
                        f"Save as ``config/selectors-{source}.yml`` and point "
                        f"``sources.{source}.selectors_file`` to it (no code change required):",
                        "",
                        "```yaml",
                        *yaml_lines,
                        "```",
                        "",
                    ]
                )
            if structure_evidence_dir:
                lines.append(
                    f"Saved HTML/evidence directory: ``{structure_evidence_dir}`` "
                    "(includes ``suggested-selectors.yml`` when candidates were detected).\n"
                )
            lines.append("---\n")

        # ── 2. New uploaders banner ─────────────────────────────────────
        if new_authors:
            shown = list(new_authors[:20])
            rest = len(new_authors) - 20
            more = f" … and {rest} more" if rest > 0 else ""
            lines.append("## 👤 New Uploaders\n")
            for author in shown:
                lines.append(f"- ``{author}``")
            if rest > 0:
                lines.append(f"- ... and {rest} more uploader(s) omitted")
            lines.append("")
            lines.append(
                "Run ``ricercar tasks --discovered`` to review details, or "
                '``ricercar tasks --ignore-uploader "<author>"`` to dismiss unwanted ones.\n'
            )
            lines.append("---\n")

        # ── 3. Source summary ───────────────────────────────────────────
        lines.append(f"## {source}")
        lines.append("")
        lines.append(
            f"**{head} {stored} new torrent(s) from {downloaded} download attempt(s) "
            f"during {tasks} task(s), in {elapsed:.0f}s.**"
        )
        lines.extend(_quota_summary(budget, stored, run_limit))
        if not_stored_details:
            lines.extend(
                [
                    "",
                    "### Download Attempts Not Stored",
                    "",
                    f"{len(not_stored_details)} attempt(s) did not add a new torrent:",
                    "",
                ]
            )
            lines.extend(f"- {detail}" for detail in not_stored_details)
        lines.extend(
            _task_review(
                source,
                task_reviews,
                candidate_uploaders,
                stale_days or 60,
                stale_runs,
                uncovered_stored_authors=uncovered_stored_authors,
            )
        )

        # ── 4. Per-task download list ───────────────────────────────────
        if task_results:
            _tasks_with = 0
            _tasks_without = 0
            task_sections = []
            for label, names in sorted(task_results.items(), key=lambda kv: -len(kv[1])):
                if not names:
                    _tasks_without += 1
                    continue
                _tasks_with += 1
                shown = names[:LISTED_TORRENTS]
                rest = len(names) - LISTED_TORRENTS
                more = f"\n*… and {rest} more*" if rest > 0 else ""
                task_sections.append(
                    f"\n### {_display_label(label, source)} ({len(names)} torrent(s))\n"
                )
                task_sections.append("\n".join(f"- {n}" for n in shown) + more + "\n")
            summary_parts = []
            if _tasks_with:
                summary_parts.append(f"{_tasks_with} task(s) found new torrents")
            if _tasks_without:
                summary_parts.append(f"{_tasks_without} task(s) yielded nothing")
            if summary_parts:
                lines.append("")
                lines.append("**" + ", ".join(summary_parts) + ".**")
            lines.extend(task_sections)
            lines.append("")

        # ── 5. Tasks with no download this run (only when task_reviews is absent) ──
        if task_history and task_results is not None and not task_reviews:
            quiet: list[tuple[str, TaskYield]] = []
            for label, ys in sorted(task_history.items()):
                if label in task_results and not task_results[label]:
                    quiet.append((label, ys))
            if quiet:
                lines.append("### ⏳ Tasks With No Download This Run\n")
                lines.append("| Task | Last Hit |")
                lines.append("|------|----------|")
                for label, ys in quiet[:QUIET_TABLE_LIMIT]:
                    last = f"{ys.days_without_hit() or 0}d ago" if ys.last_hit else "never"
                    lines.append(f"| {_display_label(label, source)} | {last} |")
                if len(quiet) > QUIET_TABLE_LIMIT:
                    lines.append(
                        f"\n*… and {len(quiet) - QUIET_TABLE_LIMIT} more quiet task(s) omitted*"
                    )
                lines.append("")

        # ── 6. Stale tasks (only when task_reviews is absent to avoid duplication) ──
        if stale and not task_reviews:
            stale_shown = ", ".join(_display_label(label, source) for label in stale[:LISTED_DEAD])
            stale_rest = len(stale) - LISTED_DEAD
            stale_more = f" … and {stale_rest} more" if stale_rest > 0 else ""
            lines.append("")
            lines.append(
                f"{len(stale)} task(s) have found nothing for {stale_days} day(s) and can "
                f"probably be removed: {stale_shown}{stale_more}"
            )

        return await self.send(
            f"[{source}] Finish {stored} torrent(s) at {_stamp(when)}",
            "\n".join(lines),
            notify_type=(
                apprise.NotifyType.WARNING
                if interrupted
                or failures
                or failure_details
                or selector_issues
                or (category_diff and category_diff.has_changes)
                else apprise.NotifyType.SUCCESS
            ),
        )


__all__ = ["Notifier"]
