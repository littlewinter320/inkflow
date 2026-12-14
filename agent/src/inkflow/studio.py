from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from collections import Counter
from threading import Lock
from contextlib import contextmanager
from dataclasses import replace
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterator

from .errors import ProjectError, ValidationGateError
from .project import InkFlowProject
from .project_lock import project_write_lock_sync
from .config import Settings
from .task_settings import (
    TaskSettingsError, TaskSettingsScope, active_task_settings, capture_task_settings,
    adapt_task_reference, restore_task_settings, validate_task_settings_snapshot,
)
from .utils import atomic_write_text, content_hash, effective_character_count, json_dumps, utc_now
from .writer_notes import approved_notes, notes_hash, version_notes
from .role_protocol import new_task_mode, specialist_for_action, READ_ONLY_COLLABORATION_ACTIONS


def bind_active_collaboration(project: InkFlowProject, action: str, *, specialist: str | None = None,
                              reason: str = "", forbidden_actions: list[str] | None = None) -> TaskSettingsScope | None:
    scope = active_task_settings.get()
    if scope is not None and scope.collaboration_selection_required:
        scope = StudioService(project).db.bind_task_collaboration(scope, action=action,
            specialist=specialist, reason=reason, forbidden_actions=forbidden_actions)
        active_task_settings.set(scope)
    return scope


STUDIO_SCHEMA = """
CREATE TABLE IF NOT EXISTS studio_metadata (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_versions (
    version_id TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL,
    parent_hash TEXT,
    content_hash TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT NOT NULL,
    applied INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_document_versions_path
ON document_versions(relative_path, created_at DESC);

CREATE TABLE IF NOT EXISTS annotations (
    annotation_id TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL,
    document_hash TEXT NOT NULL,
    start_offset INTEGER NOT NULL,
    end_offset INTEGER NOT NULL,
    quote TEXT NOT NULL,
    quote_hash TEXT NOT NULL,
    comment TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_annotations_document
ON annotations(relative_path, status, created_at);

CREATE TABLE IF NOT EXISTS bible_entries (
    entry_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL,
    data_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scene_notes (
    chapter_no INTEGER NOT NULL,
    scene_no INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(chapter_no, scene_no)
);

CREATE TABLE IF NOT EXISTS context_pins (
    pin_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    chapter_no INTEGER,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source_id, chapter_no)
);

CREATE INDEX IF NOT EXISTS idx_context_pins_active
ON context_pins(status, chapter_no, updated_at DESC);

CREATE TABLE IF NOT EXISTS task_runs (
    run_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    method TEXT NOT NULL,
    action TEXT,
    status TEXT NOT NULL,
    params_json TEXT NOT NULL,
    summary TEXT,
    error_message TEXT,
    error_code TEXT,
    retry_allowed INTEGER,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_runs_status_updated
ON task_runs(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS task_presentation (
    run_id TEXT PRIMARY KEY,
    title TEXT,
    progress_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_settings_snapshots (
    task_id TEXT PRIMARY KEY,
    novel_id TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_run_settings (
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_settings_snapshots(task_id)
);

CREATE TABLE IF NOT EXISTS batch_resume_claims (
    batch_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL
);
"""


def _task_display_title(method: str, action: str | None, params: dict[str, Any]) -> str:
    """Name a task from its requested work without another model request."""
    action_names = {
        "plan": "安排章节计划", "write": "写章节草稿", "review": "审查章节",
        "revise": "修订章节", "batch_draft": "批量写章节", "batch_resume": "续接批量写作", "arc_audit": "复核篇章",
        "accept": "验收章节", "batch_accept": "验收批次", "checkpoint_create": "创建检查点",
        "rollback_restore": "恢复项目版本", "rollback_recover": "恢复中断的回退",
    }
    if method == "conversation.send":
        message = str(params.get("message") or "").split("\n# 用户的运行中引导", 1)[0]
        first = re.split(r"[。！？\n]", message, maxsplit=1)[0]
        first = re.sub(r"\s+", " ", first).strip(" ，。！？：:；; \t")
        if not first or first in {"继续", "接着", "继续完成这批", "继续上次任务"}:
            return "继续上次任务"
        chapter_range = re.search(r"(?:第\s*)?(\d+)\s*(?:到|至|～|—|-)\s*(?:第\s*)?(\d+)\s*章", first)
        chapter_single = re.search(r"第\s*(\d+)\s*章", first)
        if chapter_range or chapter_single:
            scope = (
                f"第 {chapter_range.group(1)}～{chapter_range.group(2)} 章" if chapter_range
                else f"第 {chapter_single.group(1)} 章"
            )
            if "计划" in first or "章节卡" in first:
                activity = "安排计划"
            elif any(word in first for word in ("审核", "审查", "复审")):
                activity = "修订并复审" if any(word in first for word in ("修", "改")) else "复审"
            elif any(word in first for word in ("写", "正文", "草稿")):
                activity = "写作"
            elif any(word in first for word in ("修", "改")):
                activity = "修订"
            else:
                activity = "继续处理"
            return f"{scope} · {activity}"
        if first.startswith(("继续刚才的任务", "继续上次任务")):
            return "继续上次任务"
        first = re.sub(r"^(?:请|现在|接着|然后|麻烦你|帮我)", "", first).strip()
        first = first.rstrip("吧呢啊")
        return first[:34] + ("…" if len(first) > 34 else "")
    if method == "workflow.run":
        label = action_names.get(str(action or ""), "执行小说工作流")
        start = params.get("start_chapter_no", params.get("start_chapter", params.get("chapter_no")))
        end = params.get("end_chapter_no", params.get("end_chapter"))
        try:
            first_no = int(start)
            last_no = int(end) if end is not None else first_no
        except (TypeError, ValueError):
            return label
        scope = f"第 {first_no} 章" if first_no == last_no else f"第 {first_no}～{last_no} 章"
        return f"{scope} · {label}"
    return {
        "reference.search": "查找参考资料", "reference.fetch": "导入参考资料",
        "reference.analyze": "分析参考资料", "document.revise_selection": "修订选中文本",
        "task.retry": "重试任务",
    }.get(method, "墨流任务")


def chapter_retry_state(project: InkFlowProject, chapter_no: int) -> dict[str, Any]:
    """Fingerprint only the target chapter before allowing an old write retry."""
    root = Path(project.root).resolve()
    chapter = project.db.get_chapter(chapter_no)
    files: dict[str, str] = {}
    candidates = {
        Path("chapters") / f"chapter_{chapter_no:05d}.draft.md",
        Path("chapters") / f"chapter_{chapter_no:05d}.md",
    }
    if chapter and chapter.get("path"):
        candidates.add(Path(str(chapter["path"])))
    for relative in sorted(candidates, key=lambda item: item.as_posix()):
        if relative.is_absolute() or ".." in relative.parts:
            continue
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            continue
        if path.is_file():
            files[relative.as_posix()] = content_hash(path.read_bytes())
    return {
        "chapter_no": chapter_no,
        "record": None if chapter is None else {
            "status": chapter.get("status"),
            "version": chapter.get("version"),
            "path": chapter.get("path"),
            "content_hash": chapter.get("content_hash"),
        },
        "files": files,
    }


