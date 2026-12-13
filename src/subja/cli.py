"""The subja command line."""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from . import pipeline
from .config import redact_secrets
from .core.render import MAX_MARGIN_V, SUBTITLE_STYLES, parse_resolution
from .schema import dumps_strict_json


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error(redact_secrets(message))


def _integer(minimum: int, maximum: int | None = None):
    def parse(raw: str) -> int:
        try:
            number = int(raw)
            if number >= minimum and (maximum is None or number <= maximum):
                return number
        except ValueError:
            pass
        requirement = f"from {minimum} to {maximum}" if maximum is not None else f"of at least {minimum}"
        raise argparse.ArgumentTypeError(f"expected an integer {requirement}")
    return parse


def _resolution(raw: str) -> str:
    try:
        width, height = parse_resolution(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(redact_secrets(str(exc))) from None
    return f"{width}x{height}"


def _render_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--srt-format", choices=("zh", "bilingual", "both"), default="both")
    parser.add_argument("--style", choices=SUBTITLE_STYLES, default="default")
    parser.add_argument("--margin-v", type=_integer(0, MAX_MARGIN_V))
    parser.add_argument("--font")
    parser.add_argument("--max-cue-chars", type=_integer(1))
    parser.add_argument("--resolution", type=_resolution, metavar="WxH")
    parser.add_argument("--out-dir", type=Path)
    parser.add_argument("--work-dir", type=Path)


def build_parser() -> argparse.ArgumentParser:
    """Describe the public commands and their argument constraints."""
    parser = _Parser(prog="subja", description="Generate, translate and export video subtitles.",
                     allow_abbrev=False)
    parser.add_argument("-v", "--verbose", action="store_true", help="show pipeline stages")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="recognize, translate and export", allow_abbrev=False)
    run.add_argument("input_path", metavar="INPUT", type=Path, nargs="?")
    run.add_argument("-l", "--language", choices=("ja", "en"), default="ja")
    run.add_argument("--mode", choices=("tight", "sentence"), default="tight")
    run.add_argument("--backend", choices=("ollama", "openai"), default="ollama")
    run.add_argument("--model", help="translation model (or SUBJA_MODEL)")
    run.add_argument("--ollama-url")
    run.add_argument("--openai-base-url")
    run.add_argument("--batch-size", type=_integer(1, 50))
    run.add_argument("--reasoning-effort", choices=("", "low", "medium", "high"), default="")
    run.add_argument("--unload-after", action="store_true")
    run.add_argument("--glossary", type=Path)
    run.add_argument("--asr-prompt")
    run.add_argument("--whisper-bin", type=Path)
    run.add_argument("--whisper-model", type=Path)
    run.add_argument("--vad-model", type=Path)
    run.add_argument("--threads", type=_integer(1), default=4)
    run.add_argument("--from-srt", type=Path, help="import a human-verified SRT")
    run.add_argument("--burn", action="store_true")
    run.add_argument("--force-asr", action="store_true")
    run.add_argument("--force-translate", action="store_true")
    _render_options(run)

    render = commands.add_parser("render", help="re-export translated subtitles", allow_abbrev=False)
    render.add_argument("input_path", metavar="INPUT_OR_WORKDIR", type=Path)
    _render_options(render)

    burn = commands.add_parser("burn", help="encode video with hard subtitles", allow_abbrev=False)
    burn.add_argument("video", metavar="VIDEO", type=Path)
    burn.add_argument("--ass", type=Path)
    burn.add_argument("--work-dir", type=Path)
    burn.add_argument("--out", type=Path)
    burn.add_argument("--crf", type=_integer(0, 51), default=23)
    burn.add_argument("--preset", default="veryfast")
    burn.add_argument("--threads", type=_integer(0), default=0)
    burn.add_argument("--audio-codec", default="aac")

    doctor = commands.add_parser("doctor", help="inspect local tools and services", allow_abbrev=False)
    doctor.add_argument("--ollama-url")
    doctor.add_argument("--openai-base-url")
    doctor.add_argument("--whisper-bin", type=Path)
    doctor.add_argument("--json", action="store_true")

    clean = commands.add_parser("clean", help="remove cached work", allow_abbrev=False)
    clean.add_argument("input_path", metavar="INPUT_OR_WORKDIR", type=Path)
    clean.add_argument("--work-dir", type=Path)
    clean.add_argument("--layer", choices=("l1", "l2", "l3", "l4", "all"), default="l4")
    clean.add_argument("--all", action="store_true", help="remove the entire work directory")
    clean.add_argument("--dry-run", action="store_true")
    clean.add_argument("--yes", action="store_true")

    web = commands.add_parser("web", help="start the local web UI", allow_abbrev=False)
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=_integer(1, 65535), help="bind port (default: 8765 with fallback)")
    web.add_argument("--root", type=Path)
    web.add_argument("--no-open", action="store_true", help="do not open a browser")

    for command in (run, render, burn, doctor, clean, web):
        command.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                             help="show additional details")
    return parser


