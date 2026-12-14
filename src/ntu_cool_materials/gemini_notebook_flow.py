"""Interactive course selection and guided Gemini Notebook API import."""
from __future__ import annotations

from pathlib import Path

from . import console
from .console import choose
from .i18n import t
from .gemini_notebook_models import GeminiNotebookError


def guided_import(course_dir: Path, *, notebook_url: str | None = None,
                  include_media: bool = True, max_sources: int | None = None,
                  storage_path: Path | None = None, show_skipped: bool = False, drive=None) -> int:
    if not console.stdin_is_interactive():
        raise GeminiNotebookError(t("互動引導需要終端機。自動化請傳入 --course-dir 與明確參數；預覽可加 --dry-run。",
                                    "The guided import needs a terminal. For automation pass --course-dir and explicit options; add --dry-run to preview."))
    from .gemini_notebook_api import run_api_import
    run_api_import(course_dir, include_media=include_media, max_sources=max_sources,
                   notebook_url=notebook_url, storage_path=storage_path, interactive=True,
                   show_skipped=show_skipped, drive=drive)
    return 0


def resolve_course_folder(output_root: Path, course_id: str) -> Path:
    """Select an exact downloaded course ID without prompting or guessing a term."""
    if not course_id.isascii() or not course_id.isdecimal():
        raise GeminiNotebookError(t("課程 ID 必須是數字。", "The course ID must be a number."))
    matches = [p for p in output_root.iterdir()
               if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
               and p.name.endswith(f"({course_id})")] if output_root.is_dir() else []
    if len(matches) != 1:
        raise GeminiNotebookError(t(
            f"課程 {course_id} 找到 {len(matches)} 個資料夾；請先下載，或用 --course-dir 指定確切路徑。",
            f"Found {len(matches)} folders for course {course_id}; download it first, or pass the exact path with --course-dir."))
    return matches[0]


def select_course_folder(output_root: Path) -> Path | None:
    """Only inspect the configured materials root; never scan the user's home."""
    if not console.stdin_is_interactive():
        raise GeminiNotebookError(t("非互動模式請提供 --course-dir。", "Pass --course-dir when not running interactively."))
    folders = sorted((p for p in output_root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                     key=lambda p: p.name) if output_root.is_dir() else []
    print(t("\n選擇已下載的課程：", "\nPick a downloaded course:"))
    for index, folder in enumerate(folders, 1):
        print(f"{index}) {folder.name}")
    print(t("p) 輸入其他課程資料夾路徑\nq) 返回", "p) Enter another course folder path\nq) Back"))
    answer = choose(t("選擇：", "Choice: "), {str(i) for i in range(1, len(folders) + 1)} | {"p"}, "q")
    if answer == "q":
        return None
    if answer != "p":
        return folders[int(answer) - 1]
    try:
        raw = input(t("課程資料夾完整路徑（q 取消）：", "Full course folder path (q to cancel): ")).strip().strip('"')
    except (EOFError, KeyboardInterrupt):
        return None
    return None if not raw or raw.lower() == "q" else Path(raw).expanduser()
