import pytest

from subja import config


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "SUBJA_MODEL", "SUBJA_OLLAMA_URL", "SUBJA_OPENAI_BASE_URL",
        "SUBJA_OPENAI_API_KEY", "OPENAI_API_KEY",
        "SUBJA_WHISPER_BIN", "SUBJA_WHISPER_MODEL", "SUBJA_VAD_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_model_resolution(monkeypatch):
    monkeypatch.setenv("SUBJA_MODEL", " env-model ")
    assert config.resolve_model() == "env-model"
    assert config.resolve_model("explicit-model") == "explicit-model"


def test_missing_model_help():
    with pytest.raises(config.ConfigError, match=r"--model.*SUBJA_MODEL.*qwen4:35b-a3b.*ollama list"):
        config.resolve_model()
    with pytest.raises(config.ConfigError, match=r"--model.*SUBJA_MODEL") as error:
        config.resolve_model(backend="openai")
    assert "ollama list" not in str(error.value)


def test_ollama_url_precedence(monkeypatch):
    assert config.resolve_ollama_url() == "http://127.0.0.1:11434"
    monkeypatch.setenv("SUBJA_OLLAMA_URL", "http://remote.invalid/ollama/")
    assert config.resolve_ollama_url() == "http://remote.invalid/ollama"
    assert config.resolve_ollama_url("https://explicit.invalid/") == "https://explicit.invalid"


def test_openai_url_precedence(monkeypatch):
    with pytest.raises(config.ConfigError, match="SUBJA_OPENAI_BASE_URL"):
        config.resolve_openai_base_url()
    monkeypatch.setenv("SUBJA_OPENAI_BASE_URL", "https://cloud.invalid/v1/")
    assert config.resolve_openai_base_url() == "https://cloud.invalid/v1"
    assert config.resolve_openai_base_url("http://local.invalid/v1/") == "http://local.invalid/v1"


@pytest.mark.parametrize("url", ["http://u:PRIVATE@host", "ftp://host", "http://host?key=value", "http://host:0x"])
def test_invalid_url_is_not_echoed(url):
    with pytest.raises(config.ConfigError) as err:
        config.resolve_openai_base_url(url)
    assert url not in str(err.value)


def test_api_key_env_precedence(monkeypatch):
    assert config.get_openai_api_key() == ""
    monkeypatch.setenv("OPENAI_API_KEY", "fallback-value")
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", " ")
    assert config.get_openai_api_key() == "fallback-value"
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", " primary-value ")
    assert config.get_openai_api_key() == "primary-value"


def test_redacts_patterns_explicit_and_both_environment_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fallback-value")
    monkeypatch.setenv("SUBJA_OPENAI_API_KEY", "primary-value")
    message = "bEaReR opaque-value; sk-anonymous primary-value fallback-value sk-explicit.extra"
    assert config.redact_secrets(message, "sk-explicit.extra") == (
        "[REDACTED]; [REDACTED] [REDACTED] [REDACTED] [REDACTED]"
    )


def test_whisper_executable_precedence(tmp_path, monkeypatch):
    paths = []
    monkeypatch.setattr(config.shutil, "which", lambda name: paths.append(name) or str(tmp_path / name))
    assert config.resolve_whisper_bin() == tmp_path / "whisper-cli"
    monkeypatch.setenv("SUBJA_WHISPER_BIN", "custom")
    assert config.resolve_whisper_bin() == tmp_path / "custom"
    assert config.resolve_whisper_bin("explicit") == tmp_path / "explicit"
    assert paths == ["whisper-cli", "custom", "explicit"]


def test_missing_executable(monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    with pytest.raises(config.ConfigError, match="whisper-cli.*PATH"):
        config.resolve_whisper_bin()


@pytest.mark.parametrize(
    ("resolver", "env", "default"),
    [
        (config.resolve_whisper_model, "SUBJA_WHISPER_MODEL", "ggml-large-v3-turbo.bin"),
        (config.resolve_vad_model, "SUBJA_VAD_MODEL", "ggml-silero-v6.2.0.bin"),
    ],
)
def test_weight_lookup(tmp_path, monkeypatch, resolver, env, default):
    data = tmp_path / "data"
    cache = tmp_path / "cache"
    monkeypatch.setattr(config.platformdirs, "user_data_dir", lambda app: data)
    monkeypatch.setattr(config.platformdirs, "user_cache_dir", lambda app: cache)
    with pytest.raises(config.ConfigError, match=env):
        resolver()
    (cache / "models").mkdir(parents=True)
    (cache / "models" / default).touch()
    assert resolver() == cache / "models" / default
    (data / "models").mkdir(parents=True)
    (data / "models" / default).touch()
    assert resolver() == data / "models" / default
    override = tmp_path / "other.bin"
    override.touch()
    monkeypatch.setenv(env, str(override))
    assert resolver() == override
    assert resolver(cache / "models" / default) == cache / "models" / default
    with pytest.raises(config.ConfigError, match=env):
        resolver(tmp_path / "wrong")


@pytest.mark.parametrize(
    ("platform", "available", "expected"),
    [
        ("linux", ["WenQuanYi Micro Hei", "Source Han Sans SC"], ("Source Han Sans SC", 1.0)),
        ("win32", ["SimHei", "Microsoft YaHei"], ("Microsoft YaHei", 0.82)),
        ("win32", ["SimHei"], ("SimHei", 0.82)),
        ("darwin", ["PingFang SC", "Noto Sans CJK SC"], ("Noto Sans CJK SC", 1.0)),
        ("darwin", ["Hiragino Sans GB"], ("Hiragino Sans GB", 0.82)),
        ("darwin", [], ("PingFang SC", 0.82)),
    ],
)
def test_cjk_font_selection(monkeypatch, platform, available, expected):
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", platform)
        mock.setattr(config, "_installed_cjk_fonts", lambda: available)
        assert config.detect_cjk_font() == expected


def test_fc_list_reads_multiple_families(monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda binary: binary)

    def run(args, **kwargs):
        assert args[0] == "fc-list"
        assert kwargs["timeout"] == 5
        return config.subprocess.CompletedProcess(
            args, 0, stdout="Noto Sans CJK SC,思源黑体\nWenQuanYi Micro Hei\n",
        )

    monkeypatch.setattr(config.subprocess, "run", run)
    assert config.detect_cjk_font() == ("Noto Sans CJK SC", 1.0)


def test_font_override_skips_detection(monkeypatch):
    monkeypatch.setattr(config, "_installed_cjk_fonts", lambda: pytest.fail("font probe ran"))
    assert config.detect_cjk_font("Microsoft YaHei") == ("Microsoft YaHei", 0.82)
