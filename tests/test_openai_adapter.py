import json
import traceback
from threading import Event

import httpx
import pytest

from subja.adapters import _translation, openai_compat
from subja.cache import WorkDir
from tests.test_ollama_adapter import replies, sources, unpack


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch):
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "https://cloud.invalid/v1/")
    monkeypatch.setenv("SUBJA_MODEL", "sample-model")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("SUBJA_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(_translation.time, "sleep", lambda _: None)


def response(indices, text="星舟划过夜空", *, usage=None, bare=False):
    translations = replies(indices, text)
    content = translations if bare else {"translations": translations}
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps(content)}}], "usage": usage,
    })


@pytest.mark.parametrize("failure", ["backoff", "unsupported_field"])
def test_batch_progress_and_cooperative_cancellation(tmp_path, monkeypatch, failure):
    work = WorkDir(tmp_path / "clip.work")
    cancel = Event()
    progress, calls, delays = [], [], []
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "Batch")

    def wait(delay):
        delays.append(delay)
        cancel.set()
        return True

    monkeypatch.setattr(cancel, "wait", wait)
    monkeypatch.setattr(_translation.time, "sleep", lambda _: pytest.fail("Use Event.wait for backoff"))

    def handler(request):
        _, _, indices = unpack(request)
        calls.extend(indices)
        if indices == [0]:
            return response(indices)
        if failure == "unsupported_field":
            cancel.set()
            return httpx.Response(422, text="response_format")
        return httpx.Response(429)

    def report(*event):
        progress.append(event)

    options = dict(batch_size=1, work_dir=work, binding_hash="binding",
                   on_batch_progress=report, cancel_event=cancel)
    with pytest.raises(openai_compat.TranslationCancelledError):
        openai_compat.translate(sources(2), transport=httpx.MockTransport(handler), **options)
    assert calls == [0, 1]
    assert delays == ([0.25] if failure == "backoff" else [])
    assert progress == [(1, 2, False, "[REDACTED] 1/2 translated.")]
    saved = work.batch_path(0).read_bytes()
    assert not work.batch_path(1).exists()

    cancel.clear()
    output = openai_compat.translate(
        sources(2), transport=httpx.MockTransport(lambda req: response(unpack(req)[2])), **options,
    )
    assert progress[1:] == [(1, 2, True, "[REDACTED] 1/2 restored from cache."),
                            (2, 2, False, "[REDACTED] 2/2 translated.")]
    assert work.batch_path(0).read_bytes() == saved
    assert [unit.index for unit in output] == [0, 1]


@pytest.mark.parametrize("effort", ["", "medium"])
def test_request_defaults_headers_and_bare_list(monkeypatch, effort):
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "primary-synthetic")
    monkeypatch.setenv("OPENAI_API_KEY", "fallback-synthetic")
    sizes = []

    def handler(request):
        body, _, ids = unpack(request)
        sizes.append(len(ids))
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer primary-synthetic"
        assert request.extensions["timeout"]["read"] == 120
        assert body["model"] == "sample-model" and body["temperature"] == 0.2
        assert body["response_format"] == {"type": "json_object"}
        assert body.get("reasoning_effort") == (effort or None)
        return response(ids, bare=True)

    result = openai_compat.translate(sources(26), reasoning_effort=effort, transport=httpx.MockTransport(handler))
    assert sizes == [25, 1] and len(result) == 26


