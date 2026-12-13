import json
import warnings
from threading import Event

import httpx
import pytest

from subja.adapters import _translation, ollama
from subja.cache import WorkDir
from subja.schema import SourceUnit


def sources(count, *, language="ja", mode="tight", text="星舟が夜空を進む"):
    return tuple(
        SourceUnit(f"u{i}", i, i * 1000, (i + 1) * 1000, text, language, mode)
        for i in range(count)
    )


def unpack(request):
    body = json.loads(request.content)
    prompt = json.loads(body["messages"][1]["content"])
    return body, prompt, [item["index"] for item in prompt["items"]]


def replies(indices, text="星舟划过夜空"):
    return [{"index": index, "text": text} for index in indices]


def response(indices, text="星舟划过夜空"):
    content = "<think>略</think>\n```json\n" + json.dumps({"translations": replies(indices, text)}) + "\n```"
    return httpx.Response(200, json={"message": {"content": content}})


def test_batch_progress_and_cancellation_during_clean_retry(tmp_path, monkeypatch):
    work = WorkDir(tmp_path / "clip.work")
    cancel = Event()
    progress, calls = [], []
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "translated")
    monkeypatch.setenv("OPENAI_API_KEY", "restored from cache")

    def handler(request):
        body, _, indices = unpack(request)
        calls.extend(indices)
        if indices == [1] and body["options"]["temperature"] == 0.05:
            cancel.set()
            return httpx.Response(500)
        return response(indices, "译文 unexpected" if indices == [1] else "星舟划过夜空")

    def report(*event):
        progress.append(event)

    options = dict(model="test", batch_size=1, work_dir=work, binding_hash="binding",
                   on_batch_progress=report, cancel_event=cancel)
    with pytest.raises(ollama.TranslationCancelledError):
        ollama.translate(sources(2), transport=httpx.MockTransport(handler), **options)
    assert calls == [0, 1, 1]
    assert progress == [(1, 2, False, "Batch 1/2 [REDACTED].")]
    saved = work.batch_path(0).read_bytes()
    assert not work.batch_path(1).exists()

    cancel.clear()
    output = ollama.translate(
        sources(2), transport=httpx.MockTransport(lambda req: response(unpack(req)[2])), **options,
    )
    assert progress[1:] == [(1, 2, True, "Batch 1/2 [REDACTED]."),
                            (2, 2, False, "Batch 2/2 [REDACTED].")]
    assert work.batch_path(0).read_bytes() == saved
    assert [unit.index for unit in output] == [0, 1]


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch):
    for name in ("SUBJA_OLLAMA_BATCH_SIZE", "SUBJA_MODEL", "SUBJA_OLLAMA_URL",
                 "SUBJA_OPENAI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_translation.time, "sleep", lambda _: None)


@pytest.mark.parametrize(("mode", "expected"), [("tight", 15), ("sentence", 12)])
def test_defaults_and_sliding_context(mode, expected):
    batches = []

    def handler(request):
        body, prompt, indices = unpack(request)
        assert request.url.path == "/api/chat"
        assert request.extensions["timeout"]["read"] == 180
        assert body["model"] == "test-model"
        assert body["stream"] is False and body["think"] is False
        assert body["format"] == "json" and body["keep_alive"] == "5m"
        assert body["options"] == {"temperature": 0.1, "num_ctx": 8192, "num_predict": 4096}
        batches.append((indices, prompt["context_previous"]))
        return response(indices)

    output = ollama.translate(sources(expected + 1, mode=mode), model="test-model",
                              transport=httpx.MockTransport(handler))
    assert [len(indices) for indices, _ in batches] == [expected, 1]
    assert batches[0][1] == [] and len(batches[1][1]) == 3
    assert len(output) == expected + 1 and output[0].text == "星舟划过夜空"


@pytest.mark.parametrize("failure", ["http", "timeout", "json", "index"])
def test_backoff_and_split_to_single(monkeypatch, failure):
    batches, sleeps = [], []
    monkeypatch.setattr(_translation.time, "sleep", sleeps.append)

    def handler(request):
        _, _, ids = unpack(request)
        batches.append(ids)
        if len(ids) == 1:
            return response(ids)
        if failure == "http":
            return httpx.Response(500)
        if failure == "timeout":
            raise httpx.ReadTimeout("time out", request=request)
        return httpx.Response(200, json={
            "message": {"content": "not json" if failure == "json" else
                        json.dumps({"translations": replies([index + 1 for index in ids])})},
        })

    result = ollama.translate(sources(4), model="test", transport=httpx.MockTransport(handler))
    assert [unit.index for unit in result] == [0, 1, 2, 3]
    assert batches == [[0, 1, 2, 3]] * 3 + [[0, 1]] * 3 + [[0], [1]] + [[2, 3]] * 3 + [[2], [3]]
    assert sleeps == [0.25, 0.5] * 3


@pytest.mark.parametrize("improves", [True, False])
def test_clean_retranslation_each_stray_without_draft(improves):
    prompts = []

    def handler(request):
        body, prompt, ids = unpack(request)
        prompts.append(prompt)
        if len(ids) == 2:
            return response(ids, "初稿 unexpected")
        assert "context_previous" not in prompt and "unexpected" not in str(body)
        assert body["options"]["temperature"] == 0.05
        return response(ids, "净译" if improves else "仍有 unwanted")

    result = ollama.translate(sources(2), model="test", transport=httpx.MockTransport(handler))
    assert len(prompts) == 3
    assert all(unit.retried_stray_en for unit in result)
    assert [unit.text for unit in result] == ["净译" if improves else "初稿 unexpected"] * 2


def test_english_does_not_trigger_clean_retry():
    received = []

    def handler(request):
        _, _, ids = unpack(request)
        received.append(ids)
        return response(ids, "普通 unexpected")

    result = ollama.translate(sources(1, language="en"), model="test", transport=httpx.MockTransport(handler))
    assert received == [[0]] and not result[0].retried_stray_en


def test_repeat_folding_and_env_batch_size(monkeypatch):
    phrase = "星舟と月の間に小さな灯が見えた"
    monkeypatch.setenv("SUBJA_OLLAMA_BATCH_SIZE", "1")
    seen = []

    def handler(request):
        _, prompt, ids = unpack(request)
        seen.append(ids)
        assert prompt["items"][0]["text"] == phrase
        return response(ids)

    result = ollama.translate(sources(2, text=phrase * 3), model="test", transport=httpx.MockTransport(handler))
    assert seen == [[0], [1]]
    assert result[0].source_text == phrase * 3


def test_resume_after_failure(tmp_path):
    work = WorkDir(tmp_path / "clip.work")
    seen = []

    def fail_after_first(request):
        _, _, ids = unpack(request)
        return response(ids) if ids == [0] else httpx.Response(403)

    opts = dict(model="test", batch_size=1, work_dir=work, binding_hash="same")
    with pytest.raises(ollama.TranslationError, match="HTTP 403"):
        ollama.translate(sources(2), transport=httpx.MockTransport(fail_after_first), **opts)
    assert work.batch_path(0).is_file() and not work.batch_path(1).exists()

    def resume(request):
        _, prompt, ids = unpack(request)
        seen.append(ids)
        assert prompt["context_previous"][0]["translated_text"] == "星舟划过夜空"
        return response(ids, "抵达月面")

    result = ollama.translate(sources(2), transport=httpx.MockTransport(resume), **opts)
    assert seen == [[1]]
    assert [unit.text for unit in result] == ["星舟划过夜空", "抵达月面"]
    assert work.commit_translated_units(sources=sources(2), expected_binding_hash="same").units == result


@pytest.mark.parametrize(("unload", "fails"), [(False, False), (True, False), (True, True)])
def test_unload_switch_and_finally(unload, fails):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/generate":
            assert json.loads(request.content) == {"model": "test", "keep_alive": 0}
            assert request.extensions["timeout"]["read"] == 30
            return httpx.Response(200)
        return httpx.Response(403) if fails else response([0])

    opts = dict(model="test", unload_after=unload, transport=httpx.MockTransport(handler))
    if fails:
        with pytest.raises(ollama.TranslationError, match="HTTP 403"):
            ollama.translate(sources(1), **opts)
    else:
        ollama.translate(sources(1), **opts)
    assert paths == (["/api/chat", "/api/generate"] if unload else ["/api/chat"])


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("unload", ["ok", "http", "connect", "warning-as-error"])
def test_unload_warnings_preserve_translation(tmp_path, monkeypatch, fails, unload):
    secret = "synthetic-unload-credential"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", secret)
    work = WorkDir(tmp_path / "clip.work")

    def handler(request):
        if request.url.path == "/api/generate":
            if unload == "connect":
                raise httpx.ConnectError(f"failed using {secret}", request=request)
            return httpx.Response(200 if unload == "ok" else 500, text=secret)
        assert request.url.path == "/api/chat"
        return httpx.Response(403) if fails else response([0])

    opts = dict(model="test", unload_after=True, transport=httpx.MockTransport(handler),
                work_dir=work, binding_hash="binding")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error" if unload == "warning-as-error" else "always")
        if fails:
            with pytest.raises(ollama.TranslationError, match="HTTP 403"):
                ollama.translate(sources(1), **opts)
        else:
            result = ollama.translate(sources(1), **opts)
            assert [unit.text for unit in result] == ["星舟划过夜空"]

    if unload in ("ok", "warning-as-error"):
        assert caught == []
    else:
        warning, = caught
        assert warning.category is RuntimeWarning
        assert secret not in str(warning.message)
        expected = {
            "http": "Ollama model unload failed with HTTP 500.",
            "connect": "Ollama model unload failed: ConnectError: failed using [REDACTED]",
        }
        assert str(warning.message) == expected[unload]
    assert json.loads(work.usage_path.read_bytes())["requests_total"] == 1


@pytest.mark.parametrize("context", [4096, 6143, True])
def test_num_ctx_floor_rejects_before_request(context):
    def unexpected(request):
        pytest.fail("unexpected request")

    with pytest.raises(ollama.TranslationError, match="6144"):
        ollama.translate(sources(1), model="test", num_ctx=context, transport=httpx.MockTransport(unexpected))


def test_num_ctx_floor_accepted():
    def handler(request):
        body, _, ids = unpack(request)
        assert body["options"]["num_ctx"] == 6144
        return response(ids)

    ollama.translate(sources(1), model="test", num_ctx=6144, transport=httpx.MockTransport(handler))
