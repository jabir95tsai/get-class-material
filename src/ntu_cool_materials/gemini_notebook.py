"""Coordinate resumable uploads using the planned sources and per-course journal."""
from __future__ import annotations

import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from .i18n import t
from .gemini_notebook_journal import STATE_NAME, import_lock, read_state, save_state
from .gemini_notebook_models import (
    ANNOUNCEMENT_PATHS, SYLLABUS_PATHS, GeminiNotebookError, ImportPlan, ImportResult, NotebookAdapter,
    Source, is_announcement_title as is_announcement_title,
    strip_legacy_hash as strip_legacy_hash, upload_title_matches, validate_notebook_url,
)
from .gemini_notebook_plan import (
    DOCUMENT_TYPES as DOCUMENT_TYPES,
    MAX_FILE_BYTES as MAX_FILE_BYTES,
    MEDIA_TYPES as MEDIA_TYPES,
    build_import_plan as build_import_plan,
    is_silent,
    materialize,
    save_part_digests,
)
from .spinner import spinner
from .storage import sha256_file


def _superseded_sources(record: dict, source: Source) -> dict[str, str]:
    field = "syllabus_path" if source.relative_path in SYLLABUS_PATHS else "announcement_path"
    # Legacy journal entries lack announcement_path; their title still marks them as announcements.
    legacy = field == "announcement_path" and source.relative_path in ANNOUNCEMENT_PATHS
    return {
        digest: entry["source_id"] for digest, entry in record.items()
        if (entry.get(field) == source.relative_path
            or (legacy and field not in entry and "syllabus_path" not in entry
                and is_announcement_title(entry.get("title", ""))))
        and digest != source.digest
        and entry.get("status") == "complete" and entry.get("source_id")
    }


def _by_link(plan: ImportPlan, source: Source) -> bool:
    return plan.drive_links and source.drive_id is not None and source.path.suffix.lower() == ".pdf"


def reconcile_legacy_sources(plan, record, ready, adapter):
    """Bind completed legacy entries only to an unclaimed, byte-identical original."""
    by_title = {}
    for source_id, title in ready.items():
        by_title.setdefault(title, []).append(source_id)
    claimed = {entry.get("source_id") for entry in record.values()}
    repaired = 0
    for source in plan.sources:
        entry = record.get(source.digest, {})
        if entry.get("status") != "complete" or entry.get("source_id"):
            continue
        candidates = by_title.get(entry.get("title"), [])
        if len(candidates) != 1 or candidates[0] in claimed:
            continue
        source_id = candidates[0]
        if source.placeholder and source.digest.count(":") != 2:
            source = materialize(plan, source) or source  # the check reads the original bytes
        if adapter.matches_original(source_id, source):
            entry["source_id"] = source_id
            claimed.add(source_id)
            repaired += 1
    return repaired


def _add_by_link(plan: ImportPlan, source: Source, adapter: NotebookAdapter, record: dict, save) -> str:
    """Add a PDF from Drive by link: "added", "failed" (nothing created; upload instead) or "unclear"."""
    entry = {"title": source.title, "status": "pending", "drive_id": source.drive_id}
    record[source.digest] = entry
    save()

    def remember_source_id(source_id: str) -> None:
        entry["source_id"] = source_id
        save()

    try:
        with spinner(t(f"  從雲端硬碟加入 {source.relative_path}", f"  Adding from Drive {source.relative_path}")):
            adapter.add_drive(source.drive_id or "", source.title, on_created=remember_source_id)
    except Exception:
        # A failed call may still have created the source; never risk a duplicate upload.
        local = materialize(plan, source) if source.placeholder else source
        exists = entry.get("source_id") is not None or local is None or adapter.check_pending(
            local, source.title, None)[0]
        if exists:
            print(t(f"  ⚠ 略過 {source.relative_path}：雲端硬碟連結結果不明，已保留 pending 紀錄。",
                    f"  ⚠ Skipped {source.relative_path}: the Drive link result is unclear. Kept the pending record."))
            return "unclear"
        del record[source.digest]
        save()
        return "failed"
    entry["status"] = "complete"
    save()
    return "added"


