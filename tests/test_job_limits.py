from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from app import jobs, pipeline
from app.config import Settings
from app.models import AnalyzeGameRequest, GameSummary, JobStage


URL = "https://www.youtube.com/watch?v=demo1234567"


@pytest.fixture
def cfg(tmp_path):
    return Settings(gemini_api_key="", gemini_scan_model="", gemini_audit_model="",
                    host="localhost", port=8080, public_base_url="http://localhost:8080",
                    data_dir=tmp_path / "data", ffmpeg_bin="ffmpeg")


def test_shared_capacity_cancellation_and_failure(cfg, monkeypatch):
    manager = jobs.JobManager(cfg)
    running, resume = threading.Event(), threading.Event()
    ran = []

    def worker(job_id, req, settings, progress):
        ran.append(job_id)
        if len(ran) == 1:
            running.set()
            assert resume.wait(10)
            progress(JobStage.AUDITING, 50, "must not replace cancelled")
            pytest.fail("cancelled worker continued")
        if len(ran) == 2:
            raise RuntimeError("failed analysis")
        return GameSummary(game_id=job_id, title=req.title, source=req.source)

    monkeypatch.setattr(jobs, "run_full_pipeline", worker)
    req = AnalyzeGameRequest(source=URL)
    try:
        active = manager.submit(req).job_id
        assert running.wait(5)

        def submit(_):
            try:
                return manager.submit(req).job_id
            except jobs.JobCapacityError:
                return None

        with ThreadPoolExecutor(max_workers=8) as clients:
            waiting = [job for job in clients.map(submit, range(16)) if job]
        assert len(waiting) == 2 and len(manager.list_jobs()) == 3
        assert manager.cancel(active).stage == JobStage.CANCELLED
        with pytest.raises(jobs.JobBusyError):
            manager.delete(active)
        with pytest.raises(jobs.JobCapacityError):
            manager.submit(req)
        assert manager.cancel(waiting[0]).stage == JobStage.CANCELLED
        assert manager.delete(waiting[0])
        replacement = manager.submit(req).job_id
        resume.set()
        manager._executor.submit(lambda: None).result(timeout=10)
        assert ran == [active, waiting[1], replacement]
        assert manager.get_job(active).stage == JobStage.CANCELLED
        assert manager.get_job(waiting[1]).stage == JobStage.FAILED
        assert manager.get_job(replacement).stage == JobStage.COMPLETED
        assert manager.delete(active)
        next_job = manager.submit(req).job_id
    finally:
        resume.set()
        manager._executor.shutdown(wait=True)
    assert manager.get_job(next_job).stage == JobStage.COMPLETED


def test_executor_rejection_creates_no_orphan(cfg):
    manager = jobs.JobManager(cfg)
    manager._executor.shutdown()
    with pytest.raises(RuntimeError):
        manager.submit(AnalyzeGameRequest(source=URL))
    assert not list(manager.jobs_root.iterdir())


def test_activity_keeps_recent_progress_and_safe_failure_diagnostic(cfg, monkeypatch):
    manager = jobs.JobManager(cfg)
    monkeypatch.setattr(manager._executor, "submit", lambda *args: None)
    req = AnalyzeGameRequest(source=URL)

    def worker(job_id, req, settings, progress):
        for i in range(105):
            progress(JobStage.AUDITING, 45, f"Actividad {i}")
        raise pipeline.VisionRequestError("Gemini API no respondió a tiempo.", "detalle privado")

    monkeypatch.setattr(jobs, "run_full_pipeline", worker)
    job = manager.submit(req)
    manager._drain()
    failed = manager.get_job(job.job_id)
    assert len(failed.activity) == jobs.JOB_ACTIVITY_LIMIT
    assert failed.activity[0].message == "Actividad 6"
    assert failed.activity[-2].message == "Actividad 104"
    assert failed.activity[-1].message == "Gemini API no respondió a tiempo."
    assert "detalle privado" in failed.error

    resumed = manager.resume(job.job_id)
    assert resumed.activity[:-1] == failed.activity[1:]
    assert resumed.activity[-1].message.startswith("En cola para continuar")