class StudioDatabase:
    """非正史的桌面辅助数据。

    `inkflow.db` 仍然是小说正史。这里保存编辑快照、行级批注、场景笔记
    和任务配置快照；任务配置及运行关联是恢复依据，不可当作缓存清理。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=timeout)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        try:
            yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(STUDIO_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(task_runs)")}
            if "error_code" not in columns:
                connection.execute("ALTER TABLE task_runs ADD COLUMN error_code TEXT")
            if "retry_allowed" not in columns:
                connection.execute("ALTER TABLE task_runs ADD COLUMN retry_allowed INTEGER")
            connection.execute(
                """
                INSERT INTO studio_metadata(key, value_json, updated_at)
                VALUES ('schema_version', '4', ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json=excluded.value_json,
                    updated_at=excluded.updated_at
                """,
                (utc_now(),),
            )
            connection.commit()

    def capture_version(
        self,
        relative_path: str,
        content: str,
        *,
        parent_hash: str | None,
        source: str,
        applied: bool = True,
    ) -> dict[str, Any]:
        version_id = f"version-{uuid.uuid4().hex}"
        digest = content_hash(content)
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO document_versions(
                    version_id, relative_path, parent_hash, content_hash,
                    content, source, applied, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    relative_path,
                    parent_hash,
                    digest,
                    content,
                    source,
                    1 if applied else 0,
                    now,
                ),
            )
            connection.commit()
        return {
            "version_id": version_id,
            "relative_path": relative_path,
            "content_hash": digest,
            "source": source,
            "applied": applied,
            "created_at": now,
        }

    def list_versions(self, relative_path: str, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT version_id, relative_path, parent_hash, content_hash,
                       source, applied, created_at, length(content) AS characters
                FROM document_versions
                WHERE relative_path=?
                ORDER BY created_at DESC LIMIT ?
                """,
                (relative_path, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_version(self, version_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT version_id, relative_path, parent_hash, content_hash,
                       content, source, applied, created_at
                FROM document_versions WHERE version_id=?
                """,
                (version_id,),
            ).fetchone()
        if row is None:
            raise ProjectError(f"找不到文档版本：{version_id}")
        return dict(row)

    def create_annotation(
        self,
        *,
        relative_path: str,
        document_hash: str,
        start_offset: int,
        end_offset: int,
        quote: str,
        comment: str,
    ) -> dict[str, Any]:
        annotation_id = f"annotation-{uuid.uuid4().hex}"
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO annotations(
                    annotation_id, relative_path, document_hash, start_offset,
                    end_offset, quote, quote_hash, comment, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    annotation_id,
                    relative_path,
                    document_hash,
                    start_offset,
                    end_offset,
                    quote,
                    content_hash(quote),
                    comment,
                    now,
                    now,
                ),
            )
            connection.commit()
        return {
            "annotation_id": annotation_id,
            "relative_path": relative_path,
            "document_hash": document_hash,
            "start_offset": start_offset,
            "end_offset": end_offset,
            "quote": quote,
            "comment": comment,
            "status": "open",
            "created_at": now,
            "updated_at": now,
        }

    def list_annotations(self, relative_path: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM annotations
                WHERE relative_path=?
                ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'orphaned' THEN 1 ELSE 2 END,
                         created_at
                """,
                (relative_path,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_annotation_anchor(
        self,
        annotation_id: str,
        *,
        document_hash: str,
        start_offset: int,
        end_offset: int,
        status: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE annotations
                SET document_hash=?, start_offset=?, end_offset=?, status=?, updated_at=?
                WHERE annotation_id=?
                """,
                (document_hash, start_offset, end_offset, status, utc_now(), annotation_id),
            )
            connection.commit()

    def set_annotation_status(self, annotation_id: str, status: str) -> dict[str, Any]:
        if status not in {"open", "resolved", "dismissed"}:
            raise ProjectError("批注状态只能是 open、resolved 或 dismissed。")
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE annotations SET status=?, updated_at=? WHERE annotation_id=?",
                (status, utc_now(), annotation_id),
            )
            if cursor.rowcount != 1:
                raise ProjectError(f"找不到批注：{annotation_id}")
            row = connection.execute(
                "SELECT * FROM annotations WHERE annotation_id=?", (annotation_id,)
            ).fetchone()
            connection.commit()
        return dict(row)

    def upsert_bible_entry(
        self,
        *,
        entry_id: str | None,
        kind: str,
        name: str,
        aliases: list[str],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        if kind not in {"character", "location", "organization", "item", "lore", "style"}:
            raise ProjectError("故事圣经类型不受支持。")
        clean_name = name.strip()
        if not clean_name:
            raise ProjectError("故事圣经条目名称不能为空。")
        item_id = entry_id or f"bible-{uuid.uuid4().hex}"
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO bible_entries(entry_id, kind, name, aliases_json, data_json, status, updated_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?)
                ON CONFLICT(entry_id) DO UPDATE SET
                    kind=excluded.kind,
                    name=excluded.name,
                    aliases_json=excluded.aliases_json,
                    data_json=excluded.data_json,
                    status='active',
                    updated_at=excluded.updated_at
                """,
                (
                    item_id,
                    kind,
                    clean_name,
                    json_dumps(sorted({item.strip() for item in aliases if item.strip()}), indent=None),
                    json_dumps(data, indent=None),
                    now,
                ),
            )
            connection.commit()
        return {
            "entry_id": item_id,
            "kind": kind,
            "name": clean_name,
            "aliases": sorted({item.strip() for item in aliases if item.strip()}),
            "data": data,
            "status": "active",
            "updated_at": now,
        }

    def list_bible_entries(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bible_entries WHERE status='active' ORDER BY kind, name"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["aliases"] = json.loads(item.pop("aliases_json"))
            item["data"] = json.loads(item.pop("data_json"))
            result.append(item)
        return result

    def upsert_scene_note(self, chapter_no: int, scene_no: int, data: dict[str, Any]) -> dict[str, Any]:
        if chapter_no < 1 or scene_no < 1:
            raise ProjectError("章节号和场景号必须大于零。")
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO scene_notes(chapter_no, scene_no, data_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chapter_no, scene_no) DO UPDATE SET
                    data_json=excluded.data_json,
                    updated_at=excluded.updated_at
                """,
                (chapter_no, scene_no, json_dumps(data, indent=None), now),
            )
            connection.commit()
        return {"chapter_no": chapter_no, "scene_no": scene_no, "data": data, "updated_at": now}

    def scene_notes(self, chapter_no: int) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM scene_notes WHERE chapter_no=? ORDER BY scene_no",
                (chapter_no,),
            ).fetchall()
        return [
            {
                "chapter_no": int(row["chapter_no"]),
                "scene_no": int(row["scene_no"]),
                "data": json.loads(row["data_json"]),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def set_context_pin(
        self,
        source_id: str,
        *,
        chapter_no: int | None = None,
        note: str = "",
        pinned: bool = True,
    ) -> dict[str, Any]:
        """Lock at most six non-canon work sources for intentional compression."""

        clean_source = source_id.strip()
        if not clean_source:
            raise ValidationGateError("要锁定的上下文资料不能为空。")
        now = utc_now()
        with self.connect() as connection:
            is_scene_note = bool(re.fullmatch(r"scene-note:\d+:\d+", clean_source))
            is_bible_entry = connection.execute(
                "SELECT 1 FROM bible_entries WHERE entry_id=? AND status='active'",
                (clean_source,),
            ).fetchone()
            if not is_scene_note and not is_bible_entry:
                raise ValidationGateError("只能锁定当前的场景笔记或人工故事圣经；正史和模型输入本来就受保护。")
            existing = connection.execute(
                "SELECT pin_id FROM context_pins WHERE source_id=? AND chapter_no IS ?",
                (clean_source, chapter_no),
            ).fetchone()
            if pinned and not existing:
                count = connection.execute(
                    "SELECT COUNT(*) AS amount FROM context_pins WHERE status='active' AND (chapter_no IS NULL OR chapter_no=?)",
                    (chapter_no,),
                ).fetchone()
                if int(count["amount"]) >= 6:
                    raise ValidationGateError("最多同时锁定 6 条工作资料；请先解除不再需要的锁定。")
            pin_id = str(existing["pin_id"]) if existing else f"context-pin-{uuid.uuid4().hex}"
            clean_note = note.strip()[:500]
            connection.execute(
                """
                INSERT INTO context_pins(pin_id,source_id,chapter_no,note,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(source_id,chapter_no) DO UPDATE SET
                    note=excluded.note,status=excluded.status,updated_at=excluded.updated_at
                """,
                (pin_id, clean_source, chapter_no, clean_note, "active" if pinned else "released", now, now),
            )
            connection.commit()
        return {"pin_id": pin_id, "source_id": clean_source, "chapter_no": chapter_no, "note": clean_note, "status": "active" if pinned else "released"}

    def list_context_pins(self, chapter_no: int | None = None) -> list[dict[str, Any]]:
        clauses = ["status='active'"]
        params: list[Any] = []
        if chapter_no is not None:
            clauses.append("(chapter_no IS NULL OR chapter_no=?)")
            params.append(chapter_no)
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM context_pins WHERE " + " AND ".join(clauses) + " ORDER BY updated_at DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _task_settings_record(row: sqlite3.Row, novel_id: str | None = None) -> dict[str, Any]:
        if not row["snapshot_json"]:
            raise TaskSettingsError("任务运行已有关联，但配置快照缺失，不能用当前设置回填。")
        try:
            snapshot = json.loads(row["snapshot_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise TaskSettingsError("任务配置快照无法读取，不能用当前设置回填。") from exc
        validate_task_settings_snapshot(snapshot, novel_id=novel_id, task_id=row["task_id"])
        for key in ("novel_id", "snapshot_hash", "captured_at", "source"):
            if snapshot[key] != row[key]:
                raise TaskSettingsError("任务配置快照与存储索引不一致。")
        return snapshot

    @staticmethod
    def _collaboration_record(scope: TaskSettingsScope, *, mode: str | None = None,
                              action: str = "", reason: str = "") -> dict[str, Any]:
        record = {"task_id": scope.task_id, "snapshot_hash": scope.snapshot_hash, "novel_id": scope.novel_id,
                  "status": "bound" if mode else "pending", "mode": mode, "action": action, "reason": reason[:300]}
        record["record_hash"] = content_hash(json_dumps(record, indent=None))
        return record

    def _restore_collaboration(self, connection, scope: TaskSettingsScope) -> TaskSettingsScope:
        if not scope.collaboration_selection_required:
            return scope
        row = connection.execute("SELECT value_json FROM studio_metadata WHERE key=?",
                                 (f"task_collaboration:{scope.task_id}",)).fetchone()
        try:
            data = json.loads(row["value_json"]) if row else None
            expected = self._collaboration_record(scope, mode=data["mode"], action=data["action"], reason=data["reason"]) if data else None
            if data is None or data != expected or data["mode"] not in {None, "everyday", "review_boost", "memory_boost"}:
                raise ValueError("invalid collaboration binding")
        except (ValueError, TypeError, KeyError) as exc:
            raise TaskSettingsError("原任务的四人分工记录缺失或损坏，未使用当前设置重新选择。") from exc
        return replace(scope, resolved_collaboration_mode=data["mode"])

    def bind_task_collaboration(self, scope: TaskSettingsScope, *, action: str,
                                specialist: str | None = None, reason: str = "",
                                forbidden_actions: list[str] | None = None) -> TaskSettingsScope:
        """Freeze one existing task's assignment without changing its snapshot or budget."""
        if not scope.collaboration_selection_required:
            return scope
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._restore_collaboration(connection, scope)
            if not current.collaboration_pending or action in READ_ONLY_COLLABORATION_ACTIONS:
                return current
            if specialist not in {None, "reviewer", "memory_keeper"}:
                raise TaskSettingsError("四人分工只能选择 Reviewer 或 Memory Keeper。")
            limited = bool(set(forbidden_actions or []) & {"extra_calls", "extra_model_calls", "specialist_review"})
            role = specialist or specialist_for_action(action)
            mode = "everyday" if limited else "memory_boost" if role == "memory_keeper" else "review_boost"
            record = self._collaboration_record(scope, mode=mode, action=action,
                reason="当前任务禁止额外调用，仅沿用基础分工。" if limited else reason or f"按明确的 {action} 任务职责选择 {role}。")
            connection.execute("UPDATE studio_metadata SET value_json=?,updated_at=? WHERE key=?",
                (json_dumps(record, indent=None), utc_now(), f"task_collaboration:{scope.task_id}"))
            connection.commit()
            return replace(scope, resolved_collaboration_mode=mode)

    def prepare_batch_settings(
        self,
        *,
        novel_id: str,
        reference: dict[str, Any] | None,
        settings: Settings | None = None,
        workspace_root: str | Path,
        legacy: bool = False,
    ) -> TaskSettingsScope:
        """A batch owns a snapshot, not a replacement association for its caller's run."""
        root = Path(workspace_root).resolve()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if reference is not None:
                if not isinstance(reference, dict):
                    raise TaskSettingsError("批次配置引用不完整，不能用当前设置替换。")
                if reference.get("novel_id") != novel_id or not isinstance(reference.get("task_id"), str):
                    raise TaskSettingsError("批次配置不属于当前小说。")
                row = connection.execute(
                    "SELECT * FROM task_settings_snapshots WHERE task_id=?", (reference["task_id"],)
                ).fetchone()
                if row is None:
                    raise TaskSettingsError("批次引用的配置快照缺失，不能用当前设置回填。")
                snapshot = self._task_settings_record(row, novel_id)
                scope = restore_task_settings(snapshot, novel_id=novel_id, workspace_root=root)
                if type(reference.get("schema_version")) is not int or adapt_task_reference(reference) != scope.public_summary():
                    raise TaskSettingsError("批次配置引用与原快照不一致，未恢复执行。")
                return self._restore_collaboration(connection, scope)
            if not isinstance(settings, Settings):
                raise TaskSettingsError("新批次或旧版批次缺少可固定的当前配置。")
            if settings.workspace_root is not None and settings.workspace_root.resolve() != root:
                raise TaskSettingsError("批次配置工作区与当前小说不一致。")
            parent = active_task_settings.get()
            inherit_mode = parent is not None and parent.novel_id == novel_id and not legacy
            if inherit_mode and parent.collaboration_pending:
                raise TaskSettingsError("新批次须先固定原任务的四人分工，不能丢弃原语义后重新选择。")
            snapshot = capture_task_settings(
                settings, novel_id=novel_id, source="legacy_recovery" if legacy else "task_start",
                collaboration_mode=parent.effective_collaboration_mode if inherit_mode else None,
            )
            scope = restore_task_settings(snapshot, novel_id=novel_id, workspace_root=root)
            connection.execute(
                """INSERT INTO task_settings_snapshots
                   (task_id,novel_id,snapshot_hash,snapshot_json,captured_at,source) VALUES (?,?,?,?,?,?)""",
                (scope.task_id, novel_id, scope.snapshot_hash, json_dumps(snapshot), scope.captured_at, scope.source),
            )
            if scope.collaboration_selection_required:
                connection.execute("INSERT INTO studio_metadata(key,value_json,updated_at) VALUES (?,?,?)",
                    (f"task_collaboration:{scope.task_id}", json_dumps(self._collaboration_record(scope), indent=None), utc_now()))
            connection.commit()
            return scope

    def prepare_task_settings(
        self,
        run_id: str,
        *,
        novel_id: str,
        settings: Settings | Callable[[], Settings] | None = None,
        resume_run_id: str | None = None,
        resume_batch_id: str | None = None,
        interaction_run_id: str | None = None,
        workspace_root: str | Path | None = None,
        capture_source: str = "task_start",
        registered_now: bool = False,
        role_protocol_version: int | None = None,
        collaboration_mode: str | None = None,
    ) -> TaskSettingsScope:
        """Capture once or bind a fresh run to an existing task's exact snapshot.

        The settings supplier is evaluated only for a new task or a genuinely
        unrecorded legacy run. A corrupt/missing linked snapshot never falls back.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise TaskSettingsError("任务运行编号不能为空。")
        if not isinstance(novel_id, str) or not novel_id.strip():
            raise TaskSettingsError("任务配置必须绑定当前小说身份。")
        if resume_run_id and interaction_run_id:
            raise TaskSettingsError("补充对话不能同时作为恢复任务启动。")
        source_run_id = interaction_run_id or resume_run_id
        root = Path(workspace_root).resolve() if workspace_root is not None else self.path.resolve().parent.parent
        batch_reference = None
        if resume_batch_id is not None:
            # 新补核运行关联原生产配置；原对话的路由配置及原运行记录保持独立。
            if (not resume_run_id or interaction_run_id or not isinstance(resume_batch_id, str)
                    or not re.fullmatch(r"batch-[A-Za-z0-9_-]{1,120}", resume_batch_id)):
                raise TaskSettingsError("批次补核缺少有效的原运行与批次身份。")
            path = (root / ".inkflow" / "batches" / f"{resume_batch_id}.json").resolve()
            if not path.is_relative_to((root / ".inkflow").resolve()):
                raise TaskSettingsError("批次配置来源越界，未恢复。")
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved["batch_id"] != resume_batch_id or saved["last_run_id"] != resume_run_id:
                    raise ValueError("批次原运行不符")
                batch_reference = saved["task_settings"]
                if not isinstance(batch_reference, dict) or batch_reference.get("novel_id") != novel_id:
                    raise ValueError("批次小说身份不符")
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise TaskSettingsError("原批次配置或运行绑定不可核对，未使用当前设置替换。") from exc

        def requested_mode_matches(scope: TaskSettingsScope) -> TaskSettingsScope:
            if collaboration_mode is not None and not scope.matches_collaboration_request(collaboration_mode):
                raise TaskSettingsError("恢复任务不能切换协作模式；请新建任务并明确选择模式。")
            return scope

        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")

            def linked(run: str) -> sqlite3.Row | None:
                return connection.execute(
                    """SELECT link.task_id,s.novel_id,s.snapshot_hash,s.snapshot_json,s.captured_at,s.source
                       FROM task_run_settings link LEFT JOIN task_settings_snapshots s ON s.task_id=link.task_id
                       WHERE link.run_id=?""", (run,),
                ).fetchone()

            def original_settings() -> sqlite3.Row | None:
                """普通续接沿原运行；批次补核只接受逐字段匹配的既有生产快照。"""
                if batch_reference is None:
                    return linked(source_run_id)
                row = connection.execute("SELECT * FROM task_settings_snapshots WHERE task_id=?",
                    (batch_reference.get("task_id"),)).fetchone()
                snapshot = self._task_settings_record(row, novel_id) if row else None
                if snapshot is None:
                    raise TaskSettingsError("批次原配置快照缺失，未创建替代快照。")
                frozen = restore_task_settings(snapshot, novel_id=novel_id, workspace_root=root)
                if adapt_task_reference(batch_reference) != frozen.public_summary():
                    raise TaskSettingsError("批次引用与原生产配置不一致，未恢复。")
                return row

            current = linked(run_id)
            if current is not None:
                if source_run_id:
                    previous = original_settings()
                    if previous is None or previous["task_id"] != current["task_id"]:
                        raise TaskSettingsError("此运行已经绑定其他任务配置，不能重新指定恢复来源。")
                snapshot = self._task_settings_record(current, novel_id)
                return requested_mode_matches(self._restore_collaboration(connection,
                    restore_task_settings(snapshot, novel_id=novel_id, workspace_root=root)))

            source = "task_start"
            previous = None
            if source_run_id is not None:
                if not isinstance(source_run_id, str) or not source_run_id.strip() or source_run_id == run_id:
                    raise TaskSettingsError("恢复任务必须使用有效的原运行编号和新的运行编号。")
                original = connection.execute(
                    "SELECT status,params_json FROM task_runs WHERE run_id=?", (source_run_id,),
                ).fetchone()
                if original is None:
                    raise TaskSettingsError("找不到要恢复的原运行，不能创建替代配置。")
                if interaction_run_id:
                    current_run = connection.execute("SELECT method,params_json FROM task_runs WHERE run_id=?", (run_id,)).fetchone()
                    params = json.loads(current_run["params_json"]) if current_run else {}
                    parent_params = json.loads(original["params_json"])
                    if (not registered_now or not current_run or current_run["method"] != "conversation.send"
                            or params.get("running_run_id") != interaction_run_id
                            or (params.get("conversation_id") or "main") != (parent_params.get("conversation_id") or "main")):
                        raise TaskSettingsError("补充消息与原对话身份不一致，未重新启动任务。")
                elif original["status"] not in {"failed", "cancelled", "interrupted", "waiting_condition", "waiting_user"}:
                    raise TaskSettingsError("原运行尚未停止或已完成，不能作为恢复任务重新启动。")
                previous = original_settings()
                # An interaction borrows the exact snapshot, even if its parent just finished; it never resumes production.
                if interaction_run_id and previous is None:
                    raise TaskSettingsError("原任务缺少配置快照，未用当前设置代替。")
                if previous is None:
                    source = "legacy_recovery"
            else:
                existing_run = connection.execute(
                    "SELECT status FROM task_runs WHERE run_id=?", (run_id,),
                ).fetchone()
                if existing_run is not None and not (
                    registered_now and existing_run["status"] == "running"
                ):
                    raise TaskSettingsError("旧运行没有配置快照，请使用新的运行编号明确恢复。")

            if previous is not None:
                snapshot = self._task_settings_record(previous, novel_id)
            else:
                if not isinstance(capture_source, str) or capture_source not in {"task_start", "legacy_recovery"}:
                    raise TaskSettingsError("新任务配置的捕获来源无效。")
                if source != "legacy_recovery":
                    source = capture_source
                current_settings = settings() if callable(settings) else settings
                if not isinstance(current_settings, Settings):
                    raise TaskSettingsError("新任务或旧版恢复任务缺少可捕获的当前配置。")
                if current_settings.workspace_root is not None and current_settings.workspace_root.resolve() != root:
                    raise TaskSettingsError("当前配置的工作区与小说任务不一致。")
                snapshot = capture_task_settings(
                    current_settings, novel_id=novel_id, source=source,
                    collaboration_mode=collaboration_mode,
                )

            # Validate before either insertion; a failure leaves no partial link.
            scope = restore_task_settings(snapshot, novel_id=novel_id, workspace_root=root)
            if previous is not None:
                scope = self._restore_collaboration(connection, scope)
            scope = requested_mode_matches(scope)
            if previous is None:
                connection.execute(
                    """INSERT INTO task_settings_snapshots
                       (task_id,novel_id,snapshot_hash,snapshot_json,captured_at,source) VALUES (?,?,?,?,?,?)""",
                    (scope.task_id, novel_id, scope.snapshot_hash, json_dumps(snapshot), scope.captured_at, source),
                )
                if resume_run_id is not None:
                    connection.execute("INSERT INTO task_run_settings(run_id,task_id) VALUES (?,?)", (resume_run_id, scope.task_id))
                if scope.collaboration_selection_required:
                    connection.execute("INSERT INTO studio_metadata(key,value_json,updated_at) VALUES (?,?,?)",
                        (f"task_collaboration:{scope.task_id}", json_dumps(self._collaboration_record(scope), indent=None), utc_now()))
            scope = self._restore_collaboration(connection, scope)
            connection.execute("INSERT INTO task_run_settings(run_id,task_id) VALUES (?,?)", (run_id, scope.task_id))
            connection.commit()
            return scope

    def start_task(
        self,
        run_id: str,
        *,
        owner_id: str,
        method: str,
        params: dict[str, Any],
        suggested_title: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        action = str(params.get("action") or "") or None
        with self.connect() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO task_runs(
                        run_id, owner_id, method, action, status, params_json,
                        summary, error_message, started_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'running', ?, NULL, NULL, ?, ?)
                    """,
                    (run_id, owner_id, method, action, json_dumps(params, indent=None), now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ProjectError("运行编号已有记录；请先查看原任务状态，不要重发整项请求。") from exc
            if suggested_title:
                clean_title = re.sub(r"\s+", " ", suggested_title).strip()[:60]
                if clean_title:
                    connection.execute(
                        "INSERT INTO task_presentation(run_id, title, updated_at) VALUES (?, ?, ?)",
                        (run_id, clean_title, now),
                    )
            connection.commit()
        return self.get_task(run_id)

    def finish_task(
        self,
        run_id: str,
        *,
        status: str,
        summary: str = "",
        error_message: str = "",
        error_code: str | None = None,
        retry_allowed: bool | None = None,
    ) -> dict[str, Any] | None:
        if status not in {"completed", "failed", "cancelled", "interrupted", "waiting_user", "waiting_condition", "dismissed"}:
            raise ProjectError(f"不支持的任务状态：{status}")
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE task_runs
                SET status=?, summary=?, error_message=?, error_code=?, retry_allowed=?, updated_at=?
                WHERE run_id=?
                """,
                (
                    status, summary[:1000], error_message[:2000], error_code,
                    None if retry_allowed is None else int(retry_allowed), utc_now(), run_id,
                ),
            )
            connection.commit()
        return self.get_task(run_id)

    def claim_task_retry(self, run_id: str) -> bool:
        """Atomically consume one approved retry so duplicate clicks cannot replay it."""
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE task_runs SET retry_allowed=0, updated_at=?
                WHERE run_id=? AND status IN ('failed','cancelled','interrupted') AND retry_allowed=1
                """,
                (utc_now(), run_id),
            )
            connection.commit()
            return cursor.rowcount == 1

    def latest_task_run_for_settings(self, task_id: str) -> dict[str, Any] | None:
        """Find the latest production run; side replies must not become recovery targets."""
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT r.run_id,r.params_json FROM task_runs r
                   JOIN task_run_settings link ON link.run_id=r.run_id
                   WHERE link.task_id=? ORDER BY r.started_at DESC""",
                (task_id,),
            ).fetchall()
        for row in rows:
            params = json.loads(row["params_json"])
            # 后台附件共用原任务账本，但不能成为正文继续入口或替换父任务的恢复目标。
            if not params.get("running_run_id") and not params.get("_background") and params.get("work_id") is None:
                return self.get_task(str(row["run_id"]))
        return None

    def claim_batch_resume(self, batch_id: str, run_id: str) -> bool:
        """Allow one active run to resume a batch; terminal attempts may be superseded."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT status FROM task_runs WHERE run_id=?", (run_id,),
            ).fetchone()
            if current is None or current["status"] != "running":
                connection.rollback()
                return False
            claim = connection.execute(
                "SELECT run_id FROM batch_resume_claims WHERE batch_id=?", (batch_id,),
            ).fetchone()
            if claim is not None:
                previous = connection.execute(
                    "SELECT status FROM task_runs WHERE run_id=?", (claim["run_id"],),
                ).fetchone()
                if previous is not None and previous["status"] == "running":
                    connection.rollback()
                    return False
                connection.execute(
                    "UPDATE batch_resume_claims SET run_id=?, claimed_at=? WHERE batch_id=?",
                    (run_id, utc_now(), batch_id),
                )
            else:
                connection.execute(
                    "INSERT INTO batch_resume_claims(batch_id,run_id,claimed_at) VALUES (?,?,?)",
                    (batch_id, run_id, utc_now()),
                )
            connection.commit()
            return True

    def rename_task(self, run_id: str, title: str) -> dict[str, Any]:
        """Save a user's display name without changing the task request or workflow."""
        clean_title = re.sub(r"\s+", " ", title).strip()
        if not clean_title or len(clean_title) > 60:
            raise ProjectError("任务名称应为 1～60 个字；原名称没有改变。")
        with self.connect() as connection:
            if connection.execute("SELECT 1 FROM task_runs WHERE run_id=? AND status<>'dismissed'", (run_id,)).fetchone() is None:
                raise ProjectError("任务记录不存在或已隐藏，无法改名。")
            connection.execute(
                """INSERT INTO task_presentation(run_id, title, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET title=excluded.title, updated_at=excluded.updated_at""",
                (run_id, clean_title, utc_now()),
            )
            connection.commit()
        return self.get_task(run_id)

    def record_task_progress(self, run_id: str, event_type: str, summary: str, *, event: dict[str, Any] | None = None) -> None:
        """Keep only a short, public, durable activity trail for current work."""
        text = re.sub(r"\s+", " ", summary).strip()[:200]
        if not text:
            return
        with self.connect(timeout=0.2) as connection:
            public = _public_process_event(event or {"type": event_type, "summary": text}, run_id)
            if public is None:
                return
            if public is not None:
                key = "run_public_process:" + run_id
                row = connection.execute("SELECT value_json FROM studio_metadata WHERE key=?", (key,)).fetchone()
                try:
                    trail = json.loads(row["value_json"]) if row else []
                    if not isinstance(trail, list):
                        trail = []
                except (TypeError, json.JSONDecodeError):
                    trail = []
                if public["type"] == "model.stream.progress":
                    # Heartbeats update one entry per request/phase, even when
                    # other roles interleave. No private reasoning is stored.
                    identity = lambda item: (item.get("type"), item.get("role"), item.get("model"),
                        tuple((item.get("metadata") or {}).get(name) for name in ("request_id", "attempt_id", "attempt", "phase")))
                    trail = [item for item in trail if isinstance(item, dict) and identity(item) != identity(public)]
                if not trail or any(trail[-1].get(name) != public.get(name) for name in ("type", "summary", "role", "stage")):
                    trail.append(public)
                else:
                    trail[-1] = public
                connection.execute("""INSERT INTO studio_metadata(key,value_json,updated_at) VALUES(?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""",
                    (key, json_dumps(trail[-200:], indent=None), utc_now()))
            row = connection.execute(
                "SELECT progress_json FROM task_presentation WHERE run_id=?", (run_id,),
            ).fetchone()
            try:
                steps = json.loads(row["progress_json"]) if row else []
                if not isinstance(steps, list):
                    steps = []
                steps = [item for item in steps if isinstance(item, dict) and isinstance(item.get("summary"), str)]
            except (TypeError, json.JSONDecodeError):
                steps = []
            if steps and steps[-1]["summary"] == text:
                connection.commit()
                return
            steps = [*steps, {"type": event_type[:80], "summary": text, "at": utc_now()}][-5:]
            connection.execute(
                """INSERT INTO task_presentation(run_id, progress_json, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET
                     progress_json=excluded.progress_json, updated_at=excluded.updated_at""",
                (run_id, json_dumps(steps, indent=None), utc_now()),
            )
            connection.commit()

    def task_public_process(self, run_id: str, *, conversation: str) -> dict[str, Any] | None:
        task = self.get_task(run_id)
        if (task["method"] not in {"conversation.send", "workflow.run", "document.revise_selection"}
                or str(task["params"].get("conversation_id") or "main") != conversation):
            return None
        with self.connect() as connection:
            row = connection.execute("SELECT value_json FROM studio_metadata WHERE key=?",
                ("run_public_process:" + run_id,)).fetchone()
        try:
            events = json.loads(row["value_json"]) if row else []
        except (TypeError, json.JSONDecodeError):
            events = []
        if not isinstance(events, list):
            return None
        steps = [value for event in events if isinstance(event, dict)
                 and (value := _public_process_event(event, run_id)) is not None]
        if not steps:
            steps = [value for item in task.get("progress", [])
                if (value := _public_process_event({"type": item["type"], "summary": item["summary"],
                    "timestamp": item["at"]}, run_id)) is not None]
        return {"runId": run_id, "startedAt": task["started_at"],
                "finishedAt": None if task["status"] == "running" else task["updated_at"],
                "status": task["status"], "steps": steps}

    def reconcile_interrupted_tasks(self, owner_id: str) -> int:
        """把已经退出的本地引擎遗留任务标记为中断。

        桌面版和 VS Code 可以同时打开同一本小说，因此不能把“不是当前
        server id”的运行都视作崩溃。新 owner id 带进程号；只有确认对应
        进程已经退出时，才把任务改为 interrupted。
        """

        with self.connect() as connection:
            rows = connection.execute(
                "SELECT run_id, owner_id, method, action, params_json FROM task_runs WHERE status='running' AND owner_id<>?",
                (owner_id,),
            ).fetchall()
            interrupted = [row for row in rows if _owner_process_alive(row["owner_id"]) is False]

            def guarded_write(row: sqlite3.Row) -> bool:
                try:
                    params = json.loads(row["params_json"])
                except (TypeError, json.JSONDecodeError):
                    return False
                return (
                    row["method"] == "workflow.run"
                    and row["action"] == "write"
                    and isinstance(params, dict)
                    and isinstance(params.get("_retry_guard"), dict)
                )

            connection.executemany(
                """
                UPDATE task_runs
                SET status='interrupted',
                    summary=?, error_message=?, error_code='engine_process_exited', retry_allowed=?,
                    updated_at=?
                WHERE run_id=? AND status='running'
                """,
                [
                    (
                        "上次本地引擎进程已退出，没有收到任务最终结果；先核对本地文件和保存断点。",
                        f"本地引擎进程 {row['owner_id']} 已退出，任务结束响应未能写入记录。"
                        "已有文件不自动回退；系统保留当前版本并要求先核对再续接。",
                        int(guarded_write(row)),
                        utc_now(),
                        row["run_id"],
                    )
                    for row in interrupted
                ],
            )
            connection.commit()
            interrupted_runs = {row["run_id"] for row in connection.execute(
                "SELECT run_id FROM task_runs WHERE status='interrupted' AND error_code='engine_process_exited'"
            ).fetchall()}
        self._reconcile_interrupted_pending_work(interrupted_runs)
        return len(interrupted)

    def _reconcile_interrupted_pending_work(self, run_ids: set[str]) -> None:
        project_db = self.path.parent / "inkflow.db"
        if not run_ids or not project_db.is_file():
            return
        try:
            with project_write_lock_sync(self.path.parent.parent, timeout=0.25):
                with sqlite3.connect(project_db) as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    rows = connection.execute("SELECT key,value_json FROM metadata WHERE key LIKE 'pending_work:%'").fetchall()
                    for key, value in rows:
                        try:
                            item = json.loads(value)
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if (not isinstance(item, dict) or item.get("status") != "running"
                                or item.get("run_id") not in run_ids):
                            continue
                        now = utc_now()
                        item = {**item, "status": "interrupted", "updated_at": now,
                            "interruption": {"run_id": item["run_id"], "reason": "原本地引擎进程已退出，先核对已有成果及保存断点。", "at": now}}
                        connection.execute("UPDATE metadata SET value_json=?,updated_at=? WHERE key=? AND value_json=?",
                            (json_dumps(item), now, key, value))
                    connection.commit()
        except (ProjectError, sqlite3.OperationalError):
            # Task interruption is durable; a later refresh retries only this short bookkeeping sync.
            pass

    def get_task(self, run_id: str) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                """SELECT r.*,link.task_id,s.novel_id,s.snapshot_hash,s.snapshot_json,s.captured_at,s.source,
                          presentation.title AS custom_title,presentation.progress_json
                   FROM task_runs r LEFT JOIN task_run_settings link ON link.run_id=r.run_id
                   LEFT JOIN task_settings_snapshots s ON s.task_id=link.task_id
                   LEFT JOIN task_presentation presentation ON presentation.run_id=r.run_id
                   WHERE r.run_id=?""", (run_id,),
            ).fetchone()
        if row is None:
            raise ProjectError(f"任务不存在：{run_id}")
        return self._task_row(row)

    def list_tasks(self, limit: int = 50, *, method: str | None = None) -> list[dict[str, Any]]:
        """读取任务回执，可按操作筛选独立后台工作。"""
        safe_limit = max(1, min(int(limit), 200))
        with self.connect() as connection:
            rows = connection.execute(
                """SELECT r.*,link.task_id,s.novel_id,s.snapshot_hash,s.snapshot_json,s.captured_at,s.source,
                          presentation.title AS custom_title,presentation.progress_json
                   FROM task_runs r LEFT JOIN task_run_settings link ON link.run_id=r.run_id
                   LEFT JOIN task_settings_snapshots s ON s.task_id=link.task_id
                   LEFT JOIN task_presentation presentation ON presentation.run_id=r.run_id
                   WHERE r.status<>'dismissed' AND (? IS NULL OR r.method=?)
                   ORDER BY r.updated_at DESC LIMIT ?""",
                (method, method, safe_limit),
            ).fetchall()
        return [self._task_row(row) for row in rows]

    @staticmethod
    def _task_row(row: sqlite3.Row) -> dict[str, Any]:
        params = json.loads(row["params_json"])
        action = row["action"]
        retry_guard = params.get("_retry_guard")
        safe_write_retry = (
            row["method"] == "workflow.run"
            and action == "write"
            and isinstance(retry_guard, dict)
            and isinstance(retry_guard.get("chapter_no"), int)
        )
        safe_retry = row["method"] in {"reference.fetch", "reference.analyze"} or safe_write_retry
        retryable = (
            row["status"] in {"failed", "cancelled", "interrupted"}
            and safe_retry and row["retry_allowed"] == 1
        )
        retry_note = ""
        status = str(row["status"])
        if status == "completed":
            next_step = "结果已保存；如界面尚未更新，刷新项目后打开对应正文或报告核对，不要重复发送原请求。"
        elif status == "running":
            next_step = "正在执行；可以查看当前阶段，其他独立工作不必等待本任务结束。"
        elif status == "cancelled":
            next_step = "任务已停止，已有内容保留；不会自行重启。需要继续时先核对当前成果和断点。"
        elif status == "waiting_user":
            next_step = "请回答任务提出的具体问题；墨流不会把等待答复误写成已完成。"
        elif status == "waiting_condition":
            next_step = "当前步骤在等待条件；已有成果保留。条件满足后先核对保存进度，再续接未完成部分，不自动重发整项任务。"
        elif retryable and status in {"failed", "interrupted"}:
            next_step = "可从此记录再次运行，但会创建新请求；先确认当前项目仍需要这一步。"
        elif status == "failed" and row["retry_allowed"] != 1:
            next_step = "目前没有依据安全重放整条任务；先按具体原因修正配置、输入或当前版本，再从未完成步骤继续。"
        elif row["method"] == "workflow.run" and action == "write" and not safe_write_retry:
            next_step = "旧写作任务没有可靠的章节版本快照，不能安全重放；请先核对草稿，再从当前状态续接。"
        elif row["method"] == "workflow.run" and action in {"revise", "batch_draft"}:
            next_step = "该任务可能已保存部分章节；请从批次断点或当前草稿续接，不重放整条写作请求。"
        elif action in {"rollback_restore", "rollback_recover", "batch_accept", "accept"}:
            next_step = "这类操作可能改变正史或文件。先查看当前状态与影响预览，不能直接重放旧请求。"
        elif row["method"] == "conversation.send":
            next_step = "自然语言任务不能整条自动重发。先核对已保存的草稿、审查和正史；若仍未完成，再按当前状态续接受影响步骤。"
        else:
            next_step = "先查看完整原因和当前文件版本；只处理尚未完成的部分，不重复已保存的结果。"
        if status in {"failed", "cancelled", "interrupted"}:
            if retryable:
                retry_note = "再次运行可能调用模型；原任务记录和已保存成果不会被删除。"
            elif row["retry_allowed"] != 1:
                retry_note = "系统没有将整条任务判定为可安全重放；如有保存断点，请使用断点续接，避免重复调用或覆盖后续成果。"
            elif row["method"] == "conversation.send":
                retry_note = "这里不提供一键重发整段对话，以免重复计费或覆盖后来完成的工作。"
            elif action == "checkpoint_create":
                retry_note = "创建检查点可能已落盘；请先查看现有检查点，再决定是否新建。"
            elif row["method"] == "workflow.run" and action in {"write", "revise", "batch_draft"}:
                retry_note = "重放可能重复调用 Writer 或覆盖较新的草稿；请使用当前版本和已保存断点续接。"
        settings_summary: dict[str, Any] = {"status": "legacy_unrecorded", "source": "unrecorded"}
        if row["task_id"]:
            try:
                snapshot = StudioDatabase._task_settings_record(row)
                settings_summary = {"status": "captured", **validate_task_settings_snapshot(snapshot)}
            except TaskSettingsError as exc:
                settings_summary = {"status": "invalid", "error": str(exc)}
                retryable = False
                retry_note = str(exc)
                next_step = "任务设置快照不能可靠恢复；保留现有成果，先查看配置版本和错误详情。"
        status_check_pending = status == "running" and _owner_process_alive(str(row["owner_id"])) is None
        if status_check_pending:
            next_step = "暂时无法确认原引擎进程是否还在运行；请稍后刷新状态，不要重发整项请求。"
        try:
            progress = json.loads(row["progress_json"]) if row["progress_json"] else []
            if not isinstance(progress, list):
                progress = []
            progress = [item for item in progress if isinstance(item, dict) and isinstance(item.get("summary"), str)]
        except (TypeError, json.JSONDecodeError):
            progress = []
        return {
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "title": row["custom_title"] or _task_display_title(row["method"], action, params),
            "objective": re.sub(r"\s+", " ", str(
                params.get("message") or params.get("instruction") or _task_display_title(row["method"], action, params)
            ).split("\n# 用户的运行中引导", 1)[0]).strip()[:240],
            "progress": progress,
            "settings_snapshot": settings_summary,
            "method": row["method"],
            "action": action,
            "status": row["status"],
            "params": params,
            "summary": row["summary"] or "",
            "error_message": row["error_message"] or "",
            "error_code": row["error_code"] or "",
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
            "retryable": retryable,
            "retry_note": retry_note,
            "next_step": next_step,
            "status_check_pending": status_check_pending,
        }


def _public_process_event(event: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    kind = str(event.get("type") or "")
    stage = str(event.get("stage") or "")
    if (event.get("run_id") not in (None, "", run_id)
            or isinstance(event.get("metadata"), dict) and event["metadata"].get("internal") is True
            or re.search(r"provider[_ .-]?reasoning|reasoning_content|thinking_content|raw_thought|chain[_ .-]?of[_ .-]?thought|\.(?:delta|token)$", kind + " " + stage, re.I)
            or kind == "usage.updated" or not isinstance(event.get("summary"), str)):
        return None
    result = {key: str(event[key])[:500 if key == "summary" else 180]
              for key in ("type", "stage", "status", "role", "model", "summary", "timestamp")
              if isinstance(event.get(key), str)}
    result.update(run_id=run_id, timestamp=result.get("timestamp") or utc_now())
    if kind in {"controller.routed", "workflow.planned"}:
        # Persist only the displayed plan, never the user's full ticket or private writing instructions.
        ticket = event.get("task_ticket")
        if isinstance(ticket, dict):
            result["task_ticket"] = {key: value for key in ("chapter_no", "end_chapter_no")
                                     if type(value := ticket.get(key)) is int and value > 0}
        plan = event.get("dispatch_plan")
        if isinstance(plan, dict) and isinstance(plan.get("steps"), list):
            result["dispatch_plan"] = {"steps": [{key: step[key][:500] for key in ("role", "operation", "gate")
                if isinstance(step.get(key), str)} for step in plan["steps"] if isinstance(step, dict)]}
    metadata = event.get("metadata")
    if isinstance(metadata, dict):
        result["metadata"] = {key: value for key in
            ("chapter_no", "batch_id", "request_id", "attempt_id", "attempt", "phase", "elapsed_ms", "idle_ms",
             "event_count", "received_bytes", "content_chars", "reasoning_chars", "headers_ms",
             "first_event_ms", "last_event_ms", "finish_reason", "tail_interrupted", "error_type",
             "draft_effective_characters")
            if isinstance((value := metadata.get(key)), (str, int, float, bool)) and len(str(value)) <= 180}
        # 仅保留实测篇幅，重开对话也能说明交付缺口，不附带正文或推定合格结论。
        if kind == "model.output.invalid" and isinstance(metadata.get("validation_errors"), list):
            result["metadata"]["validation_errors"] = [
                {key: item[key][:180] for key in ("location", "type") if isinstance(item.get(key), str)}
                for item in metadata["validation_errors"][:8] if isinstance(item, dict)]
    return result


def _owner_process_alive(owner_id: str) -> bool | None:
    """尽力判断同一台电脑上的引擎进程是否仍在运行，不增加运行依赖。"""

    match = re.fullmatch(r"server-(\d+)-[0-9a-f]+", str(owner_id))
    if not match:
        return None
    pid = int(match.group(1))
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            # Access denied does not prove the process has exited. Only the
            # invalid-PID result is safe to classify as dead.
            return False if ctypes.get_last_error() == 87 else None
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return None
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return None
    return True


# 只存放经实际正文核验过的摘要值和字数，不持有原文、路径或书籍状态。
_CHARACTER_COUNTS: dict[str, int] = {}
_CHARACTER_LOCK = Lock()


def _verified_character_count(content: str | None, digest: str) -> int | None:
    """每次先核实际内容。手改即失效，缓存只节省未变正文的重复字符扫描。"""
    if content is None or content_hash(content) != digest:
        return None
    cached = _CHARACTER_COUNTS.get(digest)
    if cached is not None:
        return cached
    count = effective_character_count(content)
    with _CHARACTER_LOCK:
        if digest not in _CHARACTER_COUNTS and len(_CHARACTER_COUNTS) >= 8192:
            _CHARACTER_COUNTS.pop(next(iter(_CHARACTER_COUNTS)))
        _CHARACTER_COUNTS[digest] = count
    return count


class StudioService:
    def __init__(self, project: InkFlowProject):
        self.project = project
        self.db = StudioDatabase(project.internal / "studio.db")

    def dashboard(self) -> dict[str, Any]:
        """按章核对当前内容，统计有效字数与连续正史进度，保留界面需要的目录字段。"""
        brief = self.project.db.get_brief()
        plan = self.project.db.get_current_plan_bundle()
        total_characters = written_characters = written = written_through = 0
        accepted_numbers = set()
        chapter_catalog = []
        counts = Counter()
        with self.project.db.connect() as connection:
            # 流式处理，只保留界面字段，避免为一次进度刷新将整本正文驻留到返回时。
            has_text = any(row["name"] == "content_text" for row in connection.execute("PRAGMA table_info(chapters)"))
            body = "content_text" if has_text else "NULL"
            for chapter in connection.execute(f"""SELECT chapter_no,status,title,version,path,content_hash,
                    {body} AS content_text FROM chapters ORDER BY chapter_no"""):
                number = int(chapter["chapter_no"])
                counts[chapter["status"]] += 1
                # 丢弃记录保留在审计中，不再作为当前文件或写作进度展示。
                if chapter["status"] == "discarded":
                    continue
                chapter_catalog.append({"id": chapter["path"], "relative_path": chapter["path"], "kind": "chapter",
                    "label": f"第 {number} 章", "is_current": True,
                    **{key: chapter[key] for key in ("chapter_no", "status", "title", "version")}})
                characters = _verified_character_count(chapter["content_text"], chapter["content_hash"])
                if characters is None:
                    path = self.project.root / chapter["path"]
                    if path.is_file():
                        characters = _verified_character_count(path.read_text(encoding="utf-8"), chapter["content_hash"])
                if characters:
                    written += 1
                    written_characters += characters
                    written_through = number
                    if chapter["status"] == "accepted":
                        total_characters += characters
                        accepted_numbers.add(number)
        accepted_through = 0
        while accepted_through + 1 in accepted_numbers:
            accepted_through += 1
        from .planning_pipeline import load_active_planning
        chapter_outline: dict[str, Any] = {"volumes": [], "cards": [], "state": "unplanned"}
        try:
            active = load_active_planning(self.project)
            if active:
                chapter_outline = {
                    "state": "active",
                    "revision_no": active[0].get("revision_no", 1),
                    "volumes": [{key: getattr(volume, key) for key in
                                 ("volume_no", "title", "chapter_start", "chapter_end")} for volume in active[1].volumes],
                    "cards": [{"chapter_no": card.chapter_no, "title_working": card.title} for card in active[3].chapters],
                }
        except (ProjectError, ValidationGateError, OSError, ValueError):
            # Never show obsolete ranges as a current plan when source verification fails.
            chapter_outline["state"] = "needs_attention"
        threads = self.project.db.open_threads()
        from .story_promises import thread_catalog
        catalog = thread_catalog(self.project, plan, include_plans=chapter_outline["state"] != "needs_attention")
        status = self.project.db.project_status(chapter_counts=dict(counts), open_thread_count=len(threads))
        return {
            "project_id": self.project.project_id,
            "root": str(self.project.root),
            "recovery_warnings": self.project.recovery_warnings,
            "brief": brief.model_dump(mode="json"),
            "status": status,
            "chapter_catalog": chapter_catalog,
            "current_plan": (
                {
                    "volume": plan.current_volume.model_dump(mode="json"),
                    "arc": plan.current_arc.model_dump(mode="json"),
                }
                if plan
                else None
            ),
            "facts": self.project.db.current_facts(),
            "threads": threads,
            "thread_catalog": catalog,
            "bible_entries": self.db.list_bible_entries(),
            "accepted_characters": total_characters,
            "chapter_outline": chapter_outline,
            "written_characters": written_characters,
            "chapter_progress": {
                "written": written,
                "awaiting_review": written - len(accepted_numbers),
                "accepted": len(accepted_numbers),
                "written_through": written_through,
                "accepted_through": accepted_through,
            },
            "quality_hold": self.project.latest_accepted_quality_hold(),
            "planning_impact": self.project.db.planning_source_impact(),
            "pending_planning_publication": {
                key: pending.get(key) for key in ("run_id", "anchor", "end")
            } if isinstance((pending := self.project.db.get_metadata("pending_planning_publication", {})), dict)
            and pending.get("run_id") else None,
        }

    def workspace_view(self, *, previous_tree: str = "", previous_dashboard: str = "") -> dict[str, Any]:
        """一次生成进度和目录。只省去未变视图的传输，不沿用旧文件元数据或业务判断。"""
        dashboard = self.dashboard()
        tree = self.tree(chapter_catalog=dashboard["chapter_catalog"])
        result = {}
        for name, view, previous in (("dashboard", dashboard, previous_dashboard), ("tree", tree, previous_tree)):
            revision = content_hash(json_dumps(view, indent=None))
            result[f"{name}_revision"] = revision
            if revision != previous:
                result[name] = view
        return result

    def tree(self, *, chapter_catalog: list[dict] | None = None) -> dict[str, Any]:
        """目录独立请求只取一次元数据；联合刷新沿用本次仪表盘的同版记录。"""
        if chapter_catalog is None:
            with self.project.db.connect() as connection:
                chapter_catalog = [dict(row) for row in connection.execute(
                    "SELECT chapter_no,status,title,version,path AS relative_path FROM chapters WHERE status != 'discarded'")]
        records = {item["chapter_no"]: item for item in chapter_catalog}
        items: list[dict[str, Any]] = []
        for name, label, kind in (
            ("BOOK.md", "书籍设定", "book"),
            ("OUTLINE.md", "全书大纲", "plan"),
            ("STORY_DETAIL.md", "剧情细纲", "plan"),
            ("RECENT_PLAN.md", "近期章节规划", "plan"),
            ("PLAN.md", "近期计划", "plan"),
            ("STATE.md", "正史状态", "state"),
            ("DIALOGUE.md", "对话记录", "dialogue"),
        ):
            path = self.project.root / name
            if path.is_file():
                items.append(self._tree_file(path, label=label, kind=kind))

        chapters: list[dict[str, Any]] = []
        for path in sorted((self.project.root / "chapters").glob("*.md")):
            match = re.search(r"chapter_(\d+)", path.name)
            chapter_no = int(match.group(1)) if match else None
            record = records.get(chapter_no) if chapter_no else None
            label = f"第 {chapter_no} 章" if chapter_no else path.stem
            if path.name.endswith(".draft.md"):
                label += " · 草稿"
            elif record and record.get("status") == "accepted":
                label += " · 正史"
            chapters.append(
                self._tree_file(
                    path,
                    label=label,
                    kind="chapter",
                    extra={"chapter_no": chapter_no, "status": (record or {}).get("status", "file"),
                           "title": (record or {}).get("title"), "version": (record or {}).get("version"),
                           "is_current": bool(record and path == self.project.root / record["relative_path"])},
                )
            )

        planning_dir = self.project.root / "planning"
        planning = (
            [self._tree_file(path, label=path.stem, kind="planning") for path in sorted(planning_dir.glob("*.md"))]
            if planning_dir.is_dir()
            else []
        )
        return {
            "project_id": self.project.project_id,
            "root": str(self.project.root),
            "items": items,
            "groups": [
                {"id": "chapters", "label": "章节", "items": chapters},
                {"id": "planning", "label": "规划判断", "items": planning},

            ],
        }

    def read_document(self, relative_path: str) -> dict[str, Any]:
        relative_path = self.project.resolve_user_path(relative_path).relative_to(self.project.root).as_posix()
        path = self.project.resolve_user_path(relative_path)
        if not path.is_file():
            raise ProjectError(f"文件不存在：{relative_path}")
        content = path.read_text(encoding="utf-8")
        digest = content_hash(content)
        annotations = self._reanchor_annotations(relative_path, content, digest)
        protection = self._document_protection(relative_path)
        return {
            "relative_path": relative_path.replace("\\", "/"),
            "content": content,
            "content_hash": digest,
            "statistics": text_statistics(content),
            "annotations": annotations,
            "versions": self.db.list_versions(relative_path.replace("\\", "/"), 20),
            **protection,
        }

    def save_document(
        self,
        relative_path: str,
        content: str,
        *,
        expected_hash: str | None,
        source: str = "desktop_manual",
    ) -> dict[str, Any]:
        with project_write_lock_sync(self.project.root):
            return self._save_document_unlocked(
                relative_path,
                content,
                expected_hash=expected_hash,
                source=source,
            )

    def delete_document(self, relative_path: str, *, expected_hash: str) -> dict[str, Any]:
        """Move one unchanged, non-canon file to the project recovery area."""
        relative = self.project.resolve_user_path(relative_path).relative_to(self.project.root).as_posix()
        with project_write_lock_sync(self.project.root):
            candidate = self.project.root / relative_path
            if candidate.is_symlink():
                raise ProjectError("符号链接不能从文档工作区删除。")
            path = self.project.resolve_user_path(relative)
            if not path.is_file():
                raise ProjectError("这里只能删除单个普通文件，文件夹请逐项处理。")
            actual_hash = content_hash(path.read_text(encoding="utf-8"))
            if not expected_hash or actual_hash != expected_hash:
                raise ValidationGateError("文件在预览后发生变化，未删除。请重新打开后再操作。")
            protection = self._document_protection(relative)
            if protection["read_only"]:
                raise ValidationGateError("已接受的正史正文不能按普通文件删除；请先走正史修订/分支流程，避免数据库仍把它当作当前事实。")
            chapter_no = _chapter_number_from_path(relative) if relative.endswith(".draft.md") else None
            chapter = self.project.db.get_chapter(chapter_no) if chapter_no else None
            if chapter and chapter.get("status") == "accepted":
                raise ValidationGateError("该章节已经进入正史，普通文件删除不会改变正史状态。请从正史修订流程处理。")
            if chapter and str(chapter.get("path") or "").replace("\\", "/") != relative:
                raise ValidationGateError("该文件不是章节记录当前指向的草稿，未删除以免影响另一份草稿。")
            result = self.project._delete_file_locked(relative, permanent=False)
            if chapter_no and chapter and chapter.get("status") == "draft":
                if not self.project.db.mark_draft_discarded(chapter_no, relative, actual_hash):
                    self.project.restore_document(str(result["trash_id"]), expected_hash=actual_hash)
                    raise ValidationGateError("章节草稿记录刚刚变化，文件已恢复原位；请刷新后重试。")
            return {**result, "relative_path": relative, "document_hash": actual_hash}

    def _save_document_unlocked(
        self,
        relative_path: str,
        content: str,
        *,
        expected_hash: str | None,
        source: str = "desktop_manual",
    ) -> dict[str, Any]:
        relative = self.project.resolve_user_path(relative_path).relative_to(self.project.root).as_posix()
        path = self.project.resolve_user_path(relative)
        old_content = path.read_text(encoding="utf-8") if path.is_file() else ""
        old_hash = content_hash(old_content)
        if expected_hash and expected_hash != old_hash:
            raise ValidationGateError("文件已被其他操作修改。请重新载入并检查 Diff，墨流没有覆盖新内容。")
        if content_hash(content) == old_hash:
            return {"saved": True, "changed": False, "relative_path": relative, "content_hash": old_hash,
                    "statistics": text_statistics(content), "annotations": self._reanchor_annotations(relative, content, old_hash)}
        protection = self._document_protection(relative)
        if protection["read_only"]:
            proposal = self.db.capture_version(
                relative,
                content,
                parent_hash=old_hash,
                source="accepted_chapter_revision_proposal",
                applied=False,
            )
            from .manual_edits import ManualEditsService
            manual_job = ManualEditsService(self.project).mark_saved(relative, content, old_hash, source=source, applied=False)
            return {
                "saved": False,
                "manual_review": manual_job,
                "proposal": proposal,
                "gate": protection["reason"],
                "requires_canon_revision": True,
            }
        chapter_no = _chapter_number_from_path(relative)
        chapter = self.project.db.get_chapter(chapter_no) if chapter_no else None
        if chapter and relative.endswith(".draft.md") and chapter.get("status") == "accepted":
            raise ValidationGateError("这一章已经进入正史，不能另存同章草稿覆盖记录；请从正文修订入口建立提案。")
        if old_content:
            self.db.capture_version(
                relative,
                old_content,
                parent_hash=None,
                source=f"before:{source}",
                applied=True,
            )
        atomic_write_text(path, content)
        if chapter_no and relative.endswith(".draft.md"):
            title = _title_from_document(content, chapter_no)
            self.project.db.upsert_draft(chapter_no, title, relative, content)
        current_hash = content_hash(content)
        from .manual_edits import ManualEditsService
        manual = ManualEditsService(self.project)
        manual_job = (manual.mark_saved(relative, content, old_hash, source=source)
                      if source.startswith(("desktop_manual", "upload", "external", "story_setting", "mcp_editor")) else None)
        if manual_job is None:
            manual.note_engine_write(relative, content)
        return {
            "saved": True, "changed": True, "manual_review": manual_job,
            "relative_path": relative,
            "content_hash": current_hash,
            "statistics": text_statistics(content),
            "annotations": self._reanchor_annotations(relative, content, current_hash),
        }

    def create_annotation(
        self,
        relative_path: str,
        start_offset: int,
        end_offset: int,
        comment: str,
    ) -> dict[str, Any]:
        with project_write_lock_sync(self.project.root):
            return self._create_annotation_unlocked(relative_path, start_offset, end_offset, comment)

    def _create_annotation_unlocked(
        self,
        relative_path: str,
        start_offset: int,
        end_offset: int,
        comment: str,
    ) -> dict[str, Any]:
        relative = self.project.resolve_user_path(relative_path).relative_to(self.project.root).as_posix()
        path = self.project.resolve_user_path(relative)
        if not path.is_file():
            raise ProjectError(f"文件不存在：{relative}")
        content = path.read_text(encoding="utf-8")
        if not (0 <= start_offset < end_offset <= len(content)):
            raise ProjectError("批注选区超出正文范围。")
        quote = content[start_offset:end_offset]
        if not quote.strip():
            raise ProjectError("不能给空白内容添加批注。")
        if not comment.strip():
            raise ProjectError("批注内容不能为空。")
        return self.db.create_annotation(
            relative_path=relative,
            document_hash=content_hash(content),
            start_offset=start_offset,
            end_offset=end_offset,
            quote=quote,
            comment=comment.strip(),
        )

    def set_annotation_status(self, annotation_id: str, status: str) -> dict[str, Any]:
        with project_write_lock_sync(self.project.root):
            return self.db.set_annotation_status(annotation_id, status)

    def upsert_scene_note(self, chapter_no: int, scene_no: int, data: dict[str, Any]) -> dict[str, Any]:
        with project_write_lock_sync(self.project.root):
            return self.db.upsert_scene_note(chapter_no, scene_no, data)

    def upsert_bible_entry(self, **kwargs: Any) -> dict[str, Any]:
        with project_write_lock_sync(self.project.root):
            return self.db.upsert_bible_entry(**kwargs)

    def search(self, query: str, limit: int = 100) -> dict[str, Any]:
        needle = query.strip()
        if not needle:
            raise ProjectError("搜索内容不能为空。")
        candidates: list[Path] = []
        for name in ("BOOK.md", "OUTLINE.md", "STORY_DETAIL.md", "PLAN.md", "STATE.md", "DIALOGUE.md"):
            path = self.project.root / name
            if path.is_file():
                candidates.append(path)
        for directory in ("chapters", "reviews", "planning"):
            folder = self.project.root / directory
            if folder.is_dir():
                candidates.extend(sorted(folder.glob("*.md")))
        matches: list[dict[str, Any]] = []
        folded = needle.casefold()
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for line_no, line in enumerate(text.splitlines(), 1):
                at = line.casefold().find(folded)
                if at < 0:
                    continue
                matches.append(
                    {
                        "relative_path": path.relative_to(self.project.root).as_posix(),
                        "line": line_no,
                        "column": at + 1,
                        "preview": line.strip()[:300],
                    }
                )
                if len(matches) >= max(1, min(limit, 500)):
                    return {"query": needle, "matches": matches, "truncated": True}
        return {"query": needle, "matches": matches, "truncated": False}

    def chapter_workspace(self, chapter_no: int) -> dict[str, Any]:
        card = self.project.db.get_chapter_card(chapter_no)
        record = self.project.db.get_chapter(chapter_no)
        review_record = self.project.db.latest_review_record(chapter_no)
        artifacts = self.project.db.list_agent_artifacts(chapter_no=chapter_no, limit=30)
        current_version = int(record["version"]) if record else None
        current_notes = version_notes(self.project, chapter_no)
        current_context_manifest = next(
            (
                item
                for item in artifacts
                if item.get("artifact_type") == "writer_context_manifest"
                and int(item.get("chapter_version") or 0) == int(current_version or 0)
            ),
            None,
        )
        review = None
        if review_record:
            review = {
                "chapter_version": review_record["chapter_version"],
                "path": review_record["path"],
                "report": review_record["report"].model_dump(mode="json"),
                "matches_current_version": review_record["chapter_version"] == current_version,
                "matches_writer_notes": review_record["report"].writer_notes_hash == notes_hash(current_notes),
            }
        accepted_intent = approved_notes(self.project, chapter_no)
        return {
            "chapter_no": chapter_no,
            "card": card,
            "record": record,
            "review": review,
            "hook_note": accepted_intent.get("hook_note") or current_notes.get("hook_note"),
            "writer_intent": accepted_intent,
            "scene_blueprint": current_notes.get("scene_blueprint"),
            "context_manifest": current_context_manifest["data"] if current_context_manifest else None,
            "context_pins": self.db.list_context_pins(chapter_no),
            "can_accept": bool(
                record
                and record.get("status") == "draft"
                and review
                and review["matches_current_version"]
                and review["matches_writer_notes"]
                and review["report"].get("verdict") == "pass"
            ),
            "active_preferences": self.project.db.effective_preferences(),
            "scene_notes": self.db.scene_notes(chapter_no),
            "inherited_facts": self.project.db.current_facts(),
            "open_threads": self.project.db.open_threads(),
        }

    def _document_protection(self, relative_path: str) -> dict[str, Any]:
        relative_path = self.project.resolve_user_path(relative_path).relative_to(self.project.root).as_posix()
        chapter_no = _chapter_number_from_path(relative_path)
        if chapter_no and relative_path.endswith(f"chapter_{chapter_no:05d}.md"):
            record = self.project.db.get_chapter(chapter_no)
            if record and record.get("status") == "accepted":
                return {
                    "read_only": True,
                    "reason": (
                        "这是已进入正史的正文。修改内容已保存为未应用提案；"
                        "请先进行影响预览和检查点，再由 Writer 修订、Reviewer 重审并重新验收。"
                    ),
                }
        return {"read_only": False, "reason": ""}

    def _reanchor_annotations(
        self,
        relative_path: str,
        content: str,
        document_hash: str,
    ) -> list[dict[str, Any]]:
        annotations = self.db.list_annotations(relative_path)
        for item in annotations:
            if item["status"] not in {"open", "orphaned"}:
                continue
            start = int(item["start_offset"])
            end = int(item["end_offset"])
            if item["document_hash"] == document_hash and content[start:end] == item["quote"]:
                continue
            positions = [match.start() for match in re.finditer(re.escape(item["quote"]), content)]
            if positions:
                new_start = min(positions, key=lambda value: abs(value - start))
                new_end = new_start + len(item["quote"])
                self.db.update_annotation_anchor(
                    item["annotation_id"],
                    document_hash=document_hash,
                    start_offset=new_start,
                    end_offset=new_end,
                    status="open",
                )
                item.update(
                    {
                        "document_hash": document_hash,
                        "start_offset": new_start,
                        "end_offset": new_end,
                        "status": "open",
                    }
                )
            else:
                self.db.update_annotation_anchor(
                    item["annotation_id"],
                    document_hash=document_hash,
                    start_offset=start,
                    end_offset=end,
                    status="orphaned",
                )
                item.update({"document_hash": document_hash, "status": "orphaned"})
        return annotations

    def _tree_file(
        self,
        path: Path,
        *,
        label: str,
        kind: str,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        item = {
            "id": path.relative_to(self.project.root).as_posix(),
            "label": label,
            "kind": kind,
            "relative_path": path.relative_to(self.project.root).as_posix(),
            "modified_at": path.stat().st_mtime,
        }
        if extra:
            item.update(extra)
        return item


def text_statistics(content: str) -> dict[str, Any]:
    paragraphs = [item for item in re.split(r"\n\s*\n", content) if item.strip()]
    dialogue_matches = re.findall(r"“([^”]+)”|「([^」]+)」|\"([^\"\n]+)\"", content)
    dialogue_text = "".join("".join(group) for group in dialogue_matches)
    dialogue_characters = len(re.findall(r"[\u3400-\u9fffA-Za-z0-9]", dialogue_text))
    characters = effective_character_count(content)
    return {
        "characters": characters,
        "raw_characters": len(content),
        "paragraphs": len(paragraphs),
        "dialogue_segments": len(dialogue_matches),
        "dialogue_ratio": round(dialogue_characters / characters, 4) if characters else 0,
        "estimated_reading_minutes": max(1, math.ceil(characters / 500)) if characters else 0,
    }


def _chapter_number_from_path(relative_path: str) -> int | None:
    match = re.fullmatch(r"chapters/chapter_(\d{5})(?:\.draft)?\.md", relative_path.replace("\\", "/"))
    return int(match.group(1)) if match else None


def _title_from_document(content: str, chapter_no: int) -> str:
    first = next((line.strip() for line in content.splitlines() if line.strip()), "")
    first = re.sub(r"^#+\s*", "", first)
    first = re.sub(rf"^第\s*{chapter_no}\s*章\s*[:：—-]?\s*", "", first)
    return first or f"第 {chapter_no} 章"
