from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from .errors import ProjectError, ValidationGateError
from .project import InkFlowProject
from .render import render_state
from .utils import atomic_write_bytes, atomic_write_json, atomic_write_text, content_hash, json_dumps, safe_filename, utc_now


_CHECKPOINT_ID = re.compile(r"^cp-[0-9A-Za-zT]+-[0-9a-f]{8}$")
_TOP_LEVEL_FILES = ("BOOK.md", "PLAN.md", "STATE.md")
_MANAGED_DIRS = ("chapters", "reviews")


class CheckpointService:
    """Consistent SQLite + managed Markdown snapshots with branch-preserving restore."""

    # 对话撤回共用恢复日志及安全点，但快照与手动检查点分开保管。
    turn_conversation: str | None = None

    def __init__(self, project: InkFlowProject):
        self.project = project
        self.root = (project.internal / "checkpoints").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.current_path = self.root / "current.json"
        self.history_path = self.root / "history.jsonl"
        self.lock_path = self.root / "restore.lock"
        self.journal_path = self.root / "restore-in-progress.json"

    def create(
        self,
        *,
        label: str,
        reason: str,
        advance: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        checkpoint_id = self._new_checkpoint_id(now)
        current = self._read_json(self.current_path, {})
        parent_id = current.get("checkpoint_id")
        branch_id = str(current.get("branch_id") or "main")
        temp_dir = (self.root / f".tmp-{uuid.uuid4().hex}").resolve()
        final_dir = (self.root / checkpoint_id).resolve()
        if not temp_dir.is_relative_to(self.root) or not final_dir.is_relative_to(self.root):
            raise ProjectError("检查点路径越界。")
        temp_dir.mkdir(parents=True, exist_ok=False)
        try:
            database_path = temp_dir / "inkflow.db"
            self._backup_database(database_path)
            file_records: list[dict[str, Any]] = []
            for source, relative in self._managed_files():
                destination = temp_dir / "files" / Path(relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
                raw = destination.read_bytes()
                file_records.append(
                    {"path": relative, "sha256": content_hash(raw), "size": len(raw)}
                )
            file_records.extend(
                self._snapshot_missing_accepted_projections(
                    database_path,
                    temp_dir / "files",
                    {item["path"] for item in file_records},
                )
            )
            database_raw = database_path.read_bytes()
            status = self.project.db.project_status()
            manifest = {
                "schema_version": 1,
                "checkpoint_id": checkpoint_id,
                "parent_id": parent_id,
                "branch_id": branch_id,
                "created_at": now,
                "label": label.strip()[:200] or "未命名检查点",
                "reason": reason.strip()[:100] or "manual",
                "boundary_chapter": self.project.db.latest_accepted_chapter_no(),
                "status": status,
                "database": {
                    "path": "inkflow.db",
                    "sha256": content_hash(database_raw),
                    "size": len(database_raw),
                },
                "files": sorted(file_records, key=lambda item: item["path"]),
            }
            manifest["state_hash"] = content_hash(json_dumps(manifest, indent=None))
            atomic_write_json(temp_dir / "manifest.json", manifest)
            os.replace(temp_dir, final_dir)
            if advance:
                self._write_current(checkpoint_id, branch_id, restored_from=None)
            self._append_history(
                {
                    "event": "checkpoint_created",
                    "checkpoint_id": checkpoint_id,
                    "parent_id": parent_id,
                    "branch_id": branch_id,
                    "created_at": now,
                    "reason": manifest["reason"],
                }
            )
            return self._summary(manifest)
        except Exception:
            if temp_dir.exists() and temp_dir.is_relative_to(self.root):
                shutil.rmtree(temp_dir)
            raise

    def _snapshot_missing_accepted_projections(
        self,
        database_path: Path,
        files_root: Path,
        recorded_paths: set[str],
    ) -> list[dict[str, Any]]:
        """Make a new checkpoint complete even if a committed Markdown view is late."""

        added: list[dict[str, Any]] = []
        with closing(sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)) as snapshot:
            snapshot.row_factory = sqlite3.Row
            try:
                rows = snapshot.execute(
                    "SELECT path, content_hash, content_text FROM chapters WHERE status='accepted'"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such column: content_text" not in str(exc):
                    raise
                rows = []  # Legacy database: its accepted text exists only in Markdown.
            for row in rows:
                relative = self._validate_managed_relative(str(row["path"]))
                if not relative.startswith("chapters/"):
                    raise ProjectError(f"已接受章节的正文路径不在 chapters 目录：{relative}")
                if relative in recorded_paths:
                    continue
                content = row["content_text"]
                if content is None or content_hash(str(content)) != row["content_hash"]:
                    raise ProjectError(f"检查点缺少 {relative}，数据库也没有可校验的正史正文。")
                destination = files_root / Path(relative)
                raw = str(content).encode("utf-8")
                atomic_write_bytes(destination, raw)
                added.append({"path": relative, "sha256": content_hash(raw), "size": len(raw)})
                recorded_paths.add(relative)
        return added

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        manifests: list[dict[str, Any]] = []
        for directory in self.root.iterdir():
            if not directory.is_dir() or not _CHECKPOINT_ID.fullmatch(directory.name):
                continue
            path = directory / "manifest.json"
            if not path.is_file():
                continue
            try:
                manifests.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
        manifests.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
        return [self._summary(item) for item in manifests[: max(1, min(limit, 500))]]

    def resolve(self, checkpoint_id: str | None = None, boundary_chapter: int | None = None) -> str:
        if checkpoint_id:
            self._load_manifest(checkpoint_id)
            return checkpoint_id
        if boundary_chapter is None:
            raise ValidationGateError("请给出 checkpoint_id，或说明要回到哪一章已接受之后。")
        matches = [item for item in self.list(500) if item["boundary_chapter"] == boundary_chapter]
        if not matches:
            raise ValidationGateError(f"没有找到第 {boundary_chapter} 章已接受后的检查点。")
        return str(matches[0]["checkpoint_id"])

    def _isolated_acceptance_chapter(self, database_path: Path, manifest: dict[str, Any]) -> int | None:
        """Recognize one out-of-order acceptance while keeping later drafts intact."""
        boundary = int(manifest.get("boundary_chapter") or 0)
        with closing(sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)) as snapshot:
            target = snapshot.execute(
                "SELECT chapter_no,content_hash FROM chapters WHERE status='accepted' ORDER BY chapter_no"
            ).fetchall()
        if [row[0] for row in target] != list(range(1, boundary + 1)):
            return None
        accepted = self.project.db.accepted_chapters()
        if len(accepted) != boundary + 1 or [item["chapter_no"] for item in accepted[:boundary]] != list(range(1, boundary + 1)):
            return None
        isolated = accepted[-1]
        chapter_no = int(isolated["chapter_no"])
        if chapter_no <= boundary + 1 or isolated["path"] != f"chapters/chapter_{chapter_no:05d}.md":
            return None
        with self.project.db.connect() as connection:
            patch_row = connection.execute(
                "SELECT data_json FROM memory_patches WHERE chapter_no=?", (chapter_no,)
            ).fetchone()
            if not patch_row:
                return None
            patch = json.loads(patch_row[0])
            if patch.get("operations"):
                return None
            events = [json.loads(row[0]) for row in connection.execute(
                "SELECT value_json FROM metadata WHERE key LIKE 'memory.event:%'")]
            if any(event.get("before") for event in events if event.get("chapter_no") == chapter_no
                   and event.get("action") in {"add", "replace"}):
                return None
            touched_threads = {item["thread_id"] for item in patch.get("threads", [])}
            for index, item in enumerate(accepted[:boundary]):
                if item["content_hash"] == target[index][1]:
                    continue
                previous_patch = connection.execute(
                    "SELECT data_json FROM memory_patches WHERE chapter_no=?", (item["chapter_no"],)
                ).fetchone()
                if not previous_patch or touched_threads.intersection(
                    entry["thread_id"] for entry in json.loads(previous_patch[0]).get("threads", [])
                ):
                    return None
        final = self.project.root / isolated["path"]
        draft = self.project.root / "chapters" / f"chapter_{chapter_no:05d}.draft.md"
        state_path = self.project.root / "STATE.md"
        if (draft.exists() or not final.is_file()
                or content_hash(final.read_text(encoding="utf-8")) != isolated["content_hash"]
                or not state_path.is_file()
                or content_hash(state_path.read_text(encoding="utf-8")) != content_hash(render_state(
                    self.project.db.current_facts(), self.project.db.open_threads(), self.project.db.project_status()))):
            return None
        return chapter_no

    def preview_restore(self, checkpoint_id: str) -> dict[str, Any]:
        """校验快照与当前受管文件，区分恢复、替换和需要移入回收区的新增内容。"""
        manifest = self._load_manifest(checkpoint_id, validate=True)
        current_records = {
            relative: {"sha256": content_hash(path.read_bytes()), "size": path.stat().st_size}
            for path, relative in self._managed_files()
        }
        target_records = {item["path"]: item for item in manifest["files"]}
        current_paths = set(current_records)
        target_paths = set(target_records)
        reproject_from_database: list[str] = []
        database_path = self.root / checkpoint_id / "inkflow.db"
        # A checkpoint taken during acceptance can have the canonical SQLite
        # chapter before its Markdown projection. Show that distinction in
        # the preview instead of implying an accepted chapter will disappear.
        with closing(sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)) as snapshot:
            snapshot.row_factory = sqlite3.Row
            try:
                accepted_rows = snapshot.execute(
                    "SELECT path, content_hash, content_text FROM chapters "
                    "WHERE status='accepted' AND content_text IS NOT NULL"
                ).fetchall()
            except sqlite3.OperationalError:
                accepted_rows = []  # A legacy snapshot may predate canonical text.
            for row in accepted_rows:
                relative = self._validate_managed_relative(str(row["path"]))
                if relative not in target_paths and content_hash(str(row["content_text"])) == row["content_hash"]:
                    reproject_from_database.append(relative)
        create_paths = sorted(target_paths - current_paths)
        remove_paths = sorted(current_paths - target_paths)
        overwrite_paths = sorted(
            path
            for path in current_paths & target_paths
            if current_records[path]["sha256"] != target_records[path]["sha256"]
        )
        unchanged = len(current_paths & target_paths) - len(overwrite_paths)
        fingerprint_payload = {
            "status": self.project.db.project_status(),
            "files": current_records,
            "current": self._read_json(self.current_path, {}),
        }
        fingerprint = content_hash(json_dumps(fingerprint_payload, indent=None))
        confirmation_token = content_hash(f"restore:{checkpoint_id}:{fingerprint}")[:24]
        # 按对话撤回必须一并还原新增文件和设定，不走只撤销单次验收的优化路径。
        isolated_chapter = None if self.turn_conversation else self._isolated_acceptance_chapter(database_path, manifest)
        if isolated_chapter is not None:
            final = f"chapters/chapter_{isolated_chapter:05d}.md"
            draft = f"chapters/chapter_{isolated_chapter:05d}.draft.md"
            return {
                "checkpoint": self._summary(manifest),
                "current_status": self.project.db.project_status(),
                "target_status": {**self.project.db.project_status(), "chapters": {
                    **self.project.db.project_status()["chapters"],
                    "accepted": manifest["status"]["chapters"]["accepted"],
                    "draft": self.project.db.project_status()["chapters"].get("draft", 0) + 1,
                }},
                "impact": {"create": [draft], "overwrite": ["STATE.md"],
                           "remove_to_recoverable_trash": [final],
                           "reproject_from_database": [], "unchanged": len(current_paths) - 2},
                "confirmation_token": confirmation_token,
                "recovery_mode": "isolated_acceptance",
                "isolated_chapter_no": isolated_chapter,
                "instruction": "仅撤销越章误验收并恢复该章草稿；其余草稿、规划和审查记录保留。",
            }
        return {
            "checkpoint": self._summary(manifest),
            "current_status": self.project.db.project_status(),
            "target_status": manifest["status"],
            "impact": {
                "create": create_paths,
                "overwrite": overwrite_paths,
                "remove_to_recoverable_trash": remove_paths,
                "reproject_from_database": sorted(reproject_from_database),
                "unchanged": unchanged,
            },
            "confirmation_token": confirmation_token,
            "instruction": (
                "确认后会先为当前状态创建安全检查点，再恢复目标快照并开启新分支；"
                "请把 checkpoint_id 与 confirmation_token 一并提交。"
            ),
        }

    def restore(self, checkpoint_id: str, confirmation_token: str) -> dict[str, Any]:
        return self._restore(checkpoint_id, confirmation_token)

    def _restore_isolated_acceptance(self, checkpoint_id: str, chapter_no: int) -> dict[str, Any]:
        """Undo one proven out-of-order commit without discarding later draft work."""
        self._acquire_lock(checkpoint_id)
        safety: dict[str, Any] | None = None
        try:
            manifest = self._load_manifest(checkpoint_id, validate=True)
            snapshot_path = self.root / checkpoint_id / "inkflow.db"
            if self._isolated_acceptance_chapter(snapshot_path, manifest) != chapter_no:
                raise ValidationGateError("误验收状态已变化，请重新预览回退。")
            safety = self.create(label=f"撤销第 {chapter_no} 章误验收前安全点",
                                 reason=f"pre_isolated_recovery:{chapter_no}", advance=True)
            stamp = utc_now().replace("+00:00", "Z").replace(":", "").replace("-", "")
            trash_dir = (self.project.internal / "trash" / f"{stamp}-isolated-accept-{chapter_no}").resolve()
            trash_dir.mkdir(parents=True, exist_ok=False)
            atomic_write_json(self.journal_path, {
                "checkpoint_id": checkpoint_id, "safety_checkpoint_id": safety["checkpoint_id"],
                "trash_dir": str(trash_dir), "started_at": utc_now(),
            })
            content = self.project.db.canonical_chapter_content(chapter_no)
            if content is None:
                raise ProjectError("误验收正文缺少可校验的数据库原文。")
            final = self.project.root / "chapters" / f"chapter_{chapter_no:05d}.md"
            draft = self.project.root / "chapters" / f"chapter_{chapter_no:05d}.draft.md"
            state_path = self.project.root / "STATE.md"
            if draft.exists() or content_hash(final.read_text(encoding="utf-8")) != content_hash(content):
                raise ProjectError("误验收正文投影已变化，安全点已保留，未覆盖文件。")
            with closing(sqlite3.connect(f"file:{snapshot_path.as_posix()}?mode=ro", uri=True)) as snapshot:
                snapshot.row_factory = sqlite3.Row
                with self.project.db.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    patch = json.loads(connection.execute(
                        "SELECT data_json FROM memory_patches WHERE chapter_no=?", (chapter_no,)
                    ).fetchone()[0])
                    for thread in patch.get("threads", []):
                        thread_id = thread["thread_id"]
                        row = snapshot.execute("SELECT * FROM plot_threads WHERE thread_id=?", (thread_id,)).fetchone()
                        connection.execute("DELETE FROM plot_threads WHERE thread_id=?", (thread_id,))
                        if row:
                            columns = list(row.keys())
                            connection.execute(
                                f"INSERT INTO plot_threads ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                                tuple(row),
                            )
                    for fact in patch.get("facts", []):
                        fact_id = fact["fact_id"]
                        connection.execute("DELETE FROM facts WHERE fact_id=? AND source_chapter=?", (fact_id, chapter_no))
                        connection.execute("DELETE FROM metadata WHERE key=?", ("memory.evidence:" + fact_id,))
                    event_rows = connection.execute(
                        "SELECT key,value_json FROM metadata WHERE key LIKE 'memory.event:%'"
                    ).fetchall()
                    for event in event_rows:
                        if json.loads(event["value_json"]).get("chapter_no") == chapter_no:
                            connection.execute("DELETE FROM metadata WHERE key=?", (event["key"],))
                    connection.execute("DELETE FROM memory_patches WHERE chapter_no=?", (chapter_no,))
                    connection.execute(
                        "UPDATE chapters SET status='draft',path=?,accepted_at=NULL WHERE chapter_no=? AND status='accepted'",
                        (f"chapters/chapter_{chapter_no:05d}.draft.md", chapter_no),
                    )
                    connection.execute(
                        "DELETE FROM learning_events WHERE event_type='accepted' AND chapter_no=?", (chapter_no,)
                    )
                    connection.execute(
                        "DELETE FROM collaboration_messages WHERE chapter_no=? AND message_type='memory_sync' "
                        "AND claim LIKE '%已进入正史%'", (chapter_no,)
                    )
                    connection.execute(
                        "UPDATE provisional_memory_patches SET status='invalidated',invalidation_reason=?,updated_at=? "
                        "WHERE chapter_no>=? AND status='active'",
                        (f"第 {chapter_no} 章误验收已撤销，后续临时记忆待重核", utc_now(), chapter_no),
                    )
                    connection.commit()
            archived = trash_dir / "files" / "chapters" / final.name
            archived.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(final, archived)
            os.replace(final, draft)
            atomic_write_text(state_path, render_state(
                self.project.db.current_facts(), self.project.db.open_threads(), self.project.db.project_status()))
            post = self.create(label=f"第 {chapter_no} 章误验收已撤销", reason=f"isolated_recovery:{chapter_no}")
            branch_id = f"branch-{stamp}-{uuid.uuid4().hex[:6]}"
            self._write_current(post["checkpoint_id"], branch_id, restored_from=safety["checkpoint_id"])
            self._append_history({"event": "isolated_acceptance_reverted", "chapter_no": chapter_no,
                                  "checkpoint_id": checkpoint_id, "safety_checkpoint_id": safety["checkpoint_id"],
                                  "branch_id": branch_id, "created_at": utc_now()})
            self.journal_path.unlink(missing_ok=True)
            return {"status": "restored", "chapter_no": chapter_no,
                    "safety_checkpoint_id": safety["checkpoint_id"],
                    "project_status": self.project.db.project_status(),
                    "next_action": f"第 {chapter_no} 章已恢复为草稿，其余草稿与规划保留。"}
        except Exception as exc:
            safety_id = safety["checkpoint_id"] if safety else "未创建"
            raise ProjectError(f"误验收撤销未完整完成；安全检查点={safety_id}，错误={exc}") from exc
        finally:
            self.lock_path.unlink(missing_ok=True)

    def _restore(
        self,
        checkpoint_id: str,
        confirmation_token: str,
        *,
        allow_pending_journal: bool = False,
    ) -> dict[str, Any]:
        """重新核对影响范围，先建安全点并写入恢复日志，再按快照还原创作内容。"""
        preview = self.preview_restore(checkpoint_id)
        if confirmation_token != preview["confirmation_token"]:
            raise ValidationGateError("确认码无效或当前项目在预览后已变化；请重新预览回退影响。")
        if not allow_pending_journal and self.journal_path.exists():
            raise ValidationGateError(
                f"发现未完成恢复日志：{self.journal_path}。"
                "上一次回退没有完成，之后的回退已被阻止；"
                "请在“检查点与分支式回退”点击“恢复到中断前的状态”，再重新预览回退。"
            )
        if preview.get("recovery_mode") == "isolated_acceptance":
            return self._restore_isolated_acceptance(checkpoint_id, int(preview["isolated_chapter_no"]))
        self._acquire_lock(checkpoint_id)
        safety: dict[str, Any] | None = None
        trash_dir: Path | None = None
        try:
            manifest = self._load_manifest(checkpoint_id, validate=True)
            safety = self.create(
                label=f"回退前安全点 · {manifest['label']}",
                reason=f"pre_restore:{checkpoint_id}",
                advance=True,
            )
            stamp = utc_now().replace("+00:00", "Z").replace(":", "").replace("-", "")
            trash_dir = (self.project.internal / "trash" / f"{stamp}-rollback-{checkpoint_id}").resolve()
            if not trash_dir.is_relative_to(self.project.internal / "trash"):
                raise ProjectError("回退回收目录越界。")
            trash_dir.mkdir(parents=True, exist_ok=False)
            atomic_write_json(
                self.journal_path,
                {
                    "checkpoint_id": checkpoint_id,
                    "safety_checkpoint_id": safety["checkpoint_id"],
                    "trash_dir": str(trash_dir),
                    "turn_conversation": self.turn_conversation,
                    "started_at": utc_now(),
                },
            )

            # 对话快照只移动受影响文件，避免无关章节整批改时间戳或重复占用回收区。
            changed = set(preview["impact"]["overwrite"] + preview["impact"]["remove_to_recoverable_trash"])
            for source, relative in self._managed_files():
                if self.turn_conversation and relative not in changed:
                    continue
                destination = trash_dir / "files" / Path(relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(destination))

            self._restore_database(self.root / checkpoint_id / "inkflow.db", trash_dir)
            # 旧版检查点可能来自更早的数据库结构（缺少后来新增的表）。
            # 先按当前结构补齐，再校验状态，否则旧清单会因为“no such table”而无法恢复。
            self.project.db.initialize()
            files_root = (self.root / checkpoint_id / "files").resolve()
            for record in manifest["files"]:
                relative = self._validate_managed_relative(str(record["path"]))
                source = (files_root / Path(relative)).resolve()
                if not source.is_relative_to(files_root):
                    raise ProjectError("检查点投影路径越界。")
                target = (self.project.root / Path(relative)).resolve()
                if not target.is_relative_to(self.project.root) or (
                    target.is_relative_to(self.project.internal) and not self.turn_conversation
                ):
                    raise ProjectError("恢复目标路径越界。")
                if self.turn_conversation and target.is_file() and content_hash(target.read_bytes()) == record["sha256"]:
                    continue
                atomic_write_bytes(target, source.read_bytes())

            # Older acceptance checkpoints can contain canonical SQLite prose
            # before the corresponding Markdown projection was finalized.
            # Materialize and hash-check those accepted files now, rather than
            # leaving the restored branch with a missing chapter until reopen.
            projection_warnings = self.project.recover_accepted_chapter_projections()

            restored_status = self.project.db.project_status()
            # 只比较清单里记录过的字段：旧检查点由更早的引擎写入，
            # 缺少后来新增的状态字段不应被判定为“恢复失败”。
            mismatched = {
                key: {"expected": expected, "actual": restored_status.get(key)}
                for key, expected in manifest["status"].items()
                if restored_status.get(key) != expected
            }
            if mismatched:
                raise ProjectError(
                    f"恢复后数据库状态不一致：{mismatched}"
                    f"（清单记录 {manifest['status']}，实际 {restored_status}）"
                )
            # A checkpoint can have been taken while the final acceptance
            # workflow was still marked running. If every chapter in that
            # saved batch is already accepted in the restored database, it is
            # a completed historical task, not a live task to resume later.
            pending = self.project.db.get_metadata("pending_creation_task")
            if isinstance(pending, dict) and pending.get("status") in {"running", "interrupted"}:
                intent = pending.get("intent")
                if isinstance(intent, dict) and intent.get("action") == "batch_draft_accept":
                    start = intent.get("chapter_no")
                    end = intent.get("end_chapter_no")
                    if isinstance(start, int) and isinstance(end, int) and 0 < start <= end:
                        accepted = self.project.db.accepted_chapter_numbers(start, end)
                        if accepted == list(range(start, end + 1)):
                            self.project.db.set_metadata("pending_creation_task", {
                                **pending,
                                "status": "completed",
                                "recovery_note": "恢复检查点时发现该批次全部章节已在正史，已关闭过期续跑入口。",
                            })
            branch_id = f"branch-{stamp}-{uuid.uuid4().hex[:6]}"
            self._write_current(checkpoint_id, branch_id, restored_from=safety["checkpoint_id"])
            self._append_history(
                {
                    "event": "checkpoint_restored",
                    "checkpoint_id": checkpoint_id,
                    "safety_checkpoint_id": safety["checkpoint_id"],
                    "branch_id": branch_id,
                    "created_at": utc_now(),
                    "trash_dir": str(trash_dir),
                }
            )
            self.journal_path.unlink(missing_ok=True)
            return {
                "status": "restored",
                "checkpoint": self._summary(manifest),
                "new_branch_id": branch_id,
                "safety_checkpoint_id": safety["checkpoint_id"],
                "recoverable_trash": str(trash_dir),
                "projection_warnings": projection_warnings,
                "project_status": restored_status,
                "next_action": f"从第 {int(manifest['boundary_chapter']) + 1} 章重新生成",
            }
        except Exception as exc:
            safety_id = safety["checkpoint_id"] if safety else "未创建"
            raise ProjectError(
                f"回退未完整完成；安全检查点={safety_id}，恢复日志={self.journal_path}，错误={exc}"
            ) from exc
        finally:
            self.lock_path.unlink(missing_ok=True)

    def pending_recovery(self) -> dict[str, Any] | None:
        """报告上一次未完成的回退；没有则返回 None。"""

        journal = self._read_json(self.journal_path, None)
        if not isinstance(journal, dict) or not journal:
            return None
        if journal.get("turn_conversation") and not self.turn_conversation:
            return TurnCheckpoints(self.project, journal["turn_conversation"]).pending_recovery()
        safety_id = str(journal.get("safety_checkpoint_id") or "")
        return {
            "failed_checkpoint_id": str(journal.get("checkpoint_id") or ""),
            "safety_checkpoint_id": safety_id,
            "trash_dir": str(journal.get("trash_dir") or ""),
            "started_at": str(journal.get("started_at") or ""),
            "safety_checkpoint_available": bool(safety_id)
            and (self.root / safety_id / "manifest.json").is_file(),
        }

    def recover_interrupted(self) -> dict[str, Any]:
        """收拾中断的回退：恢复到回退前创建的安全检查点并清理残留日志与锁。"""

        journal = self._read_json(self.journal_path, None)
        if not isinstance(journal, dict) or not journal:
            raise ValidationGateError("当前没有未完成的回退需要恢复。")
        if journal.get("turn_conversation") and not self.turn_conversation:
            return TurnCheckpoints(self.project, journal["turn_conversation"]).recover_interrupted()
        safety_id = str(journal.get("safety_checkpoint_id") or "")
        if not safety_id or not _CHECKPOINT_ID.fullmatch(safety_id):
            raise ProjectError("恢复日志缺少可用的安全检查点，无法自动回到中断前的状态。")
        self._load_manifest(safety_id)
        self._append_history(
            {
                "event": "restore_recovery_started",
                "failed_checkpoint_id": journal.get("checkpoint_id"),
                "safety_checkpoint_id": safety_id,
                "created_at": utc_now(),
            }
        )
        self.lock_path.unlink(missing_ok=True)
        preview = self.preview_restore(safety_id)
        result = self._restore(
            safety_id,
            preview["confirmation_token"],
            allow_pending_journal=True,
        )
        self._append_history(
            {
                "event": "restore_recovered",
                "safety_checkpoint_id": safety_id,
                "new_branch_id": result.get("new_branch_id"),
                "created_at": utc_now(),
            }
        )
        return {
            **result,
            "status": "recovered",
            "recovered_from": str(journal.get("checkpoint_id") or ""),
            "message": "已回到上一次回退中断前的状态；残留日志和锁已清理。",
        }

    def _managed_files(self) -> list[tuple[Path, str]]:
        result: list[tuple[Path, str]] = []
        for name in _TOP_LEVEL_FILES:
            path = self.project.root / name
            if path.is_file():
                result.append((path, name))
        for directory_name in _MANAGED_DIRS:
            directory = self.project.root / directory_name
            if not directory.exists():
                continue
            for path in sorted(directory.rglob("*")):
                if path.is_symlink():
                    raise ProjectError(f"检查点不接受符号链接：{path}")
                if path.is_file():
                    relative = path.relative_to(self.project.root).as_posix()
                    result.append((path, self._validate_managed_relative(relative)))
        return result

    @staticmethod
    def _validate_managed_relative(relative: str) -> str:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ProjectError(f"检查点包含不安全路径：{relative}")
        normalized = path.as_posix()
        if normalized in _TOP_LEVEL_FILES:
            return normalized
        if not any(normalized == name or normalized.startswith(f"{name}/") for name in _MANAGED_DIRS):
            raise ProjectError(f"检查点包含非托管路径：{relative}")
        return normalized

    def _backup_database(self, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.project.db.path)) as source, closing(
            sqlite3.connect(destination)
        ) as target:
            source.backup(target)
            target.commit()
            check = target.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise ProjectError(f"SQLite 检查点完整性校验失败：{check}")

    def _restore_database(self, source_path: Path, trash_dir: Path) -> None:
        live = self.project.db.path.resolve()
        if not live.is_relative_to(self.project.internal):
            raise ProjectError("SQLite 恢复目标越界。")
        temp = (self.project.internal / f".restore-{uuid.uuid4().hex}.db").resolve()
        if not temp.is_relative_to(self.project.internal):
            raise ProjectError("SQLite 临时恢复路径越界。")
        shutil.copy2(source_path, temp)
        try:
            with closing(sqlite3.connect(temp)) as connection:
                check = connection.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise ProjectError(f"目标快照完整性校验失败：{check}")
            if live.exists():
                with closing(sqlite3.connect(live)) as connection:
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                database_trash = trash_dir / "database"
                database_trash.mkdir(parents=True, exist_ok=True)
                shutil.move(str(live), str(database_trash / "inkflow.db"))
                for suffix in ("-wal", "-shm"):
                    companion = Path(f"{live}{suffix}")
                    if companion.exists():
                        shutil.move(str(companion), str(database_trash / companion.name))
            os.replace(temp, live)
        finally:
            temp.unlink(missing_ok=True)

    def _load_manifest(self, checkpoint_id: str, *, validate: bool = False) -> dict[str, Any]:
        if not _CHECKPOINT_ID.fullmatch(checkpoint_id):
            raise ValidationGateError("checkpoint_id 格式不合法。")
        directory = (self.root / checkpoint_id).resolve()
        if not directory.is_relative_to(self.root):
            raise ValidationGateError("checkpoint_id 路径越界。")
        path = directory / "manifest.json"
        if not path.is_file():
            raise ValidationGateError(f"检查点不存在：{checkpoint_id}")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("checkpoint_id") != checkpoint_id:
            raise ProjectError("检查点清单 ID 不一致。")
        if validate:
            database = directory / "inkflow.db"
            raw = database.read_bytes()
            if content_hash(raw) != manifest["database"]["sha256"]:
                raise ProjectError("检查点 SQLite 哈希不一致。")
            files_root = (directory / "files").resolve()
            for record in manifest["files"]:
                relative = self._validate_managed_relative(str(record["path"]))
                file_path = (files_root / Path(relative)).resolve()
                if not file_path.is_relative_to(files_root) or not file_path.is_file():
                    raise ProjectError(f"检查点文件缺失：{relative}")
                if content_hash(file_path.read_bytes()) != record["sha256"]:
                    raise ProjectError(f"检查点文件哈希不一致：{relative}")
        return manifest

    def _acquire_lock(self, checkpoint_id: str) -> None:
        try:
            with self.lock_path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(json_dumps({"checkpoint_id": checkpoint_id, "created_at": utc_now()}) + "\n")
        except FileExistsError as exc:
            raise ValidationGateError(f"另一个回退正在进行：{self.lock_path}") from exc

    def _write_current(self, checkpoint_id: str, branch_id: str, restored_from: str | None) -> None:
        atomic_write_json(
            self.current_path,
            {
                "checkpoint_id": checkpoint_id,
                "branch_id": branch_id,
                "restored_from_safety_checkpoint": restored_from,
                "updated_at": utc_now(),
            },
        )

    def _append_history(self, value: dict[str, Any]) -> None:
        with self.history_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json_dumps(value, indent=None) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    @staticmethod
    def _new_checkpoint_id(timestamp: str) -> str:
        stamp = timestamp.replace("+00:00", "Z").replace(":", "").replace("-", "")
        return f"cp-{stamp}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _summary(manifest: dict[str, Any]) -> dict[str, Any]:
        return {
            "checkpoint_id": manifest["checkpoint_id"],
            "parent_id": manifest.get("parent_id"),
            "branch_id": manifest.get("branch_id", "main"),
            "created_at": manifest["created_at"],
            "label": manifest["label"],
            "reason": manifest["reason"],
            "boundary_chapter": int(manifest.get("boundary_chapter", 0)),
            "status": manifest["status"],
            "state_hash": manifest["state_hash"],
        }



