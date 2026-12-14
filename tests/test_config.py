from types import SimpleNamespace
from unittest.mock import Mock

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
    data_dir = Mock(side_effect=lambda app, appauthor=None: data)
    cache_dir = Mock(side_effect=lambda app, appauthor=None: cache)
    monkeypatch.setattr(config.platformdirs, "user_data_dir", data_dir)
    monkeypatch.setattr(config.platformdirs, "user_cache_dir", cache_dir)
    with pytest.raises(config.ConfigError, match=env):
        resolver()
    if config.sys.platform != "win32":
        data_dir.assert_called_once_with("subja", appauthor=False)
        cache_dir.assert_called_once_with("subja", appauthor=False)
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


def test_windows_model_directories_precede_legacy(tmp_path, monkeypatch):
    filename = "ggml-large-v3-turbo.bin"
    dirs = [tmp_path / name / "models" for name in ("data", "cache", "legacy-data", "legacy-cache")]
    for directory in dirs:
        directory.mkdir(parents=True)
        (directory / filename).touch()
    data_dir = Mock(side_effect=lambda app, appauthor=None: (dirs[0] if appauthor is False else dirs[2]).parent)
    cache_dir = Mock(side_effect=lambda app, appauthor=None: (dirs[1] if appauthor is False else dirs[3]).parent)
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", "win32")
        mock.setattr(config.platformdirs, "user_data_dir", data_dir)
        mock.setattr(config.platformdirs, "user_cache_dir", cache_dir)
        assert config._default_model_dirs() == dirs
        for probe in (data_dir, cache_dir):
            probe.assert_any_call("subja", appauthor=False)
            probe.assert_any_call("subja", "subja")
        for directory in dirs:
            assert config.resolve_whisper_model() == directory / filename
            (directory / filename).unlink()
        with pytest.raises(config.ConfigError) as error:
            config.resolve_whisper_model()
        assert str(error.value) == (
            f"Model file {filename} not found. Place it in %LOCALAPPDATA%\\subja\\models\\ "
            "or set --whisper-model or SUBJA_WHISPER_MODEL."
        )
        mock.setattr(config.platformdirs, "user_cache_dir", data_dir)
        assert config._default_model_dirs() == [dirs[0], dirs[2]]


