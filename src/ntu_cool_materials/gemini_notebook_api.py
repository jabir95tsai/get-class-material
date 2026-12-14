"""Gemini Notebook API transport for the existing locked, resumable import planner.

Uses the optional unofficial notebooklm-py package. Login runs through
notebooklm-py's own `notebooklm login`; this module never extracts browser cookies.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .gemini_notebook import import_plan
from .gemini_notebook_journal import STATE_NAME, read_state
from .gemini_notebook_models import (
    ANNOUNCEMENT_PATHS, GeminiNotebookError, ImportPlan, ImportResult, Source, is_announcement_title, strip_legacy_hash,
    upload_title_matches, validate_notebook_url,
)
from .gemini_notebook_plan import build_import_plan
from . import console
from .i18n import t
from .session_paths import secrets_dir
from .spreadsheet_convert import SPREADSHEET_TYPES, convert_spreadsheets


def _announcement_content(markdown: bytes) -> list[tuple]:
    from markdown_it import MarkdownIt

    # The download can be regenerated from rendered Markdown with different block formatting.
    content = []
    for block in MarkdownIt().parse(markdown.decode("utf-8-sig")):
        if block.type in {"fence", "code_block", "html_block"}:
            content.append((block.type, block.info, block.content))
        for inline in block.children or ():
            if inline.type == "text":
                content.extend(("text", word) for word in inline.content.split())
            elif inline.type == "link_open":
                content.append(("link", inline.attrGet("href"), inline.attrGet("title")))
            elif inline.type == "image":
                content.append(("image", inline.attrGet("src"), inline.attrGet("title"), inline.content))
            elif inline.type in {"code_inline", "html_inline", "link_close"}:
                content.append((inline.type, inline.content))
    return content


def api_available() -> bool:
    """Whether the optional notebooklm-py package is installed in this Python."""
    return importlib.util.find_spec("notebooklm") is not None


def install_hint() -> str:
    """How to enable Gemini Notebook import for the Python that is running now."""
    lines = [f'  "{sys.executable}" -m pip install "get-class-material[gemini-notebook]"',
             "  python -m ntu_cool_materials.gemini_notebook_login"]
    return "\n".join(lines)


def _api_home() -> Path:
    """Default API login home under the shared secrets location."""
    return secrets_dir().resolve() / "notebooklm-api"


def trigger_interactive_login(storage_path: Path | None = None, *, fresh: bool = False) -> bool:
    """Launch a browser window for Google Gemini Notebook login and wait for completion.

    ``fresh`` deletes the cached browser profile first, forcing a real Google sign-in.
    """
    if fresh:
        print(t("Gemini Notebook：瀏覽器內的 Google 工作階段已失效，改用全新的瀏覽器設定檔重新登入...",
                "Gemini Notebook: the browser's Google session is stale; signing in again with a clean browser profile..."))
    else:
        print(t("Gemini Notebook：Google 登入未就緒或已過期，正在開啟瀏覽器登入視窗...",
                "Gemini Notebook: Google login missing or expired; opening a browser login window..."))
    print(t("請在開啟的視窗中完成 Google 登入；登入完成後視窗會自動關閉並繼續匯入。",
            "Finish the Google login in that window; it closes by itself and the import continues."))

    login_cmd = [sys.executable, "-m", "ntu_cool_materials.gemini_notebook_login", *(["--fresh"] if fresh else [])]
    cmd = login_cmd.copy()
    # Prefer branded Chrome for Google login on Windows and on Macs with the
    # Chrome app installed. Windows can retry with Edge if the command fails.
    if os.name == "nt" or (sys.platform == "darwin" and Path("/Applications/Google Chrome.app").exists()):
        cmd.extend(["--browser", "chrome"])
    cmd.extend(["--browser-timeout", "300"])

    env = dict(os.environ)
    package_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (package_root, env.get("PYTHONPATH"))))
    if storage_path:
        cmd.extend(["--storage", str(storage_path)])
    elif not any(name in env for name in ("NOTEBOOKLM_HOME", "NOTEBOOKLM_PROFILE", "NOTEBOOKLM_AUTH_JSON")):
        env["NOTEBOOKLM_HOME"] = str(_api_home())

    try:
        res = subprocess.run(cmd, env=env)
        if res.returncode != 0 and os.name == "nt":
            fallback_cmd = [*login_cmd, "--browser", "msedge", "--browser-timeout", "300"]
            if storage_path:
                fallback_cmd.extend(["--storage", str(storage_path)])
            res = subprocess.run(fallback_cmd, env=env)
        return res.returncode == 0
    except Exception:
        return False



def remember_api_storage(storage_path: Path) -> None:
    """Record only a file location, never copy authentication data."""
    config = Path.home() / ".ntu-cool-gcm" / "notebooklm-storage.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"storage_path": str(storage_path.resolve())}), encoding="utf-8")


def resolve_api_storage(storage_path: Path | None = None) -> Path | None:
    """Reuse saved local login without overriding explicit SDK account settings."""
    if storage_path is not None:
        return storage_path
    if any(os.environ.get(name) for name in (
        "NOTEBOOKLM_HOME", "NOTEBOOKLM_PROFILE", "NOTEBOOKLM_AUTH_JSON",
    )):
        return None
    config = Path.home() / ".ntu-cool-gcm" / "notebooklm-storage.json"
    try:
        saved = json.loads(config.read_text(encoding="utf-8"))["storage_path"]
        if isinstance(saved, str):
            candidate = Path(saved)
            if candidate.is_absolute() and candidate.is_file():
                return candidate
    except (OSError, ValueError, KeyError, TypeError):
        pass
    candidate = _api_home() / "profiles" / "default" / "storage_state.json"
    if candidate.is_file():
        return candidate
    return None  # Let the SDK use its normal saved profile.


def _quiet_library_logs():
    """Library log lines may contain authentication URLs; silence them while connected."""
    levels = {}
    for name in ("notebooklm", "httpx", "httpcore"):
        logger = logging.getLogger(name)
        levels[name] = logger.level
        logger.setLevel(logging.CRITICAL)
    return levels


def _restore_library_logs(levels) -> None:
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def _login_storage() -> Path | None:
    storage = resolve_api_storage()
    if storage is None and not any(os.environ.get(name) for name in (
            "NOTEBOOKLM_HOME", "NOTEBOOKLM_PROFILE", "NOTEBOOKLM_AUTH_JSON")):
        storage = _api_home() / "profiles" / "default" / "storage_state.json"  # where our login writes
    return storage


def gemini_account_email(storage_path: Path | None = None) -> str | None:
    """The Google account Gemini Notebook is signed in to; None when unknown."""
    if not api_available():
        return None

    async def read() -> str | None:
        async with api_client_context(storage_path) as client:
            return await client.get_account_email()

    levels = _quiet_library_logs()
    try:
        return asyncio.run(read())
    except Exception:
        return None
    finally:
        _restore_library_logs(levels)


def shared_google_login() -> tuple[Path | None, str | None]:
    """Gemini Notebook's signed-in browser profile and account, for a one-click Drive consent.

    Signs in to Gemini Notebook first when it is installed but not signed in yet, so one
    Google sign-in serves both. (None, None) when Gemini Notebook isn't installed.
    """
    if not api_available():
        return None, None
    from notebooklm.paths import get_browser_profile_dir

    def profile() -> Path:
        storage = _login_storage()
        return get_browser_profile_dir(storage_path=storage) if storage else get_browser_profile_dir()

    if not profile().is_dir() and console.stdin_is_interactive():
        print(t("先登入 Google（Gemini Notebook 和雲端硬碟共用這次登入）。",
                "Sign in to Google first (Gemini Notebook and Google Drive share this sign-in)."))
        trigger_interactive_login()
    found = profile()
    return (found if found.is_dir() else None), gemini_account_email()


def api_client_context(storage_path: Path | None = None):
    try:
        from notebooklm import NotebookLMClient
        from notebooklm.options import ClientConfig, RetryOptions, WebBackendConfig
    except ImportError:
        raise GeminiNotebookError(t("尚未安裝 Gemini Notebook 匯入套件 notebooklm-py。請執行：\n",
                                    "The Gemini Notebook import package notebooklm-py isn't installed. Run:\n") + install_hint()) from None
    # Mutations with an uncertain response must not be silently replayed.
    config = ClientConfig(backend=WebBackendConfig(), retry=RetryOptions(
        rate_limit_max_retries=0, server_error_max_retries=0))
    storage_path = resolve_api_storage(storage_path)
    return NotebookLMClient.from_storage(
        path=str(storage_path) if storage_path else None, config=config)


def _workbook_export(source: Source) -> bytes | None:
    """Reproduce Gemini Notebook's Markdown export of our generated workbook tables."""
    raw = source.path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != source.digest:
        return None
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    if len(lines) < 4 or lines[:2] != ["# " + source.path.stem, ""] or not lines[2].startswith("## "):
        return None
    rendered = ["##" + lines[0]]
    for line in lines[2:]:
        if line.startswith("## "):
            line = "##" + line
        elif re.fullmatch(r"\|(?: --- \|)+", line):
            line = line.replace("---", "------")
        elif line.startswith("|") and line.endswith("|"):
            line = re.sub(r"\\([*_])", r"\1", line)
        elif line:
            return None
        rendered.append(line)
    return ("\n".join(rendered) + "\n\n").encode("utf-8")