class TurnCheckpoints(CheckpointService):
    """按当前对话的连续请求保留三个模型执行前快照。恢复复用项目检查点的预览、回收和中断保护。"""

    _tables = ("chapters", "plans", "reviews", "facts", "plot_threads", "memory_patches",
               "provisional_memory_patches", "metadata", "bible_entries")
    _extra_files = ("OUTLINE.md", "STORY_DETAIL.md", "RECENT_PLAN.md")
    _folders = ("planning", "batches", ".inkflow/batches")
    _limit = 3

    def __init__(self, project: InkFlowProject, conversation: str):
        """隔离手动检查点与短期快照，共用项目恢复日志，防止两个恢复相互覆盖。"""
        from .conversation_scope import conversation_id
        super().__init__(project)
        self.turn_conversation = conversation_id(conversation)
        self.dialogue = "DIALOGUE.md" if conversation == "main" else f".inkflow/conversations/{self.turn_conversation}.md"
        self.root = self.root / "turns"
        if self.root.resolve() != self.root or self.root.parent.resolve() != project.internal / "checkpoints":
            raise ProjectError("对话快照目录不能是外部链接。")
        self.root.mkdir(exist_ok=True)
        self.current_path = self.root / "current.json"
        self.history_path = self.root / "history.jsonl"
        self.index_path = self.root / "recent.json"

    def _validate_managed_relative(self, relative: str) -> str:
        """内部只允许当前聊天文件和批次清单，不能用清单路径写入运行审计、其他对话或程序文件。"""
        path = Path(relative)
        if (not relative or path.is_absolute() or ".." in path.parts or ":" in relative
                or path.as_posix() != relative or "\\" in relative):
            raise ProjectError("对话撤回包含非法路径。")
        if relative not in (*self._extra_files, self.dialogue):
            if relative.startswith("planning/"):
                if path.suffix not in {".md", ".json", ".txt"}:
                    raise ProjectError("规划文件类型不受支持。")
            elif not re.fullmatch(r"(?:\.inkflow/batches/batch-[\w-]+\.json|batches/batch-[\w-]+\.md)", relative):
                super()._validate_managed_relative(relative)
        target = self.project.root / path
        if target.resolve() != target or target.is_symlink():
            raise ProjectError("撤回不能跨越链接或目录联接。")
        return relative

    def _managed_files(self) -> list[tuple[Path, str]]:
        """只扫描创作文件，不遍历项目根目录的外部资料、安装目录或运行日志。"""
        paths = [self.project.root / name for name in (*_TOP_LEVEL_FILES, *self._extra_files, self.dialogue)]
        for folder in (*_MANAGED_DIRS, *self._folders):
            base = self.project.root / folder
            if base.resolve() != base:
                raise ProjectError("创作目录包含链接，不能安全撤回。")
            for parent, dirs, files in os.walk(base):
                if any((Path(parent) / name).resolve() != Path(parent) / name for name in dirs):
                    raise ProjectError("创作子目录包含链接，不能安全撤回。")
                for name in files:
                    path = Path(parent) / name
                    if folder == "planning" and path.suffix not in {".md", ".json", ".txt"}:
                        continue
                    if folder.endswith("batches") and not name.startswith("batch-"):
                        continue
                    paths.append(path)
        return [(p, self._validate_managed_relative(p.relative_to(self.project.root).as_posix()))
                for p in sorted(paths) if p.is_file()]

    def _store(self) -> sqlite3.Connection:
        """同一连接读取书稿与设定库。只改创作数据，任务账本、预算、配置、审计与手动历史不回滚。"""
        studio_path = self.project.internal / "studio.db"
        if any(path.resolve() != path or not path.is_file() for path in (self.project.db.path, studio_path)):
            raise ProjectError("项目数据库不可用或指向外部位置。")
        connection = sqlite3.connect(self.project.db.path.as_uri(), uri=True)
        try:
            connection.execute("ATTACH DATABASE ? AS studio", (studio_path.as_uri() + "?mode=rw",))
            return connection
        except Exception:
            connection.close()
            raise

    def _selection(self, table: str) -> tuple[str, tuple]:
        """仅恢复写作状态及本会话的待答，排除模型用量、重试计数、偏好和其他会话。"""
        if table != "metadata":
            return "", ()
        prefix = "" if self.turn_conversation == "main" else f"conversation:{self.turn_conversation}:"
        keys = ["book_brief", "manual_document_hashes", "manual_edit_jobs", "pending_planning_publication",
                *(prefix + key for key in ("pending_creation_task", "pending_terminal_question",
                  "pending_terminal_user_updates", "next_step_suggestions", "dialogue_turns_since_save"))]
        families = ("pending_work:", "task-goal:", "continue_planning:", "preparation_settings:",
                    "plan_revision:", "chapter_revision:", "pending_chapter:")
        return (" WHERE key IN (" + ",".join("?" for _ in keys) + ") OR " +
                " OR ".join("key GLOB ?" for _ in families), (*keys, *(key + "*" for key in families)))

    def _backup_database(self, destination: Path) -> None:
        """快照只复制创作表，不复制向量索引、模型日志等高频或大体积数据。"""
        with closing(self._store()) as db, db:
            db.execute("ATTACH DATABASE ? AS saved", (str(destination),))
            db.execute("BEGIN")
            for table in self._tables:
                where, values = self._selection(table)
                origin = "studio" if table == "bible_entries" else "main"
                db.execute(f"CREATE TABLE saved.{table} AS SELECT * FROM {origin}.{table}{where}", values)

    def _restore_database(self, source_path: Path, trash_dir: Path) -> None:
        """按已校验的同构表事务恢复，保留源任务及调用账本，清除可能还记着已撤回内容的工作缓存。"""
        with closing(self._store()) as db, db:
            db.execute("ATTACH DATABASE ? AS saved", (source_path.as_uri() + "?mode=ro",))
            db.execute("BEGIN")
            for table in self._tables:
                where, values = self._selection(table)
                origin = "studio" if table == "bible_entries" else "main"
                fields = [row[1] for row in db.execute(f"PRAGMA {origin}.table_info({table})")]
                if fields != [row[1] for row in db.execute(f"PRAGMA saved.table_info({table})")]:
                    raise ValidationGateError("项目数据格式已变化，不能套用旧的对话快照。")
                db.execute(f"DELETE FROM {origin}.{table}{where}", values)
                db.execute(f"INSERT INTO {origin}.{table} SELECT * FROM saved.{table}{where}", values)
        cache = self.project.internal / "session-context.sqlite"
        if cache.is_file() and cache.resolve() == cache:
            with closing(sqlite3.connect(cache)) as context, context:
                if context.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_sessions'").fetchone():
                    # 保留事件序列，不重置版本号，否则下一次提交会撞上已存在的审计主键。
                    context.execute("UPDATE context_sessions SET revision=revision+1,state_json='{}'")
                    if context.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='context_inputs'").fetchone():
                        context.execute("UPDATE context_inputs SET state_json='{}'")

    def _fingerprint(self) -> str:
        """按实际创作内容比较相邻轮次，数据库时间戳、账本增长不影响无关章节的回退。"""
        import hashlib
        digest = hashlib.sha256()
        with closing(self._store()) as db:
            db.execute("BEGIN")
            for table in self._tables:
                where, values = self._selection(table)
                origin = "studio" if table == "bible_entries" else "main"
                digest.update(table.encode())
                for row in db.execute(f"SELECT * FROM {origin}.{table}{where} ORDER BY 1,2", values):
                    digest.update(repr(row).encode("utf-8"))
        for path, relative in self._managed_files():
            digest.update(relative.encode("utf-8"))
            digest.update(bytes.fromhex(content_hash(path.read_bytes())))
        return digest.hexdigest()

    def _guard(self, run_id: str = "") -> int:
        """多窗口共用小说。写入重叠、人工保存或半发布时不允许跨越该边界。"""
        if self.journal_path.exists() or (self.project.root / "planning/publication-recovery.json").exists():
            raise ValidationGateError("请先完成上次恢复或规划发布。")
        with closing(self._store()) as db:
            if db.execute("SELECT 1 FROM studio.task_runs WHERE status IN ('running','queued') AND run_id<>? "
                          "AND method NOT IN ('knowledge.maintain','provider.test','prompt.optimize','project.ideate') LIMIT 1",
                          (run_id,)).fetchone():
                raise ValidationGateError("还有任务正在处理这本书，暂时不能撤回。")
            return db.execute("SELECT COALESCE(MAX(rowid),0) FROM studio.document_versions").fetchone()[0]

    def _index(self) -> dict:
        """索引按项目和聊天绑定；不从任务时间推测旧消息对应哪个快照。"""
        index = self._read_json(self.index_path, {})
        if (not isinstance(index, dict) or index.get("project") != self.project.project_id
                or index.get("conversation") != self.turn_conversation):
            return {}
        return index

    def _write_index(self, records: list[dict], **extra: Any) -> None:
        """先原子替换可用记录，再清理过期自动副本，不动手动检查点、回收区或中断保护。"""
        atomic_write_json(self.index_path, {"project": self.project.project_id,
            "conversation": self.turn_conversation, "records": records[-self._limit:], **extra})
        if self.journal_path.exists():
            return
        keep = {entry["checkpoint_id"] for entry in records[-self._limit:]}
        for directory in self.root.iterdir():
            if (directory.name in keep or not _CHECKPOINT_ID.fullmatch(directory.name)
                    or directory.resolve() != directory or directory.parent != self.root):
                continue
            manifest = self._read_json(directory / "manifest.json", {})
            if not isinstance(manifest, dict) or manifest.get("checkpoint_id") != directory.name:
                continue
            if manifest.get("reason") == "before_turn" or str(manifest.get("reason", "")).startswith("pre_restore:"):
                # 仅删除程序在这份快照中登记的副本。未知文件或链接一律留在原处。
                try:
                    files = directory / "files"
                    for record in manifest["files"]:
                        target = files / record["path"]
                        if target.resolve() != target or not target.is_relative_to(files):
                            raise ProjectError("快照清理路径无效。")
                        target.unlink(missing_ok=True)
                    for parent, _, _ in os.walk(files, topdown=False):
                        Path(parent).rmdir()
                    (directory / "inkflow.db").unlink(missing_ok=True)
                    (directory / "manifest.json").unlink()
                    directory.rmdir()
                except (OSError, ProjectError, KeyError, TypeError):
                    continue

    def begin_turn(self, run_id: str) -> dict:
        """在模型执行前留下独立快照，不推进手动检查点分支。"""
        version = self._guard(run_id)
        with closing(self._store()) as db:
            task_seq = db.execute("SELECT MAX(rowid) FROM studio.task_runs").fetchone()[0] or 0
        index = self._index()
        records = index.get("records", [])
        before = self._fingerprint()
        if records and (records[-1].get("after") != before or records[-1].get("version") != version):
            records = []
        checkpoint = self.create(label="对话执行前", reason="before_turn", advance=False)
        entry = {"run_id": run_id, "checkpoint_id": checkpoint["checkpoint_id"], "task_seq": task_seq,
                 "state_hash": checkpoint["state_hash"], "before": before, "version": version}
        self._write_index([*records, entry], pending=run_id)
        return entry

    def end_turn(self, entry: dict) -> None:
        """只发布本轮确实落盘的对话。并发改稿或其他任务接管时整段隔离。"""
        index = self._index()
        records = index.get("records", [])
        if not records or records[-1] != entry or index.get("pending") != entry["run_id"]:
            return
        # 另一条并行创作即使先结束，也不能被合并成这一轮的可撤回成果。
        with closing(self._store()) as db:
            concurrent = db.execute(
                "SELECT 1 FROM studio.task_runs WHERE rowid>? AND method IN "
                "('conversation.send','workflow.run','document.revise_selection','manual_edits.review','memory.attachments') "
                "AND COALESCE(json_extract(params_json,'$.running_run_id'),'')<>? LIMIT 1",
                (entry["task_seq"], entry["run_id"])).fetchone()
        if concurrent or entry["version"] != self._guard(entry["run_id"]):
            self._write_index([])
            return
        after = self._fingerprint()
        if after == entry["before"]:
            self._write_index(records[:-1])
            return
        records[-1]["after"] = after
        self._write_index(records)

    @staticmethod
    def withdrawn_runs(project: InkFlowProject) -> set[str]:
        """审计保留的旧任务不能复活为当前对话消息。"""
        path = project.internal / "checkpoints" / "turns" / "withdrawn.json"
        return set(CheckpointService._read_json(path, []))

    def available(self) -> list[str]:
        """只公开当前会话可连续撤销的后缀，任何过期或缺失的记录都不展示。"""
        index = self._index()
        if index.get("pending") or self.journal_path.exists():
            return []
        result = []
        expected = None
        for entry in reversed(index.get("records", [])[-self._limit:]):
            if expected and entry.get("after") != expected:
                break
            identity = entry["checkpoint_id"]
            directory = self.root / identity
            if (not _CHECKPOINT_ID.fullmatch(identity) or directory.resolve() != directory
                    or not (directory / "manifest.json").is_file() or not (directory / "inkflow.db").is_file()):
                break
            result.append(entry["run_id"])
            expected = entry["before"]
        return result

    def visible_turns(self) -> list[str]:
        """仅在窗口空闲时读取，手动保存或切换版本后不再显示已失效的按钮。"""
        runs = self.available()
        if not runs:
            return []
        latest = self._index()["records"][-1]
        if self._guard() != latest["version"] or self._fingerprint() != latest["after"]:
            return []
        return runs

    def undo(self, run_id: str, token: str | None = None) -> dict:
        """预览或确认撤回选中轮及其后全部轮次，重新检查目标清单和实时项目版本。"""
        entries = self._index().get("records", [])
        available = self.visible_turns()
        if run_id not in available:
            raise ValidationGateError("撤回记录已过期或书稿、设定已变化。已保留当前工作，请重新查看。")
        pos = len(entries) - 1 - available.index(run_id)
        entry = entries[pos]
        identity = entry["checkpoint_id"]
        manifest = self._load_manifest(identity)
        state_hash = manifest.pop("state_hash", None)
        if (manifest.get("reason") != "before_turn" or state_hash != entry["state_hash"]
                or content_hash(json_dumps(manifest, indent=None)) != state_hash):
            raise ProjectError("撤回快照与原任务不一致，请保留当前项目。")
        preview = self.preview_restore(identity)
        binding = content_hash(json_dumps([self.project.project_id, self.turn_conversation, entries,
                                          preview["confirmation_token"]], indent=None))
        if token is None:
            with closing(self._store()) as db:
                db.execute("ATTACH DATABASE ? AS saved", ((self.root / identity / "inkflow.db").as_uri() + "?mode=ro",))
                settings = db.execute("SELECT COUNT(*) FROM (SELECT * FROM studio.bible_entries EXCEPT SELECT * FROM saved.bible_entries)").fetchone()[0]
                restored = db.execute("SELECT COUNT(*) FROM (SELECT * FROM saved.bible_entries EXCEPT SELECT * FROM studio.bible_entries)").fetchone()[0]
            return {"turns": len(entries) - pos, "impact": preview["impact"], "confirmation_token": binding,
                    "settings_changed": settings, "settings_restored": restored,
                    "accepted_before": preview["current_status"]["chapters"].get("accepted", 0),
                    "accepted_after": preview["target_status"]["chapters"].get("accepted", 0)}
        if not token or token != binding:
            raise ValidationGateError("撤回范围已经变化，请重新预览。")
        result = self.restore(identity, preview["confirmation_token"])
        withdrawn = self.withdrawn_runs(self.project) | {e["run_id"] for e in entries[pos:]}
        atomic_write_json(self.root / "withdrawn.json", sorted(withdrawn))
        self._write_index(entries[:pos] if self._fingerprint() == entry["before"] else [])
        self.current_path.unlink(missing_ok=True)
        return {"status": "restored", "turns": len(entries) - pos, "warnings": result.get("projection_warnings", [])}
