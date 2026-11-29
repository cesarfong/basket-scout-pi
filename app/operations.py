"""Shared job operations for the authenticated REST and browser interfaces."""

from fastapi import HTTPException

from app.jobs import JobBusyError, JobCapacityError, JobManager, JobSourceError
from app.models import AnalyzeGameRequest


def submit_game(manager: JobManager, req: AnalyzeGameRequest) -> dict:
    try:
        state = manager.submit(req)
    except JobCapacityError as exc:
        raise HTTPException(429, str(exc)) from exc
    except JobSourceError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = {"job_id": state.job_id, "stage": state.stage.value}
    if manager.settings.web_base_url:
        result["dashboard_url"] = f"{manager.settings.web_base_url}/games/{state.job_id}"
    return result


def cancel_game(manager: JobManager, job_id: str) -> dict:
    state = manager.cancel(job_id)
    if not state:
        raise HTTPException(404, "Job not found")
    return {"job_id": state.job_id, "stage": state.stage.value}


def delete_game(manager: JobManager, job_id: str) -> dict:
    try:
        deleted = manager.delete(job_id)
    except JobBusyError as exc:
        raise HTTPException(409, "El análisis sigue en curso o deteniéndose. Cancélalo y vuelve a intentar en unos segundos.") from exc
    if not deleted:
        raise HTTPException(404, "Job not found")
    return {"job_id": job_id, "deleted": True}