class GeminiNotebookAPIAdapter:
    def __init__(self, expected_titles: set[str], *, storage_path: Path | None = None,
                 interactive: bool = False, explicit_url: bool = False, context_factory=None):
        self.expected_titles = expected_titles
        self.storage_path = storage_path
        self.interactive = interactive
        self.explicit_url = explicit_url
        self.context_factory = context_factory or api_client_context

        self.notebook_id = None
        self._original_urls = {}
        self.runner = None
        self.read_only = False
        self.failed_titles: set[str] = set()

    def __enter__(self):
        self._log_levels = {}
        if self._connect():
            return self
        # Interactive Google login, then a clean retry. A cached browser profile can hold a
        # half-dead Google session (SID without __Secure-1PSIDTS) that the window re-captures
        # without asking to sign in, so a failed check is retried once with a fresh profile.
        logged_in = False
        if console.stdin_is_interactive() and self.context_factory is api_client_context:
            for fresh in (False, True):
                if not trigger_interactive_login(resolve_api_storage(self.storage_path), fresh=fresh):
                    break
                logged_in = True
                print(t("Gemini Notebook：瀏覽器已關閉，正在驗證 API 登入…",
                        "Gemini Notebook: browser closed; verifying API sign-in…"), flush=True)
                if self._connect():
                    print(t("Gemini Notebook：API 登入已驗證；繼續執行匯入。",
                            "Gemini Notebook: API sign-in verified; continuing the import."))
                    return self
        if logged_in:
            raise GeminiNotebookError(t(
                "瀏覽器結束登入流程，但 Gemini Notebook API 仍無法驗證登入。請重新登入後再試。",
                "The browser finished its login flow, but Gemini Notebook could not verify API sign-in. Sign in again and retry.",
            )) from None
        raise GeminiNotebookError(t("API 登入未就緒或已過期；請先執行 python -m ntu_cool_materials.gemini_notebook_login，再重新匯入。",
                                    "Gemini Notebook login missing or expired; run python -m ntu_cool_materials.gemini_notebook_login, then import again.")) from None

    def _connect(self) -> bool:
        """Return False for SDK connection errors. Propagate cancellation and GeminiNotebookError."""
        self.runner = asyncio.Runner()
        # Library errors may contain authentication URLs; only our own messages escape.
        for name, level in _quiet_library_logs().items():
            self._log_levels.setdefault(name, level)
        try:
            self.context = self.context_factory(self.storage_path)
            self.client = self.runner.run(self.context.__aenter__())
        except BaseException as error:
            self._close()
            if isinstance(error, (KeyboardInterrupt, SystemExit, GeminiNotebookError)):
                raise
            return False
        if self.context_factory is api_client_context and self.storage_path is None:
            saved = resolve_api_storage()
            if saved is not None:
                try:
                    remember_api_storage(saved)
                except OSError:
                    pass  # A read-only home must not prevent importing.
        return True


    def _close(self):
        if self.runner:
            self.runner.close()
        _restore_library_logs(self._log_levels)

    def __exit__(self, kind, value, traceback):
        try:
            self.runner.run(self.context.__aexit__(kind, value, traceback))
        except Exception:
            if kind is None:
                raise GeminiNotebookError(t("API 連線關閉未完成；請重新執行以核對紀錄，勿直接重送檔案。",
                                            "The API connection didn't close cleanly; run again to reconcile the record instead of re-sending files.")) from None
        finally:
            self._close()

    def call(self, operation):
        try:
            return self.runner.run(operation)
        except Exception:
            raise GeminiNotebookError(t("Gemini Notebook API 操作未完成；請檢查登入、網路與來源狀態。未確認的上傳不會自動重送。",
                                        "A Gemini Notebook API call didn't complete; check login, network and source status. Unconfirmed uploads are never re-sent automatically.")) from None

    def open_notebook(self, url: str | None, title: str) -> str:
        if self.read_only and not url:
            raise GeminiNotebookError(t("唯讀核對需要已有筆記本網址或課程對應紀錄。",
                                        "A read-only check needs a notebook URL or a saved course mapping."))
        owned = [n for n in self.call(self.client.notebooks.list()) if n.is_owner]
        chosen = None
        if url and self.explicit_url:
            target_id = validate_notebook_url(url).rsplit("/", 1)[-1]
            chosen = next((n for n in owned if n.id == target_id), None)
            if chosen is None:
                raise GeminiNotebookError(t("指定筆記本不在目前帳號的「我的筆記本」中；已停止，請確認登入帳號及網址。",
                                            "That notebook isn't among this account's own notebooks; stopped. Check the signed-in account and the URL."))
        elif self.interactive and owned:
            print(t("\n選擇 Gemini Notebook 匯入目標：", "\nPick the Gemini Notebook target:"))
            previous_id = validate_notebook_url(url).rsplit("/", 1)[-1] if url else None
            previous = next((n for n in owned if n.id == previous_id), None)
            print(t(f"1) [新增] 建立新的課程筆記本（名稱：{title}）", f"1) [new] Create a course notebook (name: {title})"))
            if previous:
                print(t(f"2) ★ 匯入上次的筆記本：{previous.title}", f"2) ★ Last import: {previous.title}"))
            print(t("3) 其他筆記本…", "3) Other notebook…"))
            choices = {"1", "2", "3"} if previous else {"1", "3"}
            default_choice = "2" if previous else "1"
            answer = console.choose(t(f"請選擇 [{'/'.join(sorted(choices))}，預設 {default_choice}]（q 取消）：",
                                      f"Choose [{'/'.join(sorted(choices))}, default {default_choice}] (q to cancel): "),
                                    choices, default_choice)
            if answer == "2":
                chosen = previous
            elif answer == "3":
                for i, notebook in enumerate(owned, 1):
                    print(f"{i}) {notebook.title}")
                answer = console.choose(t(f"請選擇筆記本 [1-{len(owned)}]（q 取消）：",
                                          f"Choose a notebook [1-{len(owned)}] (q to cancel): "),
                                        {str(i) for i in range(1, len(owned) + 1)}, "")
                if answer != "q":
                    chosen = owned[int(answer) - 1]
            if answer == "q":
                raise GeminiNotebookError(t("已取消匯入。", "Import cancelled."))
            target = chosen.title if chosen else title
            print(t(f"已選定匯入目標：{target}（{'已有筆記本' if chosen else '建立新筆記本'}）",
                    f"Import target: {target} ({'existing notebook' if chosen else 'new notebook'})"))
        elif url:
            target_id = validate_notebook_url(url).rsplit("/", 1)[-1]
            chosen = next((n for n in owned if n.id == target_id), None)
            if chosen is None:
                # Here the URL came from the course's saved mapping, not the user.
                raise GeminiNotebookError(t("這門課先前匯入的筆記本不在目前帳號的「我的筆記本」中（可能已刪除或換了帳號）；"
                                            "已停止。請用 --guide 重新選擇，或以 --gemini-notebook-url 指定筆記本。",
                                            "The notebook this course was imported into isn't among this account's own "
                                            "notebooks (deleted, or a different account); stopped. Re-pick with --guide, "
                                            "or name one with --gemini-notebook-url."))
        if chosen is None:
            if self.read_only:
                raise GeminiNotebookError(t("唯讀核對不會建立筆記本。", "A read-only check never creates notebooks."))
            chosen = self.call(self.client.notebooks.create(title))
        if not chosen.id:
            raise GeminiNotebookError(t("API 沒有回傳筆記本 ID，已停止。", "The API returned no notebook ID; stopped."))
        self.notebook_id = chosen.id
        # Keep the old hostname when supplied so existing journals stay in one record.
        return validate_notebook_url(url if (chosen and url and validate_notebook_url(url).rsplit("/", 1)[-1] == chosen.id) else f"https://notebook.google.com/notebook/{chosen.id}")


    def _sources(self):
        return self.call(self.client.sources.list(self.notebook_id, strict=True))

    def ready_sources(self) -> dict[str, str]:
        from notebooklm.types import SourceStatus
        rows = self._sources()
        if not self.read_only and hasattr(self.client.sources, "rename"):
            renamed_any = False
            for s in rows:
                if s.title and s.title not in self.expected_titles:
                    clean = strip_legacy_hash(s.title)
                    if clean in ("announcements - announcements.md", "announcements.md", "announcements - announcements") and "announcements" in self.expected_titles:
                        clean = "announcements"
                    if clean in self.expected_titles and not any(other.title == clean for other in rows):
                        try:
                            self.call(self.client.sources.rename(self.notebook_id, s.id, clean))
                            s.title = clean
                            renamed_any = True
                            print(t(f"  ✎ 自動更新來源名稱：{clean}", f"  ✎ renamed source: {clean}"))
                        except Exception:
                            pass
            if renamed_any:
                rows = self._sources()
        busy = (SourceStatus.PREPARING, SourceStatus.PROCESSING)
        live = (*busy, SourceStatus.READY)
        expected = [s for s in rows if s.title in self.expected_titles]
        # Failed sources are reported and skipped below; they may share a name with a later re-upload.
        ordinary = [s for s in expected if s.status in live and not is_announcement_title(s.title)]
        if len({s.title for s in ordinary}) != len(ordinary):
            raise GeminiNotebookError(t("筆記本有重複的教材檔名，請先核對來源；不會再上傳。",
                                        "The notebook has duplicate source names; check them first. Nothing more will be uploaded."))
        for source in expected:
            if source.status in busy:
                self.call(self.client.sources.wait_until_ready(self.notebook_id, source.id, timeout=180))
        rows = self._sources()
        if any(s.title in self.expected_titles and s.status in busy for s in rows):
            raise GeminiNotebookError(t("教材處理狀態尚未確認完成；已停止，不會重送。",
                                        "Source processing isn't confirmed complete; stopped without re-sending."))
        self.failed_titles = {s.title for s in rows if s.title and s.status != SourceStatus.READY}
        for s in rows:
            if s.title in self.expected_titles and s.status != SourceStatus.READY:
                print(t(f"  ⚠ 略過處理失敗的來源：{s.title}（在 Gemini Notebook 刪除它後重新執行即可重傳）",
                        f"  ⚠ Skipping failed source: {s.title} (delete it in Gemini Notebook, then run again to retry)"))
        ready = {s.id: s.title for s in rows if s.id and s.title and s.status == SourceStatus.READY}
        self._original_urls = {s.id: getattr(s, "download_url", None) for s in rows if s.id in ready}
        return ready

    def check_pending(self, source: Source, title: str, source_id: str | None) -> tuple[bool, str | None]:
        """Return whether a candidate exists and the ID when its upload can be verified."""
        from notebooklm.types import SourceStatus

        candidates = [row for row in self._sources()
                      if (source_id and row.id == source_id)
                      or upload_title_matches(title.casefold(), (row.title or "").casefold())]
        if len(candidates) != 1:
            return bool(candidates), None
        candidate = candidates[0]
        if not candidate.id or not upload_title_matches(title, candidate.title) or candidate.status != SourceStatus.READY:
            return True, None
        if source_id:
            return True, source_id if candidate.id == source_id else None
        self._original_urls[candidate.id] = getattr(candidate, "download_url", None)
        return True, candidate.id if self.matches_original(candidate.id, source) else None

    def matches_original(self, source_id: str, source: Source) -> bool:
        """Verify the downloaded original or the full contents of a rendered announcement."""
        url = self._original_urls.get(source_id)
        if not url:
            return False
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc, parts.path) != ("https", "contribution.usercontent.google.com", "/download"):
            return False
        import httpx

        expected_size = source.path.stat().st_size
        signatures = {(expected_size, source.content_digest or source.digest)}
        if source.path.name.lower().endswith((".xlsx.md", ".xls.md")):
            exported = _workbook_export(source)
            if exported is not None:
                signatures.add((len(exported), hashlib.sha256(exported).hexdigest()))
        max_size = max(length for length, _ in signatures)
        announcement = source.relative_path in ANNOUNCEMENT_PATHS
        downloaded = bytearray()
        if announcement:
            max_size = max_size * 2 + 4096
        digest = hashlib.sha256()
        try:
            with httpx.Client(cookies=self.client.auth.cookie_jar, follow_redirects=False) as http:
                with http.stream("GET", url) as response:
                    if response.status_code != 200:
                        return False
                    size = 0
                    for chunk in response.iter_bytes(65536):
                        size += len(chunk)
                        if size > max_size:
                            return False
                        digest.update(chunk)
                        if announcement:
                            downloaded.extend(chunk)
        except httpx.HTTPError:
            return False
        if (size, digest.hexdigest()) in signatures:
            return True
        if not announcement:
            return False
        try:
            local = source.path.read_bytes()
            if (len(local), hashlib.sha256(local).hexdigest()) not in signatures:
                return False
            expected = _announcement_content(local)
            return bool(expected) and expected == _announcement_content(bytes(downloaded))
        except (ImportError, OSError, UnicodeError):
            return False

    def account_email(self) -> str | None:
        try:
            return self.call(self.client.get_account_email())
        except GeminiNotebookError:
            return None

    def account_source_limit(self) -> int:
        try:
            limit = self.call(self.client.settings.get_account_limits()).source_limit
        except GeminiNotebookError:
            limit = None
        if type(limit) is int and limit > 0:
            return limit
        print(t("無法偵測 Gemini Notebook 來源上限，暫用 50。",
                "Couldn't detect the Gemini Notebook source limit. Using 50."))
        return 50

    def source_count(self) -> int:
        return len(self._sources())

    def delete_sources(self, source_ids: set[str], *, keep_source_id: str) -> None:
        if self.read_only:
            raise GeminiNotebookError(t("唯讀核對不會刪除來源。", "A read-only check never deletes sources."))
        if not source_ids:
            return
        from notebooklm.types import SourceStatus
        rows = self._sources()
        if not any(source.id == keep_source_id and source.status == SourceStatus.READY for source in rows):
            raise GeminiNotebookError(t("新版公告尚未就緒，已保留舊公告。",
                                        "The new announcement source is not ready; old sources were retained."))
        for source in rows:
            if source.id in source_ids and source.id != keep_source_id:
                self.call(self.client.sources.delete(self.notebook_id, source.id))
        if any(source.id in source_ids for source in self._sources()):
            raise GeminiNotebookError(t("新版公告已就緒，但舊公告尚未確認刪除；可重新執行核對。",
                                        "New announcements are ready, but removal of old sources wasn't confirmed. Run again to reconcile."))

    def restore_source_title(self, source_id: str, title: str) -> bool:
        if self.read_only:
            raise GeminiNotebookError("Cannot rename a source during a read-only check")
        if any(upload_title_matches(title, row.title) and row.id != source_id for row in self._sources()):
            return False
        self.call(self.client.sources.rename(self.notebook_id, source_id, title))
        if not any(row.id == source_id and row.title == title for row in self._sources()):
            raise GeminiNotebookError(t("新版來源已就緒，但無法確認重新命名；請重試。",
                                        "The new source is ready, but its rename could not be confirmed. Retry the import."))
        return True

    def upload(self, path: Path, title: str, *, on_created) -> None:
        self._add(lambda: self.client.sources.add_file(self.notebook_id, path, title=title), title, on_created)

    def add_drive(self, file_id: str, title: str, *, on_created) -> None:
        self._add(lambda: self.client.sources.add_drive(self.notebook_id, file_id, title, mime_type="application/pdf"),
                  title, on_created)

    def refresh(self, source_id: str) -> None:
        if self.read_only:
            raise GeminiNotebookError(t("唯讀核對不會更新來源。", "A read-only check never refreshes sources."))
        self.call(self.client.sources.refresh(self.notebook_id, source_id))
        self.call(self.client.sources.wait_until_ready(self.notebook_id, source_id, timeout=180))

    def _add(self, operation, title: str, on_created) -> None:
        if self.read_only:
            raise GeminiNotebookError(t("唯讀核對不會上傳檔案。", "A read-only check never uploads files."))
        from notebooklm.types import SourceStatus
        source = self.call(operation())
        if not source.id:
            raise GeminiNotebookError(t("上傳未回傳來源 ID。", "The upload returned no source ID."))
        on_created(source.id)
        self.call(self.client.sources.wait_until_ready(self.notebook_id, source.id, timeout=180))
        rows = self._sources()
        matches = [s for s in rows if s.id == source.id and upload_title_matches(title, s.title)
                   and s.status == SourceStatus.READY]
        if len(matches) != 1:
            raise GeminiNotebookError(t("API 上傳後未能確認相同來源 ID、檔名與完成狀態。",
                                        "After uploading, the API couldn't confirm the same source ID, name and ready status."))


