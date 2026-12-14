"""Build local Gemini Notebook import plans and prepare temporary audio tracks and video parts."""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import weakref
from dataclasses import replace
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core.naming import sanitize_component
from .i18n import t
from .gemini_notebook_journal import STATE_NAME, read_state
from .gemini_notebook_models import ANNOUNCEMENT_PATHS, GeminiNotebookError, ImportPlan, Source
from .spinner import spinner
from .spreadsheet_convert import SPREADSHEET_TYPES
from .storage import atomic_write_text, sha256_file


# Original video digest -> each part's digest (one part: its audio track), so uploaded videos aren't redone.
PART_CACHE_NAME = ".notebooklm-video-parts.json"
DOCUMENT_TYPES = {".pdf", ".txt", ".md", ".docx", ".pptx", ".epub"}
MEDIA_TYPES = {".mp3", ".wav", ".m4a", ".mp4", ".aac", ".ogg", ".opus"}
MAX_FILE_BYTES = 200_000_000


def _split_video(path: Path, output: Path, size: int) -> list[Path]:
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0",
         "-show_entries", "stream=codec_name:format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    duration = float(probe.get("format", {}).get("duration", ""))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid video duration")
    codec = (probe.get("streams") or [{}])[0].get("codec_name")

    initial_seconds = duration / math.ceil(size / MAX_FILE_BYTES)
    # VP9 is re-encoded to H.264; keep it so re-splits reproduce the part digests already uploaded.
    for stream_copy in (True, False) if codec != "vp9" else (False,):
        seconds = initial_seconds
        for _ in range(6):
            interval = f"{seconds:.6f}"
            codecs = ["-c", "copy"] if stream_copy else [
                "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac",
                "-force_key_frames", f"expr:gte(t,n_forced*{interval})",
            ]
            try:
                subprocess.run(
                    ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                     "-map", "0:V:0", "-map", "0:a:0?", *codecs,
                     "-f", "segment", "-segment_time", interval, "-reset_timestamps", "1",
                     "-segment_start_number", "1", "part %06d.mp4"],
                    cwd=output, check=True, capture_output=True,
                )
            except subprocess.CalledProcessError:
                if not stream_copy:
                    raise
                for part in output.glob("part *.mp4"):
                    part.unlink()
                break
            parts = sorted(output.glob("part *.mp4"))
            if len(parts) >= 2 and all(0 < part.stat().st_size <= MAX_FILE_BYTES for part in parts):
                return parts
            for part in parts:
                part.unlink()
            seconds /= 2
    raise ValueError("Could not produce video parts within the upload limit")


def _extract_audio(path: Path, output: Path) -> Path | None:
    """The video's first audio track as M4A, or None when ffmpeg can't read one."""
    audio = output / "audio.m4a"
    try:
        codec = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        if not codec:
            return None
        codecs = ["-c:a", "copy"] if codec in ("aac", "mp3") else ["-c:a", "aac", "-b:a", "128k"]
        # Bitexact output lets a later run reproduce the digest of the audio already uploaded.
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0", "-vn", *codecs,
             "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact", audio.name],
            cwd=output, check=True, capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return audio