def test_resume_respects_capacity_and_rejects_legacy_jobs(cfg, monkeypatch):
    manager = jobs.JobManager(cfg)
    # Leave jobs queued so capacity and duplicate submissions are deterministic.
    monkeypatch.setattr(manager._executor, "submit", lambda *args: None)
    req = AnalyzeGameRequest(source=URL)
    stopped = manager.cancel(manager.submit(req).job_id)
    waiting = [manager.submit(req) for _ in range(3)]
    with pytest.raises(jobs.JobCapacityError):
        manager.resume(stopped.job_id)
    assert manager.get_job(stopped.job_id).stage == JobStage.CANCELLED
    manager.cancel(waiting[0].job_id)
    assert manager.resume(stopped.job_id).stage == JobStage.QUEUED
    assert manager.queue_positions() == {waiting[1].job_id: 1, waiting[2].job_id: 2, stopped.job_id: 3}
    with pytest.raises(jobs.JobResumeError):
        manager.resume(stopped.job_id)
    old = manager.get_job(waiting[0].job_id)
    old.supports_resume = False
    manager.save_job(old)
    with pytest.raises(jobs.JobResumeError):
        manager.resume(old.job_id)


def test_resume_after_render_failure_and_rename_without_reanalysis(cfg, monkeypatch):
    manager = jobs.JobManager(cfg)
    renders, audits = [], []
    rendering, release = threading.Event(), threading.Event()
    req = AnalyzeGameRequest(source=URL)
    monkeypatch.setattr(pipeline, "prepare_period_videos", lambda *args: [])
    monkeypatch.setattr(pipeline, "build_storyboards", lambda *args: {})

    def audit(settings, request, videos, boards, job_dir, progress):
        audits.append(job_dir.name)
        return [], [], ["revisado"], []

    def render(videos, players, plays, job_dir, *args, **kwargs):
        renders.append(job_dir.name)
        if len(renders) == 1:
            raise RuntimeError("render failed")
        if len(renders) == 2:
            rendering.set()
            assert release.wait(5)

    monkeypatch.setattr(pipeline, "_audit_with_gemini", audit)
    monkeypatch.setattr(pipeline, "render_annotated_clips", render)
    try:
        jid = manager.submit(req).job_id
        manager._executor.submit(lambda: None).result(5)
        assert manager.get_job(jid).stage == JobStage.FAILED
        assert manager.resume(jid).job_id == jid
        assert rendering.wait(5)
        with pytest.raises(jobs.JobResumeError):
            manager.resume(jid)
        manager.rename(jid, "Final")
        release.set()
        manager._executor.submit(lambda: None).result(5)
        state = manager.get_job(jid)
        assert state.stage == JobStage.COMPLETED and state.error is None
        assert state.title == state.request.title == state.summary.title == "Final"
        assert state.summary.scoring_audit_notes == ["revisado"]
        fresh = manager.submit(state.request).job_id
        manager._executor.submit(lambda: None).result(5)
        assert fresh != jid and audits == [jid, fresh] and renders == [jid, jid, fresh]
        manager.rename(jid, "Semifinal")
        assert manager.get_job(jid).summary.title == "Semifinal"
        assert manager.get_job(fresh).title == "Final"
    finally:
        release.set()
        manager._executor.shutdown()