def _check_same_account(plan: ImportPlan, drive, adapter) -> None:
    """PDF links need Gemini Notebook to read the Drive file, so both must be one Google account."""
    drive_email, gemini_email = drive.account_email(), adapter.account_email()
    if drive_email and gemini_email and drive_email.casefold() != gemini_email.casefold():
        plan.drive_links = False
        print(t(f"⚠ Google 雲端硬碟（{drive_email}）和 Gemini Notebook（{gemini_email}）是不同帳號；"
                "PDF 改為上傳，老師更新後不會在 Gemini Notebook 原地更新。",
                f"⚠ Google Drive ({drive_email}) and Gemini Notebook ({gemini_email}) use different accounts; "
                "PDFs are uploaded instead, so teacher updates won't refresh them in place."))


def drive_plan_options(course_dir: Path, drive) -> dict:
    """Plan from a course's Google Drive copy (a DriveCourse): cloud-only files and PDF links."""
    if drive is None:
        return {}
    def fetch(relative: str) -> None:
        try:
            drive.fetch(relative, course_dir / relative)
        except Exception:
            # Library errors may carry request URLs; stop the import with our own message.
            raise GeminiNotebookError(t(f"無法從 Google 雲端硬碟下載 {relative}，請重試。",
                                        f"Couldn't download {relative} from Google Drive; try again.")) from None

    return {"remote": drive.index(), "fetch": fetch}


