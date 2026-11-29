"""Thread-safe persistent job queue and status manager."""

from __future__ import annotations

import re
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.models import AnalyzeGameRequest, GameSummary, JobStage, JobState
from app.pipeline import run_full_pipeline

ACTIVE_STAGES = {
    JobStage.QUEUED,
    JobStage.DOWNLOADING,
    JobStage.STORYBOARDS,
    JobStage.AUDITING,
    JobStage.RENDERING,
}
CANCEL_MESSAGE = "Análisis cancelado por el usuario."
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


class JobCancelled(Exception):
    """Raised inside the worker thread to stop a job the user cancelled."""


class JobBusyError(Exception):
    """The job's worker thread is still running, so its files cannot be removed yet."""


class JobManager:
    """Manages queued, running, and completed basketball analysis jobs on disk."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jobs_root: Path = settings.data_dir / "jobs"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scout")
        self._cancelled: set[str] = set()
        self._working: set[str] = set()

    def _status_path(self, job_id: str) -> Path:
        return self.jobs_root / job_id / "status.json"

    def save_job(self, state: JobState) -> None:
        """Persist job state atomically to JSON."""
        state.updated_at = datetime.now(timezone.utc).isoformat()
        path = self._status_path(state.job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with self._lock:
            tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(path)

    def get_job(self, job_id: str) -> JobState | None:
        """Load a single job state by ID."""
        path = self._status_path(job_id)
        if not path.is_file():
            return None
        return JobState.model_validate_json(path.read_text(encoding="utf-8"))

    def list_jobs(self) -> list[JobState]:
        """Return all jobs sorted newest-first."""
        jobs: list[JobState] = []
        for path in self.jobs_root.glob("*/status.json"):
            try:
                jobs.append(JobState.model_validate_json(path.read_text(encoding="utf-8")))
            except Exception:
                continue
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs

    def submit(self, request: AnalyzeGameRequest) -> JobState:
        """Queue a new analysis job and start processing in the background."""
        job_id = uuid.uuid4().hex[:10]
        state = JobState(
            job_id=job_id,
            title=request.title,
            source=request.source,
            request=request,
        )
        self.save_job(state)
        self._executor.submit(self._run_job, job_id, request)
        return state

    def _mark_cancelled(self, job_id: str) -> JobState | None:
        state = self.get_job(job_id)
        if state:
            state.stage = JobStage.CANCELLED
            state.error = CANCEL_MESSAGE
            state.message = CANCEL_MESSAGE
            self.save_job(state)
        return state

    def cancel(self, job_id: str) -> JobState | None:
        """Cancel a queued or running job. The worker stops at its next progress update."""
        state = self.get_job(job_id)
        if not state or state.stage not in ACTIVE_STAGES:
            return state
        self._cancelled.add(job_id)
        return self._mark_cancelled(job_id)

    def delete(self, job_id: str) -> bool:
        """Remove a finished, failed, or cancelled job and all of its files."""
        if not _JOB_ID_RE.fullmatch(job_id) or not self._status_path(job_id).is_file():
            return False
        state = self.get_job(job_id)
        if job_id in self._working or (state and state.stage in ACTIVE_STAGES):
            raise JobBusyError(job_id)
        shutil.rmtree(self.jobs_root / job_id)
        self._cancelled.discard(job_id)
        return True

    def _run_job(self, job_id: str, request: AnalyzeGameRequest) -> None:
        def on_progress(stage: JobStage, pct: int, message: str) -> None:
            if job_id in self._cancelled:
                raise JobCancelled(job_id)
            current = self.get_job(job_id)
            if not current:
                return
            current.stage = stage
            current.progress_pct = pct
            current.message = message
            self.save_job(current)

        self._working.add(job_id)
        try:
            if job_id in self._cancelled:
                raise JobCancelled(job_id)
            summary: GameSummary = run_full_pipeline(
                job_id, request, self.settings, on_progress
            )
            if job_id in self._cancelled:
                raise JobCancelled(job_id)
            current = self.get_job(job_id)
            if current:
                current.stage = JobStage.COMPLETED
                current.progress_pct = 100
                current.message = "Análisis completado y clips listos."
                current.summary = summary
                self.save_job(current)
        except JobCancelled:
            # Re-assert: a progress update may have raced with the cancel request.
            self._mark_cancelled(job_id)
        except Exception as exc:
            if job_id in self._cancelled:
                self._mark_cancelled(job_id)
                return
            current = self.get_job(job_id)
            if current:
                current.stage = JobStage.FAILED
                current.error = str(exc)
                current.message = f"Error: {exc}"
                self.save_job(current)
        finally:
            self._working.discard(job_id)