def _split_into_plan(plan: ImportPlan, path: Path, relative: str, digest: str, *, audio_first: bool = True) -> list[Path]:
    """Prepare a video's uploads in the plan's temporary folder, once per video.

    Gemini Notebook only keeps a video's speech transcript, so its audio track is uploaded instead.
    Returns [] when the original video itself should be uploaded (no readable audio, under the limit).
    ``audio_first=False`` reproduces the video parts an earlier version uploaded.
    """
    if digest in plan._split_videos:
        return plan._split_videos[digest]
    if plan._video_parts is None:
        plan._video_parts = Path(tempfile.mkdtemp(prefix="ntucool-video-parts-"))
        weakref.finalize(plan, shutil.rmtree, plan._video_parts, ignore_errors=True)
    output = Path(tempfile.mkdtemp(dir=plan._video_parts))
    size = path.stat().st_size
    with spinner(t(f"  正在從 {relative} 抽出聲音（{size / 1_000_000:.1f} MB）",
                   f"  Extracting audio from {relative} ({size / 1_000_000:.1f} MB)")):
        audio = _extract_audio(path, output) if audio_first else None
    if audio is not None and audio.stat().st_size <= MAX_FILE_BYTES:
        parts = [audio]
    elif size > MAX_FILE_BYTES:
        if audio is not None:
            audio.unlink()
        with spinner(t(f"  正在分割 {relative}（{size / 1_000_000:.1f} MB）",
                       f"  Splitting {relative} ({size / 1_000_000:.1f} MB)")):
            parts = _split_video(path, output, size)
    else:
        parts = []
    if sha256_file(path) != digest:
        raise ValueError("Video changed during splitting")
    plan._split_videos[digest] = parts
    return parts


