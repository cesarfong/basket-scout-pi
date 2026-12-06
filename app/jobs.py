"""Thread-safe persistent job queue and status manager."""

from __future__ import annotations

import logging
import re
import shutil
import threading
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.models import AnalyzeGameRequest, GameSummary, JobActivity, JobStage, JobState
from app.pipeline import JobSourceError as JobSourceError
from app.pipeline import VisionRequestError, cancellation_scope, run_full_pipeline, validate_request_source

ACTIVE_STAGES = {
    JobStage.QUEUED,
    JobStage.DOWNLOADING,
    JobStage.STORYBOARDS,
    JobStage.AUDITING,
    JobStage.RENDERING,
}
CANCEL_MESSAGE = "Análisis cancelado por el usuario."
JOB_ACTIVITY_LIMIT = 100
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


class JobCancelled(Exception):
    """Raised inside the worker thread to stop a job the user cancelled."""


class JobBusyError(Exception):
    """The job's worker thread is still running, so its files cannot be removed yet."""


class JobCapacityError(Exception):
    """One analysis is running and both waiting slots are occupied."""


class JobResumeError(Exception):
    """The job is not eligible for checkpoint reuse."""


class JobManager:
    """Manages queued, running, and completed basketball analysis jobs on disk."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jobs_root: Path = settings.data_dir / "jobs"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scout")
        self._pending: deque[tuple[str, AnalyzeGameRequest]] = deque()
        self._scheduled = False
        self._active: str | None = None
        self._stop = threading.Event()

    def _status_path(self, job_id: str) -> Path:
        return self.jobs_root / job_id / "status.json"

    def save_job(self, state: JobState) -> None:
        """Persist job state atomically to JSON."""
        state.updated_at = datetime.now(timezone.utc).isoformat()
        path = self._status_path(state.job_id)
        tmp = path.with_suffix(".tmp")
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(path)

    def get_job(self, job_id: str) -> JobState | None:
        """Load a single job state by ID."""
        if not _JOB_ID_RE.fullmatch(job_id):
            return None
        path = self._status_path(job_id)
        with self._lock:
            if not path.is_file():
                return None
            return JobState.model_validate_json(path.read_text(encoding="utf-8"))

    def _save_activity(self, state: JobState, *, detail: str | None = None) -> None:
        state.activity.append(JobActivity(
            timestamp=datetime.now(timezone.utc), message=state.message if detail is None else detail,
        ))
        state.activity = state.activity[-JOB_ACTIVITY_LIMIT:]
        self.save_job(state)

    def list_jobs(self) -> list[JobState]:
        """Return all jobs sorted newest-first."""
        jobs: list[JobState] = []
        for path in self.jobs_root.glob("*/status.json"):
            try:
                if state := self.get_job(path.parent.name):
                    jobs.append(state)
            except Exception:
                continue
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs

    def queue_positions(self) -> dict[str, int]:
        with self._lock:
            return {job_id: pos for pos, (job_id, _) in enumerate(self._pending, start=1)}

    def submit(self, request: AnalyzeGameRequest) -> JobState:
        """Queue a new analysis job and start processing in the background."""
        job_id = uuid.uuid4().hex[:10]
        state = JobState(
            job_id=job_id,
            title=request.title,
            source=request.source,
            request=request,
            supports_resume=True,
        )
        validate_request_source(request, self.settings)
        with self._lock:
            job_dir = self.jobs_root / job_id
            job_dir.mkdir()
            try:
                self._enqueue(state)
            except Exception:
                shutil.rmtree(job_dir)
                raise
        return state

    def _enqueue(self, state: JobState) -> None:
        # Called under _lock: the drain cannot see the queue until status is persisted.
        if len(self._pending) + int(self._active is not None) >= 3:
            raise JobCapacityError("Ya hay un análisis en curso y dos en espera.")
        if not self._scheduled:
            self._executor.submit(self._drain)
            self._scheduled = True
        self._save_activity(state)
        self._pending.append((state.job_id, state.request.model_copy(deep=True)))

    def resume(self, job_id: str) -> JobState | None:
        with self._lock:
            state = self.get_job(job_id)
            if state is None:
                return None
            if not state.supports_resume:
                raise JobResumeError("Este análisis no tiene puntos de guardado. Inicia uno desde cero.")
            if state.stage not in {JobStage.FAILED, JobStage.CANCELLED} or job_id == self._active:
                raise JobResumeError("Solo puedes reanudar un análisis detenido.")
            state.stage = JobStage.QUEUED
            state.message = "En cola para continuar desde el último punto guardado."
            state.error = None
            self._enqueue(state)
            return state

    def rename(self, job_id: str, title: str) -> JobState | None:
        with self._lock:
            state = self.get_job(job_id)
            if state:
                state.title = state.request.title = title
                if state.summary:
                    state.summary.title = title
                self.save_job(state)
            return state

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._scheduled = False
                    return
                job_id, request = self._pending.popleft()
                self._active = job_id
            try:
                self._run_job(job_id, request)
            except Exception:
                logging.getLogger(__name__).exception("Error persisting analysis %s", job_id)

    def cancel(self, job_id: str) -> JobState | None:
        """Cancel a queued or running job. The worker stops at its next progress update."""
        with self._lock:
            state = self.get_job(job_id)
            if not state or state.stage not in ACTIVE_STAGES:
                return state
            state.stage = JobStage.CANCELLED
            state.error = state.message = CANCEL_MESSAGE
            self._save_activity(state)
            if job_id == self._active:
                self._stop.set()
            else:
                self._pending = deque(pair for pair in self._pending if pair[0] != job_id)
            return state

    def delete(self, job_id: str) -> bool:
        """Remove a finished, failed, or cancelled job and all of its files."""
        with self._lock:
            if not _JOB_ID_RE.fullmatch(job_id) or not self._status_path(job_id).is_file():
                return False
            state = self.get_job(job_id)
            if job_id == self._active or (state and state.stage in ACTIVE_STAGES):
                raise JobBusyError(job_id)
            shutil.rmtree(self.jobs_root / job_id)
            return True

    def _run_job(self, job_id: str, request: AnalyzeGameRequest) -> None:
        def check_cancelled() -> None:
            if self._stop.is_set():
                raise JobCancelled(job_id)

        def on_progress(stage: JobStage, pct: int, message: str) -> None:
            with self._lock:
                check_cancelled()
                current = self.get_job(job_id)
                if current:
                    current.stage = stage
                    current.progress_pct = pct
                    current.message = message
                    self._save_activity(current)

        with self._lock:
            self._active = job_id
        try:
            check_cancelled()
            with cancellation_scope(check_cancelled):
                summary: GameSummary = run_full_pipeline(job_id, request, self.settings, on_progress)
            with self._lock:
                check_cancelled()
                current = self.get_job(job_id)
                if current:
                    current.stage = JobStage.COMPLETED
                    current.progress_pct = 100
                    current.message = "Análisis completado y clips listos."
                    summary.title = current.title
                    current.summary = summary
                    self._save_activity(current)
        except JobCancelled:
            pass  # cancel() already persisted the terminal state.
        except Exception as exc:
            with self._lock:
                current = self.get_job(job_id)
                if current and not self._stop.is_set():
                    current.stage = JobStage.FAILED
                    current.error = str(exc)
                    current.message = f"Error: {exc}"
                    detail = (exc.diagnostic if isinstance(exc, VisionRequestError)
                              else f"El análisis se detuvo ({type(exc).__name__}).")
                    self._save_activity(current, detail=detail)
        finally:
            with self._lock:
                self._active = None
                self._stop.clear()