def import_plan(plan: ImportPlan, adapter: NotebookAdapter, *, notebook_url: str | None = None,
                max_sources: int = 50) -> ImportResult:
    if max_sources < 1:
        raise GeminiNotebookError(t("來源上限必須大於零。", "The source limit must be greater than zero."))
    if not plan.sources:
        return ImportResult()
    if notebook_url:
        notebook_url = validate_notebook_url(notebook_url)
    with import_lock(plan.root):
        path = plan.root / STATE_NAME
        state = read_state(path)
        target = notebook_url or state.get("default_url")
        url = validate_notebook_url(adapter.open_notebook(target, plan.root.name))
        state["default_url"] = url
        record = state["notebooks"].setdefault(url, {"sources": {}})["sources"]
        save_state(path, state)  # Save the notebook before starting any upload.
        save_part_digests(plan)
        ready = adapter.ready_sources()
        repaired = reconcile_legacy_sources(plan, record, ready, adapter)
        if repaired:
            save_state(path, state)
            print(t(f"已核對原檔並補回 {repaired} 個來源 ID。", f"Verified originals and restored {repaired} source IDs."))
        # A failed remote source keeps its name taken, so a retry uploads as "name (2)" instead of a duplicate.
        used_titles = set(ready.values()) | adapter.failed_titles
        result = ImportResult(notebook_url=url)
        pending: list[Source] = []
        confirmed: list[Source] = []

        def remove_superseded(source: Source) -> None:
            obsolete = _superseded_sources(record, source)
            entry = record[source.digest]
            if obsolete:
                kept_id = entry["source_id"]
                adapter.delete_sources(set(obsolete.values()) - {kept_id}, keep_source_id=kept_id)
                for digest in obsolete:
                    del record[digest]
                save_state(path, state)
            title = entry["title"]
            if "syllabus_path" in entry:
                title = f"module1 - {source.path.name}"
            elif "announcement_path" in entry and " (" in title and is_announcement_title(title):
                title = "announcements"
            if entry["title"] != title and adapter.restore_source_title(entry["source_id"], title):
                entry["title"] = title
                save_state(path, state)

        for source in plan.sources:
            previous = record.get(source.digest, {})
            source_id = previous.get("source_id")
            if previous.get("status") == "silent":
                continue
            if not previous and _by_link(plan, source):
                # The same Drive file was linked before with older bytes: refresh it instead of adding a copy.
                linked = next(((digest, entry) for digest, entry in record.items()
                               if entry.get("drive_id") == source.drive_id and entry.get("status") == "complete"
                               and entry.get("source_id") in ready), None)
                if linked:
                    try:
                        with spinner(t(f"  更新中 {source.relative_path}", f"  Refreshing {source.relative_path}")):
                            adapter.refresh(linked[1]["source_id"])
                    except Exception:
                        print(t(f"  ⚠ 略過 {source.relative_path}：雲端硬碟來源更新未確認完成。",
                                f"  ⚠ Skipped {source.relative_path}: the Drive source refresh wasn't confirmed."))
                        result.skipped += 1
                        continue
                    record[source.digest] = record.pop(linked[0])
                    save_state(path, state)
                    result.uploaded += 1
                    print(f"  ↻ {source.relative_path}")
                    continue
            # Placeholders are parts that already uploaded, so they were not silent.
            if previous.get("status") != "complete" and not source.placeholder and is_silent(source.path):
                record[source.digest] = {"title": source.title, "status": "silent"}
                print(t(f"  ⚠ 略過 {source.relative_path}：整段沒有聲音，Gemini Notebook 無法處理。",
                        f"  ⚠ Skipped {source.relative_path}: no audible sound; Gemini Notebook can't process it."))
                continue
            if previous.get("status") == "pending" and not upload_title_matches(previous["title"], ready.get(source_id)):
                if source.placeholder and source.digest.count(":") != 2:
                    source = materialize(plan, source) or source  # the check may compare the original bytes
                exists, recovered_id = adapter.check_pending(source, previous["title"], source_id)
                already_claimed = any(digest != source.digest and entry.get("source_id") == recovered_id
                                      for digest, entry in record.items()) if recovered_id else False
                if recovered_id and not already_claimed:
                    source_id = recovered_id
                    previous["source_id"] = source_id
                    ready[source_id] = previous["title"]
                    used_titles.add(previous["title"])
                elif exists:
                    print(t(f"  ⚠ 略過 {source.relative_path}：先前上傳結果不明，遠端有可能對應的來源，已保留 pending 紀錄。",
                            f"  ⚠ Skipped {source.relative_path}: earlier upload not verified; a possible remote match exists. Kept the pending record."))
                    result.skipped += 1
                    continue
            if source_id in ready and (previous["status"] == "complete"
                                       or upload_title_matches(previous["title"], ready[source_id])):
                previous.update(title=ready[source_id], status="complete")
                if source.relative_path in SYLLABUS_PATHS:
                    previous["syllabus_path"] = source.relative_path
                if "announcement_path" in previous or "syllabus_path" in previous:
                    confirmed.append(source)
                result.unchanged += 1
                continue
            if not source_id and previous.get("status") == "complete" and previous["title"] in ready.values():
                result.unverified += 1
                continue
            title = source.title
            stem, suffix = Path(title).stem, Path(title).suffix
            counter = 2
            while title in used_titles:
                title = f"{stem} ({counter}){suffix}"
                counter += 1
            used_titles.add(title)
            pending.append(replace(source, title=title))
        save_state(path, state)
        for source in [s for s in pending if s.placeholder and not _by_link(plan, s)]:
            pending.remove(source)
            real = materialize(plan, source)
            if real is None:
                print(t(f"  ⚠ 略過 {source.relative_path}：重新分割或下載後與先前的內容不同。",
                        f"  ⚠ Skipped {source.relative_path}: re-splitting or downloading didn't reproduce the earlier content."))
                result.skipped += 1
            elif source.digest.count(":") != 2 and is_silent(real.path):
                # Cloud-only media is checked for sound once it is here.
                record[source.digest] = {"title": source.title, "status": "silent"}
                print(t(f"  ⚠ 略過 {source.relative_path}：整段沒有聲音，Gemini Notebook 無法處理。",
                        f"  ⚠ Skipped {source.relative_path}: no audible sound; Gemini Notebook can't process it."))
            else:
                pending.append(real)
        for source in confirmed:
            remove_superseded(source)
        current_count = adapter.source_count()
        print(t(f"Gemini Notebook 來源：目前 {current_count}/{max_sources}，待上傳 {len(pending)}。",
                f"Gemini Notebook sources: {current_count}/{max_sources} now, {len(pending)} pending upload."))
        pending.sort(key=lambda source: not _superseded_sources(record, source))
        remaining_ready_ids = set(ready)
        projected_count = current_count
        for source in pending:
            if projected_count >= max_sources:
                raise GeminiNotebookError(t("來源數將超過設定上限。須有足夠空位先上傳新版，才能移除舊公告。",
                                            "This would exceed the source limit. Free space to upload new sources before old announcements are removed."))
            retiring = remaining_ready_ids.intersection(_superseded_sources(record, source).values())
            projected_count += 1 - len(retiring)
            remaining_ready_ids.difference_update(retiring)
        for source in pending:
            if _by_link(plan, source):
                linked = _add_by_link(plan, source, adapter, record, lambda: save_state(path, state))
                if linked == "added":
                    result.uploaded += 1
                    print(f"  ✓ {source.relative_path}")
                    continue
                # Any link problem (e.g. Drive and Gemini Notebook use different accounts) stops linking.
                plan.drive_links = False
                if linked == "unclear":
                    result.skipped += 1
                    continue
                print(t("  雲端硬碟連結無法加入，改為上傳檔案。", "  Drive links can't be added; uploading files instead."))
            if source.placeholder:
                real = materialize(plan, source)
                if real is None:
                    print(t(f"  ⚠ 略過 {source.relative_path}：從雲端硬碟下載的內容與規劃時不同。",
                            f"  ⚠ Skipped {source.relative_path}: the file downloaded from Drive differs from the plan."))
                    result.skipped += 1
                    continue
                source = real
            # Verify the staged copy against the planned digest before recording the upload.
            with tempfile.TemporaryDirectory(prefix=".notebooklm-upload-", dir=plan.root) as tmp:
                staged_name = source.title if Path(source.title).suffix else f"{source.title}{source.path.suffix}"
                staged = Path(tmp) / staged_name
                shutil.copyfile(source.path, staged)
                if sha256_file(staged) != (source.content_digest or source.digest):
                    raise GeminiNotebookError(t(f"檔案已變動，請重新執行：{source.relative_path}",
                                                f"File changed; run again: {source.relative_path}"))
                entry = {"title": source.title, "status": "pending"}
                if source.relative_path in ANNOUNCEMENT_PATHS:
                    entry["announcement_path"] = source.relative_path
                if source.relative_path in SYLLABUS_PATHS:
                    entry["syllabus_path"] = source.relative_path
                record[source.digest] = entry
                save_state(path, state)

                def remember_source_id(source_id: str) -> None:
                    entry["source_id"] = source_id
                    save_state(path, state)

                try:
                    with spinner(t(f"  上傳中 {source.relative_path}", f"  Uploading {source.relative_path}")):
                        adapter.upload(staged, source.title, on_created=remember_source_id)
                except Exception:
                    # Do not include transport exception text: it may contain session URLs.
                    print(t(f"  ⚠ 略過 {source.relative_path}：上傳尚未確認完成，已保留 pending 紀錄。",
                            f"  ⚠ Skipped {source.relative_path}: upload not confirmed. Kept the pending record."))
                    result.skipped += 1
                    continue
                entry["status"] = "complete"
                save_state(path, state)
                if "announcement_path" in entry or "syllabus_path" in entry:
                    remove_superseded(source)
                result.uploaded += 1
                print(f"  ✓ {source.relative_path}")
        return result