@pytest.mark.parametrize("key", [None, "fallback-synthetic"])
def test_optional_authorization(monkeypatch, key):
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", key)

    def handler(request):
        assert request.headers.get("authorization") == (f"Bearer {key}" if key else None)
        return response([0])

    openai_compat.translate(sources(1), transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(("status", "field", "error"), [
    (400, "reasoning_effort", "unsupported reasoning_effort"),
    (422, "response_format", "unsupported response_format"),
    (422, "reasoning_effort", "unknown option"),
])
def test_compatibility_drops_field_only_for_failing_batch(tmp_path, status, field, error):
    work = WorkDir(tmp_path / "clip.work")
    seen = []

    def handler(request):
        body, _, ids = unpack(request)
        seen.append((ids, frozenset(body)))
        if "response_format" in body:
            assert body["response_format"] == {"type": "json_object"}
        if ids == [0] and field in body:
            return httpx.Response(status, text=error)
        return response(ids)

    openai_compat.translate(
        sources(2), batch_size=1, reasoning_effort="low", work_dir=work,
        binding_hash="binding", transport=httpx.MockTransport(handler),
    )
    assert [ids for ids, _ in seen] == [[0], [0], [1]]
    assert seen[0][1] == seen[2][1] == seen[1][1] | {field}
    usage = json.loads(work.usage_path.read_bytes())
    assert usage["dropped_fields"] == [field] and usage["requests_total"] == 3
    assert usage["retries_total"] == 1


def test_compatibility_unknown_field_fallback_order():
    seen = []

    def handler(request):
        body, _, ids = unpack(request)
        seen.append(set(body))
        return httpx.Response(422, text="unknown option") if len(seen) < 3 else response(ids)

    openai_compat.translate(sources(1), reasoning_effort="high", transport=httpx.MockTransport(handler))
    assert seen[0] == seen[1] | {"reasoning_effort"}
    assert seen[1] == seen[2] | {"response_format"}


@pytest.mark.parametrize("succeeds", [True, False])
def test_cloud_split_depth_and_backoff(tmp_path, monkeypatch, succeeds):
    work = WorkDir(tmp_path / "clip.work")
    seen, sleeps = [], []
    monkeypatch.setattr(_translation.time, "sleep", sleeps.append)
    assert openai_compat.CLOUD_MAX_SPLIT_DEPTH == 2

    def handler(request):
        _, _, ids = unpack(request)
        seen.append(ids)
        return response(ids) if succeeds and len(ids) <= 2 else httpx.Response(200, text="invalid")

    opts = dict(work_dir=work, binding_hash="binding", transport=httpx.MockTransport(handler))
    if succeeds:
        assert len(openai_compat.translate(sources(8), **opts)) == 8
        assert seen == [list(range(8))] * 3 + [[0, 1, 2, 3]] * 3 + [[0, 1], [2, 3]] + [[4, 5, 6, 7]] * 3 + [[4, 5], [6, 7]]
        assert sleeps == [0.25, 0.5] * 3
        split_count = 3
    else:
        with pytest.raises(openai_compat.TranslationError, match="Invalid translation response"):
            openai_compat.translate(sources(8), **opts)
        assert [len(ids) for ids in seen] == [8] * 3 + [4] * 3 + [2] * 3
        assert not work.batch_path(0).exists()
        split_count = 2
    usage = json.loads(work.usage_path.read_bytes())
    assert usage["splits_total"] == split_count and usage["requests_total"] == len(seen)
    assert usage["retries_total"] == len(sleeps)


def test_secrets_absent_from_translation_cache_usage_and_http_logs(tmp_path, monkeypatch, caplog):
    key = "long-synthetic-value"
    fallback = "fallback-synthetic-value"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", key)
    monkeypatch.setenv("OPENAI_API_KEY", fallback)
    caplog.set_level("INFO", logger="httpx")
    work = WorkDir(tmp_path / "clip.work")

    def handler(request):
        return response([0], f"译文 Bearer {key} sk-anonymous {fallback}", usage={
            "prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6,
            "completion_tokens_details": {"reasoning_tokens": 1, "secret": key},
            "secret": key, "user": fallback,
        })

    result = openai_compat.translate(
        sources(1, language="en", text=f"星舟 {key}"), work_dir=work, binding_hash="safe",
        transport=httpx.MockTransport(handler),
    )
    usage = json.loads(work.usage_path.read_bytes())
    assert usage["usage_reported_requests"] == 1
    assert (usage["prompt_tokens"], usage["completion_tokens"], usage["reasoning_tokens"], usage["total_tokens"]) == (4, 2, 1, 6)
    assert result[0].text == "译文 [REDACTED] [REDACTED] [REDACTED]"
    for public_text in (repr(result), work.usage_path.read_text(), work.batch_path(0).read_text(), caplog.text):
        assert key not in public_text and fallback not in public_text and "sk-anonymous" not in public_text


def test_exception_traceback_and_failed_usage_are_redacted(tmp_path, monkeypatch):
    key = "synthetic-opaque"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", key)
    work = WorkDir(tmp_path / "clip.work")

    def handler(request):
        raise httpx.ReadTimeout(f"Bearer {key}, sk-extra-value", request=request)

    with pytest.raises(openai_compat.TranslationError, match="ReadTimeout") as err:
        openai_compat.translate(
            sources(1), work_dir=work, binding_hash="safe", transport=httpx.MockTransport(handler),
        )
    public_text = "".join(traceback.format_exception(err.value)) + work.usage_path.read_text()
    assert key not in public_text and "sk-extra-value" not in public_text
    usage = json.loads(work.usage_path.read_bytes())
    assert usage["requests_total"] == 3 and usage["retries_total"] == 2


def test_resume_from_previous_batch_and_binding_invalidation(tmp_path):
    work = WorkDir(tmp_path / "clip.work")
    seen = []

    def first(request):
        _, _, ids = unpack(request)
        return response(ids) if ids == [0] else httpx.Response(401)

    opts = dict(work_dir=work, batch_size=1)
    with pytest.raises(openai_compat.TranslationError, match="401"):
        openai_compat.translate(sources(2), binding_hash="first", transport=httpx.MockTransport(first), **opts)
    assert work.batch_path(0).exists() and not work.batch_path(1).exists()

    def resume(request):
        _, _, ids = unpack(request)
        seen.append(ids)
        return response(ids)

    transport = httpx.MockTransport(resume)
    openai_compat.translate(sources(2), binding_hash="first", transport=transport, **opts)
    assert seen == [[1]]
    assert json.loads(work.usage_path.read_bytes())["requests_total"] == 1
    openai_compat.translate(sources(2), binding_hash="second", transport=transport, **opts)
    assert seen == [[1], [0], [1]]


def test_repeat_folding_and_clean_retry(tmp_path):
    work = WorkDir(tmp_path / "clip.work")
    phrase = "星舟と月の間に小さな灯が見えた"
    seen = []

    def handler(request):
        body, prompt, ids = unpack(request)
        seen.append(ids)
        assert prompt["items"][0]["text"] == phrase
        if len(seen) == 1:
            return response(ids, "错误 drafting")
        assert "context_previous" not in prompt and "drafting" not in str(body)
        return response(ids, "微光照亮月面")

    result = openai_compat.translate(
        sources(1, text=phrase * 3), work_dir=work, binding_hash="safe",
        transport=httpx.MockTransport(handler),
    )
    assert seen == [[0], [0]]
    assert result[0].retried_stray_en and result[0].text == "微光照亮月面"
    assert result[0].source_text == phrase * 3


@pytest.mark.parametrize(("batch_size", "expected"), [(0, [1, 1]), (100, [2])])
def test_batch_size_clamps(batch_size, expected):
    seen = []

    def handler(request):
        _, _, ids = unpack(request)
        seen.append(len(ids))
        return response(ids)

    openai_compat.translate(sources(2), batch_size=batch_size, transport=httpx.MockTransport(handler))
    assert seen == expected
