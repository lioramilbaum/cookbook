"""Run a single bounded import process while the HTTP server stays responsive."""
from __future__ import annotations

import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from .import_reasons import REASONS

# The job prints lines with these prefixes. Each value is a number or a fixed code from our
# own code, so it is safe to show; other output is not.
REASON_PREFIX = "IMPORT-REASON: "
PROGRESS_PREFIX = "IMPORT-PROGRESS: "
TOTAL_PREFIX = "IMPORT-TOTAL: "
IMPORTED_PREFIX = "IMPORT-IMPORTED: "
WAIT_PREFIX = "IMPORT-WAIT: "
RESULT_PREFIX = "IMPORT-RESULT: "
_RESULT_RE = re.compile(r"IMPORT-RESULT: ([A-Za-z0-9_-]{1,64})\n?\Z")
_NUMBER_LINES = {
    "reviewed_posts": re.compile(r"IMPORT-PROGRESS: ([0-9]{1,10})\n?\Z"),
    "total_posts": re.compile(r"IMPORT-TOTAL: ([0-9]{1,10})\n?\Z"),
    "imported_posts": re.compile(r"IMPORT-IMPORTED: ([0-9]{1,10})\n?\Z"),
    "wait_seconds": re.compile(r"IMPORT-WAIT: ([0-9]{1,10})\n?\Z"),
}
# Rate-limit and usage lines from the API client. Only these exact shapes reach the server
# log: fixed words, enum codes, and numbers or a/b/c percentages (``-`` when absent).
_OPERATOR_NUMBER = r"(?:-|[0-9]{1,10})"
_OPERATOR_PERCENT = r"(?:-|[0-9]{1,6})"
_OPERATOR_USAGE = rf"{_OPERATOR_PERCENT}/{_OPERATOR_PERCENT}/{_OPERATOR_PERCENT}"
_OPERATOR_LINE_RE = re.compile(
    rf"Instagram API waiting: http={_OPERATOR_NUMBER} code={_OPERATOR_NUMBER} subcode={_OPERATOR_NUMBER}"
    rf" wait=[0-9]{{1,6}} requests=[0-9]{{1,6}} app_usage={_OPERATOR_USAGE} buc_usage={_OPERATOR_USAGE}"
    rf"|Instagram API usage: requests=[0-9]{{1,6}} app_usage={_OPERATOR_USAGE} buc_usage={_OPERATOR_USAGE}"
    rf"|Instagram API stopped: reason=[a-z_]{{1,40}} http={_OPERATOR_NUMBER}"
    rf" code={_OPERATOR_NUMBER} subcode={_OPERATOR_NUMBER}"
)
_COUNTERS = ("reviewed_posts", "total_posts", "imported_posts", "wait_seconds")
_LOG_TAIL = 4000
_JOB_TIMEOUT = 21600  # 6 hours: about 35 page calls plus pacing, and bounded rate-limit waits.


class JobResult(NamedTuple):
    """Exit code, the retained stderr tail, and the id of the one imported recipe, if any."""

    code: int
    diagnostics: str
    imported_recipe_id: str


