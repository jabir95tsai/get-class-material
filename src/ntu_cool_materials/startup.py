"""Lightweight entry points. Keep downloader imports behind the update check."""
from __future__ import annotations

import argparse
import sys

from . import __version__, console, update_check
from .i18n import set_lang, t
from .session_paths import secrets_dir


def _force_utf8_streams() -> None:
    """Reconfigure stdout/stderr to UTF-8 so CJK + box-drawing glyphs don't
    blow up on Windows consoles defaulting to cp1252/cp950.

    Symptom we're fixing: `print("✓ ...")` raises
    `UnicodeEncodeError: 'charmap' codec can't encode character '\\u2713'`
    on Windows when the console codec is anything other than UTF-8. The
    doctor output, status emojis, and CJK course names all hit this.

    `errors="replace"` keeps us safe if the underlying terminal still
    can't render some glyph — at worst the user sees `?` instead of `✓`,
    which is far better than crashing the whole CLI mid-status-update.

    Captured streams and other replacements for stdout or stderr can lack
    reconfigure even on supported Python versions.
    """
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # ValueError: stream not seekable / already detached
            # OSError: pipe closed in unusual launch contexts (Windows service)
            pass


def pick_main(argv: list[str] | None = None) -> int:
    forwarded = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ("--version", "-V") for arg in forwarded):
        print(f"get-class-material {__version__}")
        return 0
    return main(["pick", *forwarded])


def _run_cli(argv: list[str]) -> int:
    from .cli import main as run
    return run(argv)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "pick" not in args or any(arg in ("-h", "--help", "-V", "--version") for arg in args):
        return _run_cli(args)

    # Only recognize the global options needed to locate the command. Leave
    # validation and the original argument list to the full CLI.
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--base-url")
    parser.add_argument("--token")
    parser.add_argument("--token-env")
    parser.add_argument("--lang", default="zh")
    options, rest = parser.parse_known_args(args)
    if rest[:1] != ["pick"]:
        return _run_cli(args)

    _force_utf8_streams()
    console.ensure_ca_bundle()
    set_lang(options.lang)
    offered = None

    def check() -> int | None:
        nonlocal offered
        try:
            latest = update_check.check_for_update(
                __version__, cache_path=secrets_dir() / "update_check.json", interval_sec=0,
            )
        except Exception:
            # A broken cache or an unavailable home directory must not block startup.
            return None
        if not latest or latest == offered:
            return None
        offered = latest
        code = update_check.offer_self_update(latest, args)
        if code is None and not console.stdin_is_interactive():
            hint = console.pip_install_hint("get-class-material")
            print(t(f"有新版本 {latest}，可執行 {hint}", f"Version {latest} available. Run {hint}"))
        return code

    restarted = check()
    if restarted is not None:
        return restarted
    try:
        code = _run_cli(args)
    except Exception:
        restarted = check()
        if restarted is not None:
            return restarted
        raise
    if code == 1:
        restarted = check()
        if restarted is not None:
            return restarted
    return code