@pytest.mark.parametrize(
    ("platform", "available", "expected"),
    [
        ("linux", ["WenQuanYi Micro Hei", "Source Han Sans SC"], ("Source Han Sans SC", 1.0)),
        ("linux", [], ("WenQuanYi Micro Hei", 1.0)),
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
        assert args == ["fc-list", "--format=%{family}\n"]
        assert kwargs["timeout"] == 5
        return config.subprocess.CompletedProcess(
            args, 0, stdout="Noto Sans CJK SC,思源黑体\nWenQuanYi Micro Hei\n",
        )

    monkeypatch.setattr(config.subprocess, "run", run)
    assert config.detect_cjk_font() == ("Noto Sans CJK SC", 1.0)


def test_font_override_skips_detection(monkeypatch):
    monkeypatch.setattr(config, "_installed_cjk_fonts", lambda: pytest.fail("font probe ran"))
    assert config.detect_cjk_font("Microsoft YaHei") == ("Microsoft YaHei", 0.82)
    assert config.detect_cjk_font(available_fonts=["Noto Sans CJK SC"]) == ("Noto Sans CJK SC", 1.0)


@pytest.fixture
def windows_font_dirs(tmp_path, monkeypatch):
    windows = tmp_path / "system"
    local = tmp_path / "local"
    system_fonts = windows / "Fonts"
    user_fonts = local / "Microsoft" / "Windows" / "Fonts"
    system_fonts.mkdir(parents=True)
    user_fonts.mkdir(parents=True)
    monkeypatch.setenv("WINDIR", str(windows))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(config.shutil, "which", lambda _: None)
    return system_fonts, user_fonts


def test_windows_font_detection_uses_real_system_families(windows_font_dirs, monkeypatch):
    system_fonts, user_fonts = windows_font_dirs
    for name in ("msyh.ttc", "simhei.ttf", "PingFang.ttc", "NotoSansCJKjp-Regular.otf"):
        (system_fonts / name).touch()
    (user_fonts / "Deng.ttf").touch()
    (user_fonts / "NotoSansCJKsc-Regular.ttf").mkdir()
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", "win32")
        mock.setattr(config, "_iter_windows_registry_fonts", lambda: [
            ("Hiragino Sans GB (TrueType)", "HiraginoSansGB.ttc"),
            ("思源黑体 (TrueType)", "SourceHanSansTC-Regular.otf"),
        ])
        assert config.available_cjk_fonts() == ["DengXian", "Microsoft YaHei", "SimHei"]
        assert config.detect_cjk_font() == ("Microsoft YaHei", 0.82)


@pytest.mark.parametrize("filename", [None, "NotoSansCJKsc-Regular.otf", "NotoSansSC-Regular.ttf"])
def test_windows_font_detection_prefers_noto(windows_font_dirs, monkeypatch, filename):
    system_fonts, user_fonts = windows_font_dirs
    (system_fonts / "msyh.ttc").touch()
    entries = [("Noto Sans SC Regular (TrueType)", r"C:\Synthetic\custom.ttf")]
    if filename:
        (user_fonts / filename).touch()
        entries = []
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", "win32")
        mock.setattr(config, "_iter_windows_registry_fonts", lambda: entries)
        assert config.available_cjk_fonts() == ["Microsoft YaHei", "Noto Sans CJK SC"]
        assert config.detect_cjk_font() == ("Noto Sans CJK SC", 1.0)


def test_windows_font_registry_unavailable(windows_font_dirs, monkeypatch):
    open_key = Mock(side_effect=PermissionError("Synthetic registry denial"))
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", "win32")
        mock.setattr(config.shutil, "which", lambda name: name)
        mock.setattr(config.subprocess, "run", Mock(side_effect=config.subprocess.TimeoutExpired("fc-list", 5)))
        mock.setitem(config.sys.modules, "winreg", SimpleNamespace(
            HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2, OpenKey=open_key,
        ))
        assert config.available_cjk_fonts() == []
        assert [call.args[0] for call in open_key.call_args_list] == [1, 2]
        assert config.detect_cjk_font() == ("Microsoft YaHei", 0.82)


def test_windows_registry_probe_matches_names_and_filename_stems():
    entries = [
        ("Display alias", r"C:\Synthetic\SourceHanSansCN-Regular.otf"),
        ("Noto Sans CJK TC Regular (OpenType)", "NotoSansCJKtc-Regular.otf"),
        ("Noto Sans CJK JP_Bold (OpenType)", "NotoSansCJK-JP-Bold.otf"),
        ("思源黑体 (TrueType)", "sourcehansanshw.OTC"),
        ("微软雅黑 (TrueType)", "alias.ttc"),
        ("黑体 (TrueType)", "alias.ttf"),
        ("等线 Light (TrueType)", "alias.ttf"),
    ]
    assert config._probe_windows_fonts(registry_entries=entries, directories=[]) == {
        "Source Han Sans SC", "Microsoft YaHei", "SimHei", "DengXian",
    }
    assert config._match_windows_font_family("思源黑体 (TrueType)") == set()


def test_fc_list_canonicalizes_and_filters_for_windows(monkeypatch):
    with monkeypatch.context() as mock:
        mock.setattr(config.sys, "platform", "win32")
        mock.setattr(config.shutil, "which", lambda name: name)
        mock.setattr(config, "_probe_fc_list_fonts", lambda _: {
            "dengxian", "Microsoft YaHei", "microsoft yahei", "PingFang SC", "Hiragino Sans GB", "WenQuanYi Micro Hei",
        })
        mock.setattr(config, "_probe_windows_fonts", lambda: pytest.fail("native probe ran"))
        assert config.available_cjk_fonts() == ["DengXian", "Microsoft YaHei"]
