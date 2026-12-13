"""Verify job ordering, cancellation, redaction, and SSE replay offline."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from subja import pipeline
from subja.web import create_app
from subja.web.jobs import JobManager


def _read_events(client, job_id):
    with client.stream("GET", f"/api/jobs/{job_id}/events") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        frames = []
        for frame in response.read().decode().strip().split("\n\n"):
            event, data = frame.splitlines()
            frames.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    assert frames[-1][0] == "done" and sum(kind == "done" for kind, _ in frames) == 1
    return frames


def test_serial_run_jobs_and_sse(tmp_path, monkeypatch):
    (tmp_path / "a.mp4").touch()
    (tmp_path / "b.srt").touch()
    monkeypatch.setenv("SUBJA_MODEL", "synthetic-default")
    first_started, second_started, release = Event(), Event(), Event()
    lock = Lock()
    order = []
    active = peak = 0

    def run(input_path, *, from_srt, on_progress, model, cancel_event, **options):
        nonlocal active, peak
        source = input_path or from_srt
        assert model is None and cancel_event is not None
        with lock:
            order.append(source.name)
            active += 1
            peak = max(peak, active)
        try:
            on_progress(pipeline.ProgressEvent("l1_asr", 1, 1, True, "ASR ready."))
            if source.name == "a.mp4":
                first_started.set()
                assert release.wait(5)
            else:
                second_started.set()
            on_progress(pipeline.ProgressEvent("l3_translate", 1, 2, False, "Translation ready."))
            return pipeline.PipelineResult(source.with_suffix(source.suffix + ".work"), {"ass": source.with_suffix(".ass")})
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(pipeline, "run_pipeline", run)
    manager = JobManager()
    shutdown = Mock(wraps=manager.shutdown)
    monkeypatch.setattr(manager, "shutdown", shutdown)
    app = create_app(root=tmp_path, job_manager=manager)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        try:
            response = client.post("/api/jobs/run", json={"input_path": "a.mp4"})
            assert response.status_code == 202
            first = response.json()
            assert first["status"] == "queued" and first["started_at"] is None
            assert first_started.wait(5)
            response = client.post("/api/jobs/run", json={"from_srt": "b.srt"})
            assert response.status_code == 202
            second = response.json()
            assert not second_started.is_set()
            jobs = client.get("/api/jobs").json()
            assert [(job["job_id"], job["status"]) for job in jobs] == [
                (second["job_id"], "queued"), (first["job_id"], "running"),
            ]
        finally:
            release.set()
        first_events = _read_events(client, first["job_id"])
        second_events = _read_events(client, second["job_id"])
        for frames, name in ((first_events, "a.mp4"), (second_events, "b.srt")):
            progress = [event for kind, event in frames if kind == "progress" and event["stage"]]
            assert [(event["stage"], event["current"], event["total"], event["cache_hit"]) for event in progress] == [
                ("l1_asr", 1, 1, True), ("l3_translate", 1, 2, False),
            ]
            done = frames[-1][1]
            assert done["status"] == "completed" and done["target"] == name and done["finished_at"]
            assert done["result"]["work_dir"] == f"{name}.work"
            assert str(tmp_path) not in json.dumps(frames)
        assert order == ["a.mp4", "b.srt"] and peak == 1 and active == 0
        assert _read_events(client, first["job_id"]) == first_events
    shutdown.assert_called_once_with()


def test_cancel_running_and_queued_jobs(tmp_path, monkeypatch):
    for filename in ("running.mp4", "queued.mp4"):
        (tmp_path / filename).touch()
    started = Event()
    cancelled = Event()
    calls = []

    def run(input_path, *, on_progress, cancel_event, **kwargs):
        calls.append(input_path.name)
        on_progress(pipeline.ProgressEvent("l3_translate", 1, 4, message="Saved batch."))
        started.set()
        assert cancel_event.wait(5)
        cancelled.set()
        raise pipeline.PipelineCancelledError("cancelled by test")

    monkeypatch.setattr(pipeline, "run_pipeline", run)
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        running = client.post("/api/jobs/run", json={"input_path": "running.mp4"}).json()["job_id"]
        assert started.wait(5)
        queued = client.post("/api/jobs/run", json={"input_path": "queued.mp4"}).json()["job_id"]
        cancelled_job = client.post(f"/api/jobs/{queued}/cancel").json()
        assert cancelled_job["status"] == "cancelled" and cancelled_job["started_at"] is None
        assert cancelled_job["message"] == "Job cancelled." and cancelled_job["finished_at"]
        assert _read_events(client, queued)[-1] == ("done", cancelled_job)
        assert client.post(f"/api/jobs/{running}/cancel").status_code == 200
        assert cancelled.wait(5)
        done = _read_events(client, running)[-1][1]
        assert done["status"] == "cancelled" and done["current"] == 1 and done["error"] is None
        for _ in range(2):
            assert client.post(f"/api/jobs/{running}/cancel").json() == done
        assert client.get(f"/api/jobs/{running}").json() == done
        assert calls == ["running.mp4"]


def test_live_sse_subscribers_receive_the_same_events(tmp_path, monkeypatch):
    video = tmp_path / "clip.mp4"
    video.touch()
    release = Event()
    started = Event()
    subscribed = [Event(), Event()]
    manager = JobManager()
    original = manager.iter_events
    count = 0
    lock = Lock()

    def observe(job_id):
        nonlocal count
        events = original(job_id)
        try:
            first = next(events)
            with lock:
                subscribed[count].set()
                count += 1
            yield first
            yield from events
        finally:
            events.close()

    def run(input_path, *, on_progress, **kwargs):
        on_progress(pipeline.ProgressEvent("l1_asr", 1, 1))
        started.set()
        assert release.wait(5)
        on_progress(pipeline.ProgressEvent("l4_render", 1, 1))
        return pipeline.PipelineResult(input_path.with_suffix(".mp4.work"), {})

    monkeypatch.setattr(manager, "iter_events", observe)
    monkeypatch.setattr(pipeline, "run_pipeline", run)
    app = create_app(root=tmp_path, job_manager=manager)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        job_id = client.post("/api/jobs/run", json={"input_path": video.name}).json()["job_id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_read_events, client, job_id)
            second = pool.submit(_read_events, client, job_id)
            try:
                assert started.wait(5) and all(event.wait(5) for event in subscribed)
            finally:
                release.set()
            frames = first.result(timeout=5)
            assert frames == second.result(timeout=5)
            assert frames[-1][1]["status"] == "completed"
            assert [item["stage"] for kind, item in frames if kind == "progress" and item["stage"]] == [
                "l1_asr", "l4_render",
            ]


def test_burn_results_and_errors_are_redacted(tmp_path, monkeypatch):
    key = "configured-test-credential"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", key)
    video = tmp_path / "input.mp4"
    video.touch()
    subtitle = tmp_path / "input.ass"
    subtitle.touch()
    output = tmp_path / "out.mp4"
    secret_hint = f"{key} Bearer synthetic-bearer sk-synthetic-token '{tmp_path}'"

    def burn(video, *, ass, out, on_progress, cancel_event, crf, **kwargs):
        assert ass == subtitle and out == output and not cancel_event.is_set()
        on_progress(pipeline.ProgressEvent("burn", 1, 1, message=secret_hint))
        if crf == 24:
            raise RuntimeError(secret_hint)
        return output

    monkeypatch.setattr(pipeline, "burn_pipeline", burn)
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        options = {"video_path": video.name, "ass_path": subtitle.name, "out_path": output.name}
        for crf, status in ((23, "completed"), (24, "failed")):
            response = client.post("/api/jobs/burn", json=options | {"crf": crf})
            assert response.status_code == 202
            frames = _read_events(client, response.json()["job_id"])
            done = frames[-1][1]
            assert done["status"] == status and done["kind"] == "burn" and "[REDACTED]" in done["message"]
            if status == "completed":
                assert done["result"] == {"burned_video": "out.mp4"}
            else:
                assert "[REDACTED]" in done["error"] and done["result"] is None
            assert all(secret not in json.dumps(frames) for secret in (key, "synthetic-bearer", "sk-synthetic-token", str(tmp_path)))


def test_job_validation_and_unknown_ids(tmp_path):
    for filename in ("clip.mp4", "glossary.txt"):
        (tmp_path / filename).touch()
    (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
    app = create_app(root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/jobs/run", json={"input_path": "clip.mp4", "glossary_path": "glossary.txt"})
        assert response.status_code == 400
        assert client.post("/api/jobs/run", json={"input_path": "missing.mp4"}).status_code == 404
        assert client.post("/api/jobs/run", json={"input_path": "clip.mp4", "out_dir": "escape/out"}).status_code == 403
        assert client.post("/api/jobs/burn", json={"video_path": "clip.mp4", "out_path": "escape/out.mp4"}).status_code == 403
        assert client.get("/api/jobs/missing").status_code == 404
        assert client.post("/api/jobs/missing/cancel").status_code == 404
        rejection = client.post("/api/jobs/missing/cancel", json={"token": "unused-test-secret"})
        assert rejection.status_code == 422 and "unused-test-secret" not in rejection.text
        assert client.get("/api/jobs/missing/events").status_code == 404
        assert client.get("/api/jobs").json() == []