def test_cancel_reaps_active_media_process(cfg, monkeypatch):
    manager = jobs.JobManager(cfg)
    launched, children = threading.Event(), []
    popen = pipeline.subprocess.Popen

    def launch(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        launched.set()
        return child

    def work(*args):
        pipeline._ffmpeg([sys.executable, "-c", "import time; time.sleep(20)"])

    monkeypatch.setattr(pipeline.subprocess, "Popen", launch)
    monkeypatch.setattr(jobs, "run_full_pipeline", work)
    try:
        job = manager.submit(AnalyzeGameRequest(source=URL)).job_id
        assert launched.wait(5)
        assert manager.cancel(job).stage == JobStage.CANCELLED
        manager._executor.submit(lambda: None).result(timeout=5)
        assert children[0].poll() is not None
        assert manager.delete(job)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
        manager._executor.shutdown()


@pytest.mark.parametrize("source", [
    "https://youtube.com.example.org/watch?v=demo1234567",
    "https://example.org/youtube.com/watch?v=demo1234567",
    "https://www.youtube.com@127.0.0.1/watch?v=demo1234567",
    "https://user@www.youtube.com/watch?v=demo1234567",
    "http://youtu.be/demo1234567", "https://youtu.be:8080/demo1234567",
    "https://www.youtube.com/watch?v=bad", "https://youtube.com/playlist?list=demo1234567",
    "file:///game.mp4", "https://example.org/game.mp4", "game.mp4",
])
def test_sources_rejected_before_enqueue(cfg, source):
    manager = jobs.JobManager(cfg)
    with pytest.raises(jobs.JobSourceError):
        manager.submit(AnalyzeGameRequest(source=source))
    assert not manager.list_jobs()


@pytest.mark.parametrize("url", [
    "https://youtu.be/demo1234567?list=abc",
    "https://m.youtube.com/watch?v=demo1234567&list=abc",
    "https://www.youtube.com/live/demo1234567",
    "https://www.youtube.com/shorts/demo1234567",
])
def test_only_canonical_url_reaches_youtube_extractor(cfg, tmp_path, monkeypatch, url):
    import yt_dlp

    class Stop(Exception):
        pass

    def extract(self, source, *, download, ie_key, process):
        assert source == URL and not download and ie_key == "Youtube" and not process
        assert self.params["noplaylist"]
        raise Stop

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
    with pytest.raises(Stop):
        pipeline.prepare_period_videos(AnalyzeGameRequest(source=url), tmp_path, cfg, lambda *a: None)


def test_local_source_is_revalidated_and_never_used_as_decoder_path(cfg, tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    media = root / "match.mp4"
    media.write_bytes(b"fixture")
    req = AnalyzeGameRequest(source="match.mp4")
    with pytest.raises(jobs.JobSourceError):
        pipeline.validate_source(str(media), cfg)
    cfg = replace(cfg, local_media_dir=root)
    outside = tmp_path / "private.mp4"
    outside.write_bytes(b"private")
    for path in (str(outside), "../private.mp4", "missing.mp4"):
        with pytest.raises(jobs.JobSourceError):
            pipeline.validate_source(path, cfg)
    assert pipeline.validate_source(req.source, cfg) == media
    media.unlink()
    with pytest.raises(jobs.JobSourceError):
        pipeline.prepare_period_videos(req, tmp_path / "job", cfg, lambda *a: None)

    media.write_bytes(b"fixture")
    consumed = []

    def ffmpeg(cmd):
        snapshot = Path(cmd[cmd.index("-i") + 1])
        assert snapshot != media and snapshot.read_bytes() == b"fixture"
        assert cmd[cmd.index("-f") + 1] == "mov"
        consumed.append(snapshot)

    monkeypatch.setattr(pipeline, "_ffmpeg", ffmpeg)
    outputs = pipeline.prepare_period_videos(req, tmp_path / "job", cfg, lambda *a: None)
    assert len(consumed) == 1 and not consumed[0].exists()
    assert outputs[0]["path"].parent == tmp_path / "job" / "downloads"


def test_outside_symlink_is_not_accepted(cfg, tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"not media")
    try:
        (root / "game.mp4").symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(jobs.JobSourceError):
        pipeline.validate_source("game.mp4", replace(cfg, local_media_dir=root))

    (root / "game.mp4").unlink()
    (root / "game.mp4").write_bytes(b"fixture")

    def replace_before_open(*args):
        (root / "game.mp4").unlink()
        (root / "game.mp4").symlink_to(outside)

    with pytest.raises(jobs.JobSourceError):
        pipeline.prepare_period_videos(AnalyzeGameRequest(source="game.mp4"), tmp_path / "job",
                                       replace(cfg, local_media_dir=root), replace_before_open)
    assert not (tmp_path / "job" / "input.mp4").exists()


def test_redirect_target_rejected_before_connection(monkeypatch):
    contacted = []

    def handler(req):
        contacted.append(req.url.host)
        return httpx.Response(302, headers={"Location": "https://not-youtube.example/game.ts"})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    with pytest.raises(jobs.JobSourceError):
        pipeline.parse_m3u8("https://first.googlevideo.com/playlist")
    assert contacted == ["first.googlevideo.com"]