def _show_doctor(console: Console, report: dict) -> None:
    table = Table(title="subja doctor")
    table.add_column("Check")
    table.add_column("Result", overflow="fold")
    for check, fields in report.items():
        details = "\n".join(f"{key.replace('_', ' ')}  {value}" for key, value in fields.items())
        table.add_row(check.replace("_", " "), redact_secrets(details))
    console.print(table)


def main(argv: list[str] | None = None) -> int:
    """Dispatch the CLI and redact errors before writing to stderr."""
    parser = build_parser()
    args = sys.argv[1:] if argv is None else argv
    try:
        if any(arg == "--api-key" or arg.startswith("--api-key=") for arg in args):
            parser.error("--api-key is unsupported. Set SUBJA_OPENAI_API_KEY or OPENAI_API_KEY.")
        options = vars(parser.parse_args(args))
        command = options.pop("command")
        verbose = options.pop("verbose")
        if command == "run" and not (options["input_path"] or options["from_srt"]):
            parser.error("run requires an input video or --from-srt FILE.")
    except SystemExit as exc:
        return int(exc.code)

    console = Console(markup=False, highlight=False, soft_wrap=True)
    error_console = Console(stderr=True, markup=False, highlight=False, soft_wrap=True)
    try:
        if command in ("run", "render"):
            if command == "run":
                if error_console.is_terminal and not verbose:
                    with error_console.status("Preparing subtitles…") as status:
                        result = pipeline.run_pipeline(**options, progress=status.update)
                else:
                    result = pipeline.run_pipeline(**options, progress=error_console.print if verbose else None)
            else:
                result = pipeline.render_pipeline(**options)
            for path in result.outputs.values():
                console.print(redact_secrets(str(path)))
            if result.burned_video:
                console.print(redact_secrets(str(result.burned_video)))
            if verbose and result.reused_layers:
                error_console.print(f"Cache reused  {', '.join(result.reused_layers)}")
        elif command == "burn":
            burned = pipeline.burn_pipeline(**options)
            console.print(redact_secrets(str(burned)))
        elif command == "doctor":
            json_output = options.pop("json")
            report = pipeline.run_doctor(**options)
            if json_output:
                print(dumps_strict_json(report, indent=2))
            else:
                _show_doctor(console, report)
        elif command == "web":
            root = (options["root"] or Path.cwd()).resolve()
            if not root.is_dir():
                raise pipeline.PipelineError(f"Web root must be an existing directory: {root}")
            try:
                if any(importlib.util.find_spec(name) is None for name in ("fastapi", "uvicorn")):
                    raise ImportError
                server = importlib.import_module("subja.web.server")
            except ImportError:
                error_console.print(redact_secrets(
                    'Web UI is unavailable. Use a release that includes the web server and install '
                    'the web extra with uv sync --extra web or uv tool install ".[web]".'
                ))
                return 1
            port = options["port"]
            server.run_web_server(host=options["host"], port=8765 if port is None else port,
                                  root=root, open_browser=not options["no_open"], auto_port=port is None)
        else:
            def confirm(paths: list[Path]) -> bool:
                if not sys.stdin.isatty():
                    return False
                for path in paths:
                    console.print(redact_secrets(str(path)))
                try:
                    answer = console.input("Remove these paths and their downstream cache? [y/N] ")
                    return answer.strip().lower() in ("y", "yes")
                except EOFError:
                    return False

            paths = pipeline.clean_work_dir(**options, confirm=confirm)
            if paths:
                verb = "Would remove" if options["dry_run"] else "Removed"
                for path in paths:
                    console.print(redact_secrets(f"{verb}  {path}"))
            else:
                console.print("No matching cache paths.")
    except KeyboardInterrupt:
        error_console.print("Interrupted.")
        return 130
    except Exception as exc:
        error_console.print(redact_secrets(f"Error  {exc}"))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