def is_silent(path: Path) -> bool:
    """True when a media file's audio never rises above -60 dB; Gemini Notebook fails to process those."""
    if path.suffix.lower() not in MEDIA_TYPES:
        return False
    try:
        probe = subprocess.run(
            ["ffmpeg", "-nostdin", "-i", str(path), "-map", "0:a:0", "-vn", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return False
    # No audio track or an ffmpeg failure is not proof of silence, so upload as before.
    match = re.search(r"max_volume: (-?[\d.]+|-inf) dB", probe.stderr)
    return probe.returncode == 0 and match is not None and float(match.group(1)) <= -60


def _read_part_digests(root: Path) -> dict[str, list[str]]:
    digests = json.loads((root / PART_CACHE_NAME).read_text(encoding="utf-8"))
    if not isinstance(digests, dict):
        raise ValueError("Malformed video part cache")
    return digests


def save_part_digests(plan: ImportPlan) -> None:
    """Remember how each video was split; only real imports call this, so dry runs write nothing."""
    split: dict[str, list[str]] = {}
    for source in plan.sources:  # Parts are listed in order, so list position is the part index.
        if source.content_digest and source.digest.count(":") == 2:
            split.setdefault(source.digest.split(":")[0], []).append(source.content_digest)
    if not split:
        return
    try:
        digests = _read_part_digests(plan.root)
    except (OSError, ValueError):
        digests = {}
    if any(digests.get(key) != value for key, value in split.items()):
        with contextlib.suppress(OSError):  # The cache only saves time; never fail an import on it.
            atomic_write_text(plan.root / PART_CACHE_NAME, json.dumps({**digests, **split}, indent=1))


def _original_relative(source: Source) -> str:
    return source.relative_path.rsplit(" (", 1)[0] if source.digest.count(":") == 2 else source.relative_path


def materialize(plan: ImportPlan, source: Source) -> Source | None:
    """Download and/or split a placeholder now; None if it can't be reproduced byte for byte."""
    try:
        if not source.path.is_file() and plan.fetch is not None:
            plan.fetch(_original_relative(source))
        if source.digest.count(":") == 2:
            return materialize_part(plan, source)
        if sha256_file(source.path) != source.digest:
            return None
    except OSError:
        return None
    return replace(source, placeholder=False)


def materialize_part(plan: ImportPlan, source: Source) -> Source | None:
    """Split a placeholder's video now; None if the part can't be reproduced byte for byte."""
    original_digest, index, _ = source.digest.split(":")
    relative = _original_relative(source)
    try:
        parts = _split_into_plan(plan, source.path, relative, original_digest,
                                 audio_first=source.relative_path.endswith(" (audio)"))
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
    part = parts[int(index) - 1] if int(index) <= len(parts) else None
    if part is None or sha256_file(part) != source.content_digest:
        return None
    return replace(source, path=part, placeholder=False)


def _part_upload(path: Path, relative: str, label: str, digest: str, index: int, count: int,
                 content_digest: str, placeholder: bool = False) -> Source:
    # A single part is the extracted audio; video splits always have at least two parts.
    name, title = ("audio", f"{label}.m4a") if count == 1 else (f"part {index}", f"{label} - part {index}.mp4")
    return Source(path, f"{relative} ({name})", f"{digest}:{index}:{content_digest}", title, content_digest,
                  placeholder=placeholder)


def _walk_order(relative: str) -> tuple[tuple[int, str], ...]:
    """Sort key matching a sorted top-down os.walk: a folder's files come before its subfolders."""
    parts = relative.split("/")
    return (*((1, part) for part in parts[:-1]), (0, parts[-1]))


def build_import_plan(course_dir: Path, *, include_media: bool = True,
                      preview: bool = False, verify_only: bool = False,
                      check_space: Callable[[], None] | None = None,
                      remote: dict[str, dict[str, Any]] | None = None,
                      fetch: Callable[[str], None] | None = None) -> ImportPlan:
    """Scan and hash candidates, preparing temporary audio tracks or parts for MP4s not yet uploaded.

    ``remote`` lists the course's Google Drive copy (course-relative path -> metadata with
    ``id``, ``size`` and ``sha256Checksum``). Files only there become placeholders that
    ``fetch`` downloads when they must be uploaded.
    """
    root = course_dir.expanduser().resolve()
    if not root.is_dir():
        raise GeminiNotebookError(t("教材資料夾不存在；請指定一門課的資料夾。",
                                    "The materials folder doesn't exist; point at one course's folder."))
    print(t(f"Gemini Notebook：正在掃描並準備教材（{root.name}）…",
            f"Gemini Notebook: scanning and preparing materials ({root.name})…"), flush=True)
    plan = ImportPlan(root, fetch=fetch, drive_links=remote is not None)
    remote = remote or {}
    # Read apart: a course that never split a video has no part cache but still has completed uploads.
    try:
        part_digests = _read_part_digests(root)
    except (OSError, ValueError):
        part_digests = {}
    try:
        state = read_state(root / STATE_NAME)
        completed = {key for record in state["notebooks"].values()
                     for key, entry in record["sources"].items() if entry["status"] in ("complete", "silent")}
    except (OSError, ValueError, GeminiNotebookError):
        completed = set()
    allowed = DOCUMENT_TYPES | (MEDIA_TYPES if include_media else set())
    if preview:
        allowed |= SPREADSHEET_TYPES
    seen: set[str] = set()
    used_titles: set[str] = set()
    def fail_scan(exc):
        raise GeminiNotebookError(t("無法讀取教材資料夾，請檢查檔案存取權。",
                                    "Can't read the materials folder; check file permissions.")) from exc

    candidates: dict[str, Path] = {}
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail_scan):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "metadata"
                         and not (Path(directory) / d).is_symlink()
                         and not (getattr((Path(directory) / d).stat(), "st_file_attributes", 0) & 0x400)
                         and (Path(directory) / d).resolve().is_relative_to(root))
        for name in files:
            candidates[(Path(directory) / name).relative_to(root).as_posix()] = Path(directory) / name
    for relative in remote:
        parts = relative.split("/")
        if not any(part.startswith(".") or part == "metadata" for part in parts[:-1]):
            candidates.setdefault(relative, root.joinpath(*parts))

    for relative in sorted(candidates, key=_walk_order):
        path = candidates[relative]
        name = path.name
        local = path.exists() or path.is_symlink()
        cloud = remote.get(relative)
        if name.startswith(".") or relative == "course_overview.md":
            continue
        if local and (path.is_symlink() or not path.resolve().is_relative_to(root)):
            plan.skipped.append((relative, t("連結檔案", "link")))
            continue
        if path.suffix.lower() not in allowed:
            reason = (t("已用 --gemini-notebook-no-media 略過影音檔", "media skipped by --gemini-notebook-no-media")
                      if path.suffix.lower() in MEDIA_TYPES
                      else t("Gemini Notebook 不支援的格式", "format Gemini Notebook doesn't support"))
            plan.skipped.append((relative, reason))
            continue
        size = path.stat().st_size if local else int(cloud["size"])
        video = path.suffix.lower() == ".mp4"
        if not size or (size > MAX_FILE_BYTES and not video):
            reason = t("空檔案", "empty file") if not size else t("超過 200 MB", "over 200 MB")
            plan.skipped.append((relative, reason))
            continue
        if preview:
            # One candidate per original, before deduplication and media splitting.
            if path.suffix.lower() in SPREADSHEET_TYPES and relative + ".md" in candidates:
                sidecar = candidates[relative + ".md"]
                if local and sidecar.is_file() and sidecar.stat().st_mtime >= path.stat().st_mtime:
                    continue
                if not local and relative + ".md" in remote:
                    if remote[relative + ".md"].get("modifiedTime", "") >= cloud.get("modifiedTime", ""):
                        continue
            plan.sources.append(Source(path, relative, "", name, placeholder=True))
            continue
        if not local and not cloud.get("sha256Checksum"):
            if verify_only:
                raise GeminiNotebookError(t(f"缺少雲端校驗碼，無法唯讀核對：{relative}",
                                            f"Cannot verify without a Drive checksum: {relative}"))
            if check_space:
                check_space()
            fetch(relative)  # Drive gave no checksum to plan with
            local = True
        digest = sha256_file(path) if local else cloud["sha256Checksum"]
        # Only bytes Drive holds unchanged can be added by link.
        drive_id = cloud["id"] if cloud and cloud.get("sha256Checksum") == digest else None
        if digest in seen:
            plan.skipped.append((relative, t("內容相同", "duplicate content")))
            continue
        parts = Path(relative).with_suffix("").parts
        if len(parts) >= 2 and parts[-1].casefold() == parts[-2].casefold():
            parts = parts[:-1]
        label = sanitize_component(" - ".join(parts), max_length=90)
        if relative in ANNOUNCEMENT_PATHS or label == "announcements":
            base_title = "announcements"
            suffix = ""
        else:
            base_title = f"{label}{path.suffix.lower()}"
            suffix = path.suffix.lower()
        uploads = [Source(path, relative, digest, base_title, placeholder=not local, drive_id=drive_id)]
        # A video uploaded whole by an earlier version stays as it is.
        if video and digest not in completed:
            cached = part_digests.get(digest)
            # Every part already uploaded: skip ffmpeg and redo it later only if a part must be re-sent.
            if cached and (verify_only or all(f"{digest}:{i}:{c}" in completed for i, c in enumerate(cached, 1))):
                uploads = [_part_upload(path, relative, label, digest, i, len(cached), c, placeholder=True)
                           for i, c in enumerate(cached, 1)]
            elif not verify_only:
                if check_space:
                    check_space()
                try:
                    if not local:
                        fetch(relative)
                        uploads = [replace(uploads[0], placeholder=False)]
                    parts = _split_into_plan(plan, path, relative, digest)
                    if parts:
                        uploads = [_part_upload(part, relative, label, digest, index, len(parts), sha256_file(part))
                                   for index, part in enumerate(parts, 1)]
                except FileNotFoundError:
                    plan.skipped.append((relative, t("影片分割需要 ffmpeg 和 ffprobe，請確認檔案及工具可用",
                                                     "Video splitting requires ffmpeg and ffprobe; check the file and tools")))
                    continue
                except (OSError, ValueError, subprocess.CalledProcessError):
                    plan.skipped.append((relative, t("影片分割失敗，無法產生符合 200 MB 上限的分段",
                                                     "Video splitting failed to produce parts within 200 MB")))
                    continue
        seen.add(digest)
        for source in uploads:
            title = source.title
            title_stem, title_suffix = (Path(title).stem, Path(title).suffix) if suffix else (title, "")
            counter = 2
            while title in used_titles:
                title = f"{title_stem} ({counter}){title_suffix}"
                counter += 1
            used_titles.add(title)
            plan.sources.append(replace(source, title=title))
    return plan