def run_api_import(course_dir: Path, *, notebook_url: str | None = None,
                   include_media: bool = True, max_sources: int | None = None,
                   dry_run: bool = False, storage_path: Path | None = None,
                   interactive: bool = False, verify_only: bool = False,
                   show_skipped: bool = False,
                   plan: ImportPlan | None = None, drive=None) -> ImportResult:
    """Import or inspect course sources, reusing a supplied plan when available.

    Preview lists metadata only. Verification reads existing sources without
    conversion. A real import prepares bytes after the target has been chosen.
    """
    if max_sources is not None and max_sources < 1:
        raise GeminiNotebookError(t("來源上限必須大於零。", "The source limit must be greater than zero."))
    if notebook_url:
        notebook_url = validate_notebook_url(notebook_url)
    deferred = plan is None and not (dry_run or verify_only)
    options = drive_plan_options(course_dir, drive) if plan is None else {}
    if plan is None:
        plan = build_import_plan(course_dir, include_media=include_media, preview=not verify_only,
                                 verify_only=verify_only, **options)
    print(t(f"Gemini Notebook API：{len(plan.sources)} 個候選來源。",
            f"Gemini Notebook API: {len(plan.sources)} candidate source(s)."))
    if not deferred or not plan.sources:
        plan.print_skipped(show_details=show_skipped)
    if dry_run:
        for source in plan.sources:
            print(t(f"  候選 {source.relative_path}", f"  candidate {source.relative_path}"))
        print(t("預覽完成，未下載教材、轉檔或上傳。實際來源數依去重與分段結果而定。", "Preview only. No materials downloaded, converted or uploaded. Counts may change after deduplication and splitting."))
        return ImportResult()
    if not plan.sources:
        return ImportResult()
    saved_titles: set[str] = set()
    state_file = plan.root / STATE_NAME
    if state_file.is_file():
        try:
            stored = read_state(state_file)
            for nb in stored.get("notebooks", {}).values():
                for item in nb.get("sources", {}).values():
                    if item.get("title"):
                        saved_titles.add(item["title"])
        except Exception:
            pass
    print(t("Gemini Notebook：正在連線並確認登入狀態…",
            "Gemini Notebook: connecting and checking sign-in…"), flush=True)
    expected_titles = saved_titles | {s.title for s in plan.sources}
    with GeminiNotebookAPIAdapter(expected_titles, storage_path=storage_path,
                                  interactive=interactive, explicit_url=bool(notebook_url)) as adapter:
        if verify_only:
            adapter.read_only = True
            state = read_state(plan.root / STATE_NAME)
            url = adapter.open_notebook(notebook_url or state.get("default_url"), plan.root.name)
            ready = adapter.ready_sources()
            records = state["notebooks"].get(url, {}).get("sources", {})
            missing = []
            for source in plan.sources:
                entry = records.get(source.digest, {})
                remote_title = ready.get(entry.get("source_id"))
                if entry.get("status") == "silent":
                    continue
                if remote_title is None or (entry.get("status") == "pending"
                                            and not upload_title_matches(entry["title"], remote_title)):
                    missing.append(source)
            complete = sum(records.get(s.digest, {}).get("status") == "complete" for s in plan.sources)
            print(t(f"唯讀核對：遠端已就緒 {len(plan.sources) - len(missing)}，缺少 {len(missing)}；本機完成紀錄 {complete}。",
                    f"Read-only check: {len(plan.sources) - len(missing)} ready remotely, {len(missing)} missing; "
                    f"{complete} complete in the local record."))
            print(t("未建立筆記本、未上傳、未修改匯入紀錄。",
                    "No notebook created, nothing uploaded, import record unchanged."))
            if missing:
                raise GeminiNotebookError(t("部分教材缺少可核對的來源 ID，或遠端來源尚未就緒；未重送。",
                                            "Some materials lack a verifiable source ID or are not ready remotely; nothing re-sent."))
            result = ImportResult(unchanged=len(plan.sources), notebook_url=url)
        else:
            if plan.drive_links and drive is not None and any(s.path.suffix.lower() == ".pdf" for s in plan.sources):
                _check_same_account(plan, drive, adapter)
            if max_sources is None:
                max_sources = adapter.account_source_limit()

            def prepare() -> ImportPlan:
                # Called under the import lock after open_notebook succeeds.
                count = None

                def check_space():
                    nonlocal count
                    if count is None:
                        count = adapter.source_count()
                    if count >= max_sources:
                        raise GeminiNotebookError(t("筆記本已達來源上限，請先騰出空間。",
                                                    "Notebook is full. Free a source slot first."))

                workbooks = [s for s in plan.sources if s.path.suffix.lower() in SPREADSHEET_TYPES]
                if workbooks:
                    check_space()
                    for source in workbooks:
                        if not source.path.exists():
                            options["fetch"](source.relative_path)
                    convert_spreadsheets(course_dir)
                ready_plan = build_import_plan(course_dir, include_media=include_media,
                                               check_space=check_space, **options)
                ready_plan.drive_links = plan.drive_links
                expected_titles.clear()
                expected_titles.update(s.title for s in ready_plan.sources)
                expected_titles.update(saved_titles)
                ready_plan.print_skipped(show_details=show_skipped)
                return ready_plan

            result = import_plan(plan, adapter, notebook_url=notebook_url, max_sources=max_sources,
                                 prepare=prepare if deferred else None)
    print(t(f"Gemini Notebook API：新增 {result.uploaded}，已存在 {result.unchanged}。",
            f"Gemini Notebook API: {result.uploaded} added, {result.unchanged} already there."))
    if result.unverified:
        print(t(f"無法核對的舊紀錄：{result.unverified}。", f"Unverified legacy sources: {result.unverified}."))
    print(t(f"筆記本：{result.notebook_url}", f"Notebook: {result.notebook_url}"))
    if result.skipped:
        raise GeminiNotebookError(t(f"{result.skipped} 份教材未確認上傳，已略過並保留 pending 紀錄；請檢查 Gemini Notebook 後再執行。",
                                    f"{result.skipped} source(s) weren't confirmed and were skipped (pending records kept); "
                                    "check Gemini Notebook, then run again."))
    return result