def run_import_job(
    root: Path, update: Callable[[str, int], None] | None = None
) -> JobResult:
    """Stream safe numeric counters, retaining a bounded diagnostic tail.

    ``update(field, value)`` is called for each counter line (progress, total, imported, wait).
    """
    with subprocess.Popen(
        [sys.executable, "-m", "cookbook.post_import_job", "--directory", str(root)],
        cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
        start_new_session=True,
    ) as process:
        errors = ""
        reason = ""
        imported_recipe_id = ""

        def drain() -> None:
            nonlocal errors, reason, imported_recipe_id
            assert process.stderr is not None
            # Bound both retained diagnostics and individual reads even for noisy workers.
            continuation = False
            for line in iter(lambda: process.stderr.readline(_LOG_TAIL), ""):
                number = None if continuation else _number_line(line)
                result = None if continuation else _RESULT_RE.fullmatch(line)
                operator = None if continuation else _OPERATOR_LINE_RE.fullmatch(line.rstrip("\n"))
                continuation = not line.endswith("\n") and len(line) == _LOG_TAIL
                if number is not None:
                    if update is not None:
                        update(*number)
                elif result is not None:
                    imported_recipe_id = result[1]
                elif operator is not None:
                    # Logged as it arrives, so it is not repeated in the exit-code log below.
                    print(operator[0], file=sys.stderr, flush=True)
                else:
                    errors = (errors + line)[-_LOG_TAIL:]
                    if line.startswith(REASON_PREFIX) and _reason_code(line):
                        reason = line

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        deadline = time.monotonic() + _JOB_TIMEOUT
        try:
            process.wait(timeout=_JOB_TIMEOUT)
            reader.join(timeout=max(0, deadline - time.monotonic()))
            if reader.is_alive():
                raise subprocess.TimeoutExpired(process.args, _JOB_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            reader.join()
            raise
        diagnostics = errors + reason if reason and reason not in errors else errors
        return JobResult(process.returncode, diagnostics, imported_recipe_id)


def _number_line(line: str) -> tuple[str, int] | None:
    """``(field, value)`` for a counter line, or ``None`` for anything else."""
    for field, pattern in _NUMBER_LINES.items():
        match = pattern.fullmatch(line)
        if match is not None:
            return field, int(match[1])
    return None


def _reason_code(errors: str) -> str:
    """The job's own explanation of an incomplete import, if it gave a known one."""
    for line in reversed(errors.splitlines()):
        if line.startswith(REASON_PREFIX):
            code = line.removeprefix(REASON_PREFIX).strip()
            return code if code in REASONS else ""
    return ""


def _status(status: str, code: str, message: str, reason_code: str = "") -> dict[str, str | int]:
    """A status for the page: ``code`` and ``reason_code`` let it show a translation,
    ``message`` is the English text for other API clients."""
    return {
        "status": status, "code": code, "message": message, "reason_code": reason_code,
        "reviewed_posts": 0, "total_posts": 0, "imported_posts": 0, "wait_seconds": 0,
        "imported_recipe_id": "",
    }


class ImportService:
    """Share import progress across requests and browser tabs."""

    def __init__(
        self, root: Path, refresh: Callable[[], None], *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.root = root
        self.refresh = refresh
        self._clock = clock
        self._lock = threading.Lock()
        self._status = _status("idle", "", "")
        # Monotonic time at which the job's current rate-limit wait ends, or None.
        self._wait_ends: float | None = None

    def status(self) -> dict[str, str | int]:
        """The current status. ``wait_seconds`` is the time left in a wait, computed now."""
        with self._lock:
            status = dict(self._status)
            if self._wait_ends is not None:
                status["wait_seconds"] = max(0, math.ceil(self._wait_ends - self._clock()))
            return status

    def start(self) -> bool:
        with self._lock:
            if self._status["status"] == "running":
                return False
            self._status = _status(
                "running", "running",
                "Checking the configured Instagram profile for new posts. This may take a while.",
            )
            self._wait_ends = None
            threading.Thread(target=self._run, daemon=True).start()
            return True

    def _update(self, field: str, value: int) -> None:
        with self._lock:
            self._status[field] = value
            if field == "wait_seconds":
                self._wait_ends = self._clock() + value if value > 0 else None

    def _run(self) -> None:
        started = time.monotonic()
        recipe_id = ""
        try:
            job = run_import_job(self.root, self._update)
            # The opened-recipe handoff only follows a run that finished successfully.
            recipe_id = job.imported_recipe_id if job.code == 0 else ""
            if job.code not in (0, 3):  # 3 means "nothing new", not a failure
                # Operator log only: the job's output is kept to fixed texts and numbers.
                print(f"Import job exited with code {job.code}:\n{job.diagnostics[-_LOG_TAIL:]}", file=sys.stderr, flush=True)
            if job.code == 0:
                status = _status("succeeded", "succeeded", "Posts imported. Refreshing the cookbook…")
            elif job.code == 4:
                reason_code = _reason_code(job.diagnostics)
                status = _status(
                    "failed", "incomplete",
                    "The import stopped before it finished. Posts already imported are kept. Please try again later.",
                    reason_code,
                )
            elif job.code == 3:
                status = _status("empty", "empty", "No new posts to import.")
            else:
                status = _status(
                    "failed", "failed",
                    "Import failed. Check the Instagram access token, then try again.",
                )
        except subprocess.TimeoutExpired:
            status = _status("failed", "timeout", "Import timed out. Please try again later.")
        except Exception:  # noqa: BLE001 - the worker thread must always record a final status.
            status = _status(
                "failed", "error", "Unable to finish the import. Refresh the cookbook before retrying."
            )

        with self._lock:
            # The job has ended, so no rate-limit wait is still running (even one cut short by timeout).
            self._wait_ends = None
            self._status["wait_seconds"] = 0
            counters = {name: self._status[name] for name in _COUNTERS}
        imported = int(counters["imported_posts"])
        status.update(counters)
        # The opened-recipe handoff only makes sense for exactly one imported post.
        status["imported_recipe_id"] = recipe_id if imported == 1 else ""
        if imported:
            try:
                self.refresh()
            except Exception:  # noqa: BLE001 - the page must still receive its final status.
                print("Cookbook refresh after import failed", file=sys.stderr, flush=True)
        print(
            f"Import job finished: code={status['code']} seconds={time.monotonic() - started:.1f} "
            f"reviewed={counters['reviewed_posts']} total={counters['total_posts']} imported={imported}",
            file=sys.stderr, flush=True,
        )
        with self._lock:
            self._status = status
