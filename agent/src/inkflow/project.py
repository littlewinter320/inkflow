from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .database import ProjectDatabase
from .errors import ProjectError, ValidationGateError
from .project_lock import project_write_lock_sync
from .render import render_state
from .review_verifier import legacy_accepted_conflict
from .schemas import BookBrief, TerminalIntent
from .utils import (atomic_write_json, atomic_write_text, content_hash, safe_filename, source_display_name,
                    same_review_version, same_acceptance_version, utc_now)


class InkFlowProject:
    def __init__(self, root: str | Path, *, recover_on_open: bool = True):
        self.root = Path(root).resolve()
        self.internal = self.root / ".inkflow"
        self.config_path = self.internal / "project.json"
        if not self.config_path.exists():
            raise ProjectError(f"这里不是墨流小说项目：{self.root}")
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.db = ProjectDatabase(self.internal / "inkflow.db")
        self.recovery_warnings: list[str] = []
        if recover_on_open:
            with project_write_lock_sync(self.root):
                self.recover_open_state()

    def recover_open_state(self) -> None:
        """Run startup recovery only while the caller owns the project write lock."""
        if self.db.canonical_content_migration_required():
            self.recovery_warnings = [
                "此项目需要确认“正史正文数据库备份与升级”。升级前不会改动数据库，也不会尝试覆盖现有 Markdown。"
            ]
        else:
            self.recovery_warnings = [
                *self.recover_pending_commits(),
                *self.recover_accepted_chapter_projections(),
            ]
            from .planning_pipeline import recover_planning_publication
            warning = recover_planning_publication(self)
            if warning:
                self.recovery_warnings.append(warning)
        self.db.reconcile_collaboration_queue()
        self.reconcile_pending_work()
        if not self.db.get_metadata("base_story_settings_initialized", False):
            from .story_settings import StorySettingsService
            StorySettingsService(self).ensure_defaults()
            self.db.set_metadata("base_story_settings_initialized", True)

    @staticmethod
    def _pending_work_chapter_range(item: dict[str, Any]) -> tuple[int, int] | None:
        """核对保存范围；仅原话与目标两个明确单章限定一致时，纠正旧路由的展示与证据定位。"""
        intent = item.get("intent") or {}
        first, last = intent.get("chapter_no"), intent.get("end_chapter_no") or intent.get("chapter_no")
        chapter_actions = {"write", "write_draft", "write_review", "review", "accept", "review_accept", "write_review_accept",
                           "revise", "revise_draft", "revise_review", "revise_review_accept", "batch_draft", "batch_accept", "batch_draft_accept"}
        # 兼容旧数据把“只完成第55章”错存为第1章或整批范围的情况。
        # 必须原话与所存目标都明确同一单章；规划/设定任务不按此规则推断。
        # 这里只修正显示和完成证据的查找范围，不改可执行intent，也不扩大授权。
        targets = [set(int(value) for value in re.findall(
            r"(?<!不)(?:只|仅)(?:完成|处理|审查|审核|写作|写)\s*(?:第\s*)?(\d+)\s*章", str(intent.get(field) or "")))
            for field in ("user_message", "requested_outcome")]
        if intent.get("action") in chapter_actions and len(targets[0]) == 1 and targets[0] == targets[1]:
            number = next(iter(targets[0]))
            if number > 0:
                return number, number
        return (first, last) if type(first) is int and type(last) is int and 1 <= first <= last else None

    def pending_work(self, *, chapter_no: int | None = None, include_rejected: bool = False) -> list[dict[str, Any]]:
        """按当前进度投影可处理待办，保留原intent及尚未完成的附属收尾。"""
        from .manual_edits import ManualEditsService
        ManualEditsService(self).reconcile_setting_reviews()
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%' ORDER BY updated_at DESC"
            ).fetchall()
            jobs_row = connection.execute("SELECT value_json FROM metadata WHERE key='manual_edit_jobs'").fetchone()
            revisions = connection.execute("SELECT key,value_json FROM metadata WHERE key LIKE 'pending_plan_revision:%'").fetchall()
        items = [json.loads(row["value_json"]) for row in rows]
        native: list[dict[str, Any]] = []
        jobs = json.loads(jobs_row["value_json"]) if jobs_row else {}
        if isinstance(jobs, dict):
            for job in jobs.values():
                if job.get("status") in {"pending", "reviewing", "awaiting_confirmation", "needs_evidence", "failed", "interrupted", "cancelled", "revision_requested", "paused"}:
                    native.append({"id": "manual-" + str(job["job_id"]), "kind": "manual_edit",
                        "status": job["status"], "chapter_no": job.get("chapter_no"),
                        "reason": job.get("summary") or "手动修改候选仍需核对",
                        "next_action": "按候选原快照与来源续核；需要创作选择时先询问，不直接覆盖已接受正文。",
                        "source": {**{key: job.get(key) for key in ("job_id", "relative_path", "current_hash", "attempts", "task_id", "model_sent_attempts", "model_attempt_limit", "model_usage_unknown")},
                            "display_name": source_display_name(self, str(job.get("relative_path") or ""))}})
        revision_owners = {}
        for row in revisions:
            revision = json.loads(row["value_json"])
            if revision.get("status") in {"needs_writer", "awaiting_review"}:
                number = int(row["key"].split(":", 1)[1])
                native.append({"id": "plan-" + content_hash(row["value_json"])[:24], "kind": "plan_revision",
                    "status": revision["status"], "chapter_no": number,
                    "reason": revision.get("instruction") or "执行卡已改变，关联草稿尚未完成修订和复审",
                    "next_action": "按当前新卡核对草稿，再按已授权范围定向修订和复审。",
                    "intent": TerminalIntent(action="revise_review" if revision["status"] == "needs_writer" else "review",
                        chapter_no=number, authorization="proposed", visible_reason="仅处理这章执行卡修订交接",
                        review_before_revision=True,
                        operation_instruction=revision.get("instruction") or "按当前章节卡修订并复审；保留其他章节和已接受正文。",
                        forbidden_actions=["accept"]).model_dump(mode="json"),
                    "source": revision})
                revision_owners[number] = native[-1]
        native_ids = {item["id"] for item in native}
        items = [item for item in items if item["kind"] not in {"manual_edit", "plan_revision"}
                 or item["id"] in native_ids]
        saved = {item["id"]: item for item in items}
        items = [item for item in items if item["id"] not in native_ids]
        for item in native:
            decision = saved.get(item["id"], {})
            items.append({**decision, **item, **({"status": decision["status"]} if decision.get("status") in {"deferred", "rejected"} else {})})
        workflows = {item["source"]["task_id"]: item for item in items if item["kind"] == "workflow"
                     and item.get("source", {}).get("task_id") and item.get("status") not in {"completed", "superseded", "rejected"}}
        # 下列索引仅供这一轮待办展示。点击时重新读任务快照、授权、正文及审查回执。
        accepted_numbers = None
        chapter_rows, latest_reviews, blocked_tasks = {}, {}, {}
        for item in items:
            if item["status"] in {"completed", "superseded"} or (item["status"] == "rejected" and not include_rejected):
                continue
            parent = workflows.get(item.get("source", {}).get("task_id"))
            if parent and parent["id"] != item["id"]:
                item["parent_id"] = parent["id"]
            if item["kind"] == "workflow":
                intent = item.get("intent", {})
                item.pop("scope_needs_confirmation", None)
                span = self._pending_work_chapter_range(item)
                original_span = (intent.get("chapter_no"), intent.get("end_chapter_no") or intent.get("chapter_no"))
                # 旧路由与明确目标冲突时仍留审计，并阻止据此继续执行。
                # 后续真实产物可证明它已过时；修改标题不能变成执行另一章的许可。
                if span is not None and span != original_span:
                    item["original_chapter_no"] = item.get("chapter_no")
                    item["chapter_no"] = span[0]
                    item["scope_needs_confirmation"] = True
                    item["next_action"] = "原保存范围与用户明确的单章目标不一致；按原话显示目标章，保留旧路由，核对前不执行旧任务。"
                item.pop("remaining_chapter_no", None)
                item.pop("completed_through", None)
                if intent.get("action") in {"accept", "review_accept", "write_review_accept", "revise_review_accept", "continue_run", "batch_accept", "batch_draft_accept"}:
                    if span is not None:
                        first, last = span
                        if accepted_numbers is None:
                            accepted_numbers = set(self.db.chapter_numbers_by_status("accepted"))
                        remaining = next((number for number in range(first, last + 1) if number not in accepted_numbers), None)
                        if remaining is not None and remaining != first:
                            item["remaining_chapter_no"] = remaining
                            item["completed_through"] = remaining - 1
                            item["next_action"] = f"第 {first}～{remaining - 1} 章已入正史；原任务只剩第 {remaining}～{last} 章。核对原快照与当前断点后续接，不重放已完成章节。"
                owner = next((work for work in native if work["kind"] == "plan_revision"
                    and (intent.get("pending_work_id") == work["id"] or (
                        intent.get("action") == "review" and not intent.get("end_chapter_no")
                        and intent.get("chapter_no") == work["chapter_no"]))), None)
                if owner:
                    item["parent_id"] = owner["id"]
            handling = "resume" if item.get("intent") else "blocked"
            if item["kind"] in {"accepted_projection", "planning_publication"}:
                handling = "local"
            elif item["kind"] == "manual_edit":
                sent, limit = item["source"].get("model_sent_attempts"), item["source"].get("model_attempt_limit")
                exhausted = isinstance(sent, dict) and type(limit) is int and any(type(value) is int and value >= limit for value in sent.values())
                handling = "manual" if item["status"] in {"pending", "failed", "interrupted", "cancelled", "deferred"} and not exhausted and not item["source"].get("model_usage_unknown") else "decision"
            elif item["kind"] in {"review_gate", "review_evidence", "chapter_gate"} and item.get("chapter_no"):
                number = int(item["chapter_no"])
                if number not in chapter_rows:
                    chapter_rows[number] = self.db.get_chapter(number)
                chapter = chapter_rows[number]
                handling = "review" if chapter and chapter["status"] == "draft" else "blocked"
                if number in revision_owners:
                    handling = "blocked"
                    item["next_action"] = "此诊断由同章的规划复审事项接管；从该事项续接，不另发整章审查。"
                    item["parent_id"] = revision_owners[number]["id"]
                elif chapter:
                    if number not in latest_reviews:
                        latest_reviews[number] = self.db.latest_review_record(number)
                if number not in revision_owners and (review := latest_reviews.get(number)):
                    # 同版审查缺口是创作任务的断点，不另算一份工作；范围重叠不唯一时保持独立。
                    source = item.get("source", {})
                    if not item.get("parent_id") and source.get("content_hash") == chapter["content_hash"] and source.get("version") == chapter["version"]:
                        owners = [work for work in workflows.values()
                            if work.get("intent", {}).get("action") in {"write_review", "write_review_accept", "review", "review_accept",
                                "revise_review", "revise_review_accept", "batch_draft", "batch_draft_accept", "batch_repair", "continue_run"}
                            and (span := self._pending_work_chapter_range(work)) and span[0] <= number <= span[1]]
                        if len(owners) == 1:
                            item["parent_id"] = owners[0]["id"]
                    report = review["report"]
                    if (same_review_version(chapter, review)
                            and report.verdict == "unknown" and report.evidence_recovery.get("attempted")):
                        handling = "blocked"
                        item["next_action"] = "同版已做有界补读；先修复报告列出的具体来源或输出条件，不从诊断卡重复整章审查。"
            if item["status"] == "running" or (item["kind"] == "manual_edit" and item["status"] == "reviewing"):
                handling = "running"
            elif item.get("scope_needs_confirmation"):
                handling = "blocked"
            if item["kind"] in {"workflow", "accept_finalization"} and not (item.get("run_id") and item.get("source", {}).get("task_id")):
                handling = "blocked"
            task_id = item.get("source", {}).get("task_id")
            if task_id and handling == "resume" and item["kind"] != "accept_finalization":
                if task_id not in blocked_tasks:
                    with self.db.connect() as connection:
                        records = connection.execute("SELECT value_json FROM metadata WHERE key LIKE ?", (f"coordinator_recovery:{task_id}:%",)).fetchall()
                    blocked_tasks[task_id] = any(len(record.get("attempts", [])) >= record.get("attempt_limit", 3)
                        for row in records if isinstance(record := json.loads(row["value_json"]), dict))
                if blocked_tasks[task_id]:
                    handling = "blocked"
            item["handling"] = "deferred" if item["status"] == "deferred" else handling
            item["can_process"] = item["status"] != "rejected" and handling in {"resume", "local", "manual", "review"}
            optional = item["kind"] in {"optimization", "memory_summary", "workflow", "context_source", "coordinator_recovery", "development_repair", "recovery_decision"}
            item["can_reject"] = optional and handling != "running" and item["status"] != "rejected"
            item["reject_label"] = "不再使用这一恢复方案" if item["kind"] in {"coordinator_recovery", "development_repair", "recovery_decision"} else "不重建这份摘要" if item["kind"] == "memory_summary" else "不执行这项额外工作" if item["kind"] == "optimization" else "暂不补充这份依据" if item["kind"] == "context_source" else "放弃这次任务"
            item["reject_impact"] = ("旧摘要继续隔离；需要资料时核对当前已接受原文，正史不变。" if item["kind"] == "memory_summary" else
                "停止安排本项资料补充并留档；后续任务仍核实际来源，缺必要依据时仍会暂停，不代表问题已通过审核。" if item["kind"] == "context_source" else
                "停止安排这项工作并保留拒绝记录；已有成果保留，关联审查与依赖仍独立核验。")
            item["reject_blocked_reason"] = "必要审查、规划依赖或提交收尾不能由拒绝标为解决；可留待下次或在相应候选入口决定。" if not optional else "任务运行期间不能拒绝；请先停止。" if handling == "running" else ""
        return [item for item in items if item["status"] not in {"completed", "superseded"}
                and (include_rejected or item["status"] != "rejected")
                and (chapter_no is None or item.get("chapter_no") in {None, chapter_no})]

    def _setting_attachment_maintenance(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """只读证明正文已完成且仅剩设定参考附件；分类不签收附件，也不改变原任务状态。"""
        if (item.get("kind") != "accept_finalization"
                or item.get("status") in {"running", "waiting_user", "awaiting_confirmation", "rejected"}
                or item.get("requires_user_decision")):
            return None
        source = item.get("source") or {}
        number, task_id = item.get("chapter_no"), source.get("task_id")
        if (type(number) is not int or not isinstance(task_id, str) or not task_id
                or self.db.canonical_content_migration_required()):
            return None
        chapter = self.db.get_chapter(number)
        receipt = self.db.get_metadata(f"workflow_accept:{task_id}:{number}", {})
        if not isinstance(receipt, dict):
            return None
        progress = receipt.get("post_commit") or {}
        deferred = receipt.get("deferred_setting_candidates") or []
        # 已明确要求作者取舍的差异仍在当前列表。旧回执没有逐项候选信息时，
        # 只能证明附件尚未完成，不能据空列表声称它已经被新设定解决。
        if (not isinstance(progress, dict) or progress.get("settings") != "pending"
                or progress.get("checkpoint") != "completed"
                or any(value != "completed" for key, value in progress.items() if key != "settings")
                or not isinstance(deferred, list)
                or any(not isinstance(candidate, dict) or candidate.get("status") in {"needs_user", "waiting_user", "awaiting_confirmation"}
                    or candidate.get("requires_user_decision") for candidate in deferred)):
            return None
        # 必须同时核原任务提交回执、当前已接受版本与原待办来源，不能因后面
        # 已写到第几章就隐藏旧问题；不同版本、丢失投影或正文被手改均留当前。
        if (not chapter or chapter["status"] != "accepted" or receipt.get("chapter_no") != number
                or source.get("chapter_no") != number or type(receipt.get("review_id")) is not int
                or source.get("version") != chapter["version"]
                or source.get("content_hash") != chapter["content_hash"]
                or receipt.get("version") != chapter["version"]
                or receipt.get("content_hash") != chapter["content_hash"]
                or receipt.get("path") != chapter["path"]
                or source.get("review_id") != receipt.get("review_id")):
            return None
        try:
            body = self.db.canonical_chapter_content(number)
            path = self.resolve_user_path(chapter["path"])
            if (not body or content_hash(body) != chapter["content_hash"] or not path.is_file()
                    or content_hash(path.read_text(encoding="utf-8")) != chapter["content_hash"]):
                return None
        except (OSError, UnicodeError, ProjectError):
            return None
        return {"task_id": task_id, "chapter_no": number, "version": chapter["version"],
            "content_hash": chapter["content_hash"], "review_id": receipt.get("review_id"),
            "post_commit": dict(progress), "projection_status": "synced"}

    def _pending_preparation(self, item: dict[str, Any]) -> list[str]:
        """按原话还原写前安排。只投影本任务回执和当前章状态，旧任务没有回执时不猜测完成度。"""
        if item.get("kind") != "workflow":
            return []
        from .coordinator import requested_preparation, WRITING_GOALS
        intent = item.get("intent") or {}
        action = intent.get("action")
        if action not in WRITING_GOALS | {"redesign_story"}:
            return []
        parts = requested_preparation(str(intent.get("user_message") or ""))
        if not parts:
            return []
        key = str(item.get("source", {}).get("task_id") or "")
        lines = []
        if "settings" in parts:
            receipt = self.db.get_metadata("preparation_settings:" + key, {}) if key else {}
            lines.append("基础设定 · " + ("已完成本次核对" if receipt.get("trace_id") else "尚无本次核对回执"))
        if "planning" in parts:
            receipt = self.db.get_metadata("continue_planning:" + key, {}) if key else {}
            manifest = self.root / "planning/active-v2.json"
            current = "待核对"
            if not manifest.is_file():
                current = "尚无生效的三层规划"
            elif receipt.get("manifest_hash"):
                try:
                    current = ("已发布，仍需核对来源" if content_hash(manifest.read_text(encoding="utf-8")) ==
                               receipt["manifest_hash"] else "正式版本已变化")
                except OSError:
                    current = "未能读取当前版本"
            lines.append("全书大纲、卷细纲、近期安排 · " + current)
        if action in WRITING_GOALS:
            end = intent.get("end_chapter_no") or intent.get("chapter_no")
            number = item.get("remaining_chapter_no") or intent.get("chapter_no") or self.db.latest_accepted_chapter_no() + 1
            if type(end) is int and type(number) is int and 0 < number <= end:
                chapter = self.db.get_chapter(number)
                state = ({"accepted": "已接受", "draft": "已存草稿，未接受", "discarded": "旧稿已丢弃，待重新写作"}.get(
                    (chapter or {}).get("status"), "状态待核对") if chapter else "尚无稿件")
                lines.append(f"正文目标到第 {end} 章 · 第 {number} 章{state}")
        return lines

    def pending_work_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """为界面分出当前事项、后台附件与拒绝历史；内部待办和恢复身份保持原样。"""
        current, maintenance, rejected = [], [], []
        for original in self.pending_work(include_rejected=True):
            item = dict(original)
            if item.get("status") == "rejected":
                rejected.append({**item, "display_scope": "history"})
                continue
            if preparation := self._pending_preparation(item):
                item["preparation_progress"] = preparation
                if item.get("status") == "paused":
                    item["next_action"] = "已停止。继续原任务时，先核对缺少的写前成果，再检查已有草稿能否沿用。"
            proof = self._setting_attachment_maintenance(item)
            if proof is None:
                current.append({**item, "display_scope": "current"})
                continue
            # 后台维护仍可按原任务继续，原失败、费用及来源没有核销。
            # 顶部当前待办只接收current；正文完成不再显示为旧章仍未写完。
            maintenance.append({**item, "display_scope": "maintenance", "acceptance_proof": proof,
                "display_reason": f"第 {proof['chapter_no']} 章正文与检查点已完成，仅设定参考附件待补核。",
                "next_action": "从原接受任务补齐设定参考，核对当前记录与原候选来源；保留已接受正文和记忆，不重写旧章。"})
        return {"pending_work": current, "maintenance_work": maintenance, "rejected_work": rejected}

    def decide_pending_work(self, identity: str, *, decision: str, reason: str = "",
                            expected_updated_at: str | None = None) -> dict[str, Any]:
        """Record scheduling decisions without changing novel content or passing a gate."""
        with project_write_lock_sync(self.root):
            item = next((work for work in self.pending_work(include_rejected=True) if work["id"] == identity), None)
            if item is None:
                raise ProjectError("待办来源已变化或已收尾，请刷新后查看。")
            if expected_updated_at is not None and item.get("updated_at") != expected_updated_at:
                raise ProjectError("待办状态已改变，本次决定未保存；请刷新后重新核对。")
            if decision == "reject":
                if not item["can_reject"]:
                    raise ProjectError(item["reject_blocked_reason"] or "这项待办当前不能拒绝。")
                task_id = item.get("source", {}).get("task_id")
                if task_id and (self.internal / "studio.db").is_file():
                    from .studio import StudioDatabase
                    task = StudioDatabase(self.internal / "studio.db").latest_task_run_for_settings(task_id)
                    if task and task["status"] == "running":
                        raise ProjectError("原任务仍在运行，请先停止，再决定是否拒绝。")
                reason = reason.strip()
                if not reason or len(reason) > 1000:
                    raise ProjectError("请填写1～1000字的拒绝原因，便于之后查看或恢复安排。")
                changes = {"status": "rejected", "rejection": {"reason": reason, "at": utc_now(), "previous_status": item["status"]}}
            elif decision == "reopen" and item["status"] == "rejected":
                changes = {"status": item.get("rejection", {}).get("previous_status", "pending"),
                           "reopened_at": utc_now()}
            else:
                raise ProjectError("决定无效；只能拒绝可选工作或恢复已拒绝的安排。")
            saved = self.update_pending_work(identity, **changes)
            if item["kind"] == "workflow":
                for child in self.pending_work(include_rejected=True):
                    if child.get("parent_id") == identity and child["kind"] == "coordinator_recovery":
                        child_changes = {"status": "rejected", "rejection": {**changes["rejection"], "previous_status": child["status"]}} if decision == "reject" else {
                            "status": child.get("rejection", {}).get("previous_status", "pending"), "reopened_at": utc_now()}
                        self.update_pending_work(child["id"], **child_changes, decision_parent=identity)
            source = item.get("source", {})
            key = source.get("conversation")
            pending = self.db.get_metadata(key) if isinstance(key, str) and key else None
            if isinstance(pending, dict) and pending.get("task_id") == source.get("task_id"):
                self.db.set_metadata(key, {**pending, "status": changes["status"]})
            return saved

    def record_pending_work(self, *, kind: str, reason: str, next_action: str,
                            source: dict[str, Any], intent: dict[str, Any] | None = None,
                            run_id: str = "", status: str = "pending",
                            chapter_no: int | None = None) -> dict[str, Any]:
        """沿用原任务和来源身份合并同一待办，不用相似标题替换其他章节或对话。"""
        identity = content_hash(json.dumps([kind, source, reason if kind == "optimization" else ""],
                                          ensure_ascii=False, sort_keys=True))[:24]
        key = f"pending_work:{identity}"
        with project_write_lock_sync(self.root):
            previous_work = None
            if kind == "workflow" and source.get("task_id"):
                with self.db.connect() as connection:
                    rows = connection.execute("SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%'").fetchall()
                matches = [value for row in rows if (value := json.loads(row["value_json"])).get("kind") == kind
                           and value.get("source", {}).get("task_id") == source["task_id"]
                           and value["source"].get("conversation") == source.get("conversation")]
                if matches:
                    # Related task links describe provenance, not a second workflow identity.
                    previous_work = max(matches, key=lambda value: (value.get("status") == "running", value.get("updated_at", "")))
                    identity = previous_work["id"]
                    key = f"pending_work:{identity}"
            previous = previous_work if previous_work is not None else self.db.get_metadata(key, {})
            if kind == "workflow" and previous.get("status") in {"completed", "superseded", "rejected"}:
                return previous
            item = {**previous, "id": identity, "kind": kind, "reason": reason,
                    "next_action": next_action, "source": source, "chapter_no": chapter_no,
                    "status": previous.get("status", status) if previous.get("status") not in {"completed", "superseded"} else status,
                    "created_at": previous.get("created_at", utc_now()),
                    "updated_at": utc_now()}
            if kind == "workflow" and previous.get("source") and previous["source"] != source:
                item["source_history"] = [*previous.get("source_history", []),
                    {"source": previous["source"], "at": previous.get("updated_at")}]
            if intent is not None:
                item["intent"] = intent
            if run_id:
                item["run_id"] = run_id
            self.db.set_metadata(key, item)
        return item

    def update_pending_work(self, identity: str, **changes: Any) -> dict[str, Any]:
        with project_write_lock_sync(self.root):
            key = f"pending_work:{identity}"
            item = self.db.get_metadata(key)
            if not isinstance(item, dict) or item.get("id") != identity:
                item = next((value for value in self.pending_work() if value["id"] == identity), None)
                if item is None:
                    raise ProjectError("待处理事项不存在，请刷新后选择具体事项。")
            item = {**item, **changes, "updated_at": utc_now()}
            self.db.set_metadata(key, item)
            return item

    def reconcile_pending_work(self, *, current_pass: Callable[[int], dict[str, Any] | None] | None = None,
                               current_source: dict[str, Any] | None = None) -> None:
        """只核销有来源证明的事项，分别保留已接受正文与未完成附件同步的状态。

        旧任务的路由错误和失败记录不删除。当前章节进度、其他任务的回执
        都不能独自证明所有旧要求已经完成，须逐项核对版本和任务绑定产物。
        """
        validated: dict[int, dict[str, Any] | None] = {}
        with project_write_lock_sync(self.root):
            with self.db.connect() as connection:
                rows = connection.execute("SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%'").fetchall()
            workflows: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
            for row in rows:
                item = json.loads(row["value_json"])
                source = item.get("source", {})
                if item.get("kind") == "workflow" and source.get("task_id") and item.get("status") not in {"completed", "superseded", "rejected"}:
                    workflows.setdefault((source["task_id"], source.get("conversation")), []).append(item)
            for duplicates in workflows.values():
                owner = max(duplicates, key=lambda value: (value.get("status") == "running", value.get("updated_at", "")))
                for item in duplicates:
                    if item["id"] != owner["id"]:
                        self.update_pending_work(item["id"], status="superseded", resolution={
                            "workflow_id": owner["id"], "reason": "同一任务的重复待办由当前记录接管；原失败与次数保留，不代表审核通过。"})
        with self.db.connect() as connection:
            rows = connection.execute("SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%'").fetchall()
        self._reconcile_workflow_outputs([json.loads(row["value_json"]) for row in rows], current_pass=current_pass)
        self._reconcile_completed_discussions(current_pass=current_pass)
        with self.db.connect() as connection:
            rows = connection.execute("SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%'").fetchall()
        # 上面两步可能实际核销待办，必须使用刷新后的记录。每个工作流仅解码一次。
        active_tasks, finished_tasks = set(), {}
        for row in rows:
            item = json.loads(row["value_json"])
            if item.get("kind") != "workflow":
                continue
            task = item.get("source", {}).get("task_id")
            if item.get("status") in {"completed", "superseded"}:
                if task:
                    finished_tasks[task] = item
            elif item.get("status") != "rejected":
                active_tasks.add(task)
        finished_tasks = {task: item for task, item in finished_tasks.items() if task not in active_tasks}
        for item in self.pending_work():
            if item["kind"] == "workflow" and item.get("intent", {}).get("pending_work_id"):
                target_id = item["intent"]["pending_work_id"]
                target = self.db.get_metadata(f"pending_work:{target_id}", {})
                if target.get("status") in {"completed", "superseded"}:
                    self.update_pending_work(item["id"], status=target["status"],
                        resolution={"work_id": target_id, "reason": "原待办已收尾或由当前来源接管；保留原任务与快照，不重放旧请求。"})
                    key = item.get("source", {}).get("conversation")
                    pending = self.db.get_metadata(key) if isinstance(key, str) and key else None
                    if isinstance(pending, dict) and pending.get("task_id") == item["source"].get("task_id"):
                        self.db.set_metadata(key, {**pending, "status": target["status"]})
                    continue
            if item["kind"] == "coordinator_recovery" and item.get("parent_id"):
                parent = self.db.get_metadata(f"pending_work:{item['parent_id']}", {})
                if parent.get("status") in {"completed", "superseded", "rejected"}:
                    self.update_pending_work(item["id"], status=parent["status"],
                        resolution={"workflow_id": parent["id"], "reason": "跟随原任务安排，独立正文门禁不受影响。"})
                    continue
            if item["kind"] == "memory_summary":
                number = item.get("source", {}).get("chapter_no")
                cache = self.db.rebuilt_chapter_summary(int(number)) if number else None
                if cache:
                    self.update_pending_work(item["id"], status="completed",
                        resolution={key: cache[key] for key in ("chapter_no", "source_version", "source_hash", "actor", "task_id", "run_id")})
                    continue
            if item["kind"] == "plan_revision":
                number = int(item["chapter_no"])
                chapter = self.db.get_chapter(number)
                marker = self.db.get_metadata(f"pending_plan_revision:{number}", {})
                if chapter and chapter["status"] == "accepted" and marker == item["source"]:
                    self.update_pending_work(item["id"], status="superseded", resolution="目标章节已接受，旧执行卡修订不再用于改写正史。")
                    self.db.set_metadata(f"pending_plan_revision:{number}", {**marker, "status": "superseded"})
                    continue
            if item["kind"] == "plan_revision" and item["source"].get("status") == "awaiting_review" and current_pass is not None:
                number = int(item["chapter_no"])
                reviewed = current_pass(number)
                marker = self.db.get_metadata(f"pending_plan_revision:{number}", {})
                if reviewed is not None and marker == item["source"]:
                    self.update_pending_work(item["id"], status="completed", resolution={"review_id": reviewed["id"]})
                    self.db.set_metadata(f"pending_plan_revision:{number}", {**marker, "status": "completed", "review_id": reviewed["id"]})
                continue
            parent = finished_tasks.get(item.get("source", {}).get("task_id"))
            if parent and item["kind"] in {"coordinator_recovery", "development_repair", "recovery_decision"}:
                self.update_pending_work(item["id"], status=parent["status"],
                    resolution={"workflow_id": parent["id"], "progress": parent.get("progress", {})})
                continue
            if item["kind"] == "optimization" and current_source is not None and item["source"] != current_source:
                self.update_pending_work(item["id"], status="superseded", resolution="提出建议时的来源已变化；旧建议保留历史，不再反复安排。")
                continue
            if item["kind"] == "context_source":
                source = item.get("source", {})
                number = source.get("chapter_no")
                chapter = self.db.get_chapter(int(number)) if number else None
                if source.get("attachment_kind") == "promise_threads":
                    # 正文入库不证明后台附件完成；与后台调度共用原任务及全部来源的回执核验。
                    from .story_promises import thread_attachment_index_valid
                    index = self.db.get_metadata("promise_thread_index:" + item["id"], {})
                    if isinstance(index, dict) and index.get("work_id") == item["id"] and thread_attachment_index_valid(self, index):
                        self.update_pending_work(item["id"], status="completed", resolution={
                            "version": chapter["version"], "content_hash": chapter["content_hash"],
                            "reason": "原任务同版伏笔派生索引及实际来源已核验，附件工作完成。"})
                    continue
                if chapter and chapter["status"] == "accepted":
                    text_path = self.resolve_user_path(chapter["path"])
                    if text_path.is_file() and content_hash(text_path.read_text(encoding="utf-8")) == chapter["content_hash"]:
                        self.update_pending_work(item["id"], status="completed", resolution={"version": chapter["version"], "content_hash": chapter["content_hash"]})
                continue
            if item["kind"] == "accept_finalization" and item.get("chapter_no"):
                number, source = int(item["chapter_no"]), item.get("source", {})
                chapter = self.db.get_chapter(number)
                task_id = source.get("task_id")
                receipt = self.db.get_metadata(f"workflow_accept:{task_id}:{number}", {}) if task_id else {}
                if (chapter and chapter["status"] == "accepted" and type(source.get("version")) is int
                        and chapter["version"] > source["version"] and receipt.get("version") == source["version"]
                        and receipt.get("content_hash") == source.get("content_hash")):
                    # 新正史已经生效时，旧版交接只能留档，不能再次提交记忆或覆盖新设定。
                    body = self.db.canonical_chapter_content(number)
                    path = self.resolve_user_path(chapter["path"])
                    try:
                        current_saved = (body and content_hash(body) == chapter["content_hash"] and path.is_file()
                                         and content_hash(path.read_text(encoding="utf-8")) == chapter["content_hash"])
                    except (OSError, UnicodeError):
                        current_saved = False
                    if current_saved:
                        self.update_pending_work(item["id"], status="superseded", resolution={
                            "version": chapter["version"], "content_hash": chapter["content_hash"],
                            "reason": "本章已有核验一致的新正史，旧版附件和原取舍留档。"})
                    continue
                # 其他任务同步成功不能替本任务的设定候选签收。只认原task的
                # 精确回执、当前正史版本/hash及settings/checkpoint两个收尾状态；
                # 任何一项仍pending都继续保留，不以正文已入正史冒充附件完成。
                if (chapter and chapter["status"] == "accepted"
                        and source.get("version") == chapter["version"]
                        and source.get("content_hash") == chapter["content_hash"]
                        and receipt.get("version") == chapter["version"]
                        and receipt.get("content_hash") == chapter["content_hash"]
                        and receipt.get("path") == chapter["path"]
                        and all(receipt.get("post_commit", {}).get(step) == "completed" for step in ("settings", "checkpoint"))
                        and self.completed_acceptance_receipt(number) is not None):
                    self.update_pending_work(item["id"], status="completed", resolution={
                        "task_id": task_id, "version": chapter["version"], "content_hash": chapter["content_hash"],
                        "post_commit": receipt["post_commit"], "reason": "原任务同版本提交回执已证明附属收尾完成。"})
                continue
            if item["kind"] == "planning_dependency" and self.db.get_current_plan_bundle() is not None:
                self.update_pending_work(item["id"], status="completed", resolution="当前规划记录已恢复，原缺失依赖已解除。")
                continue
            if item["kind"] in {"chapter_gate", "review_gate", "review_evidence"} and item.get("chapter_no"):
                chapter = self.db.get_chapter(item["chapter_no"])
                review = self.db.latest_review_record(item["chapter_no"])
                if not chapter or not review:
                    continue
                text_path = self.resolve_user_path(chapter["path"])
                if item["source"].get("content_hash") != chapter["content_hash"]:
                    self.update_pending_work(item["id"], status="superseded", resolution="正文已有新版本，旧问题来源仅保留审计。")
                    continue
                if (chapter["status"] == "accepted" and text_path.is_file()
                        and content_hash(text_path.read_text(encoding="utf-8")) == chapter["content_hash"]):
                    self.update_pending_work(item["id"], status="completed",
                        resolution={"version": chapter["version"], "content_hash": chapter["content_hash"], "review_id": review["id"]})
                elif item["kind"] in {"review_gate", "review_evidence"}:
                    if item["source"].get("content_hash") != chapter["content_hash"]:
                        self.update_pending_work(item["id"], status="superseded", resolution="正文已有新版本，旧报告仅保留审计。")
                    else:
                        number = item["chapter_no"]
                        if current_pass is not None and number not in validated:
                            try:
                                validated[number] = current_pass(number)
                            except (ProjectError, ValidationGateError, ValueError, OSError):
                                validated[number] = None
                        if validated.get(number) is not None:
                            self.update_pending_work(item["id"], status="completed", resolution={"review_id": review["id"], "version": chapter["version"]})
                        elif item["kind"] == "review_gate" and item["source"].get("review_id") != review["id"]:
                            self.update_pending_work(item["id"], status="superseded", resolution="由当前版本的新审查接管问题，保留原报告。")
            elif item["kind"] == "accepted_projection" and item.get("chapter_no"):
                chapter = self.db.get_chapter(int(item["chapter_no"]))
                if not chapter or chapter["status"] != "accepted":
                    continue
                source = {key: chapter[key] for key in ("chapter_no", "version", "content_hash", "path")}
                try:
                    if item["source"] != source:
                        self.update_pending_work(item["id"], status="superseded", resolution={
                            "source": source, "reason": "已接受正史来源已变化；旧问题和恢复日志保留审计，不套用旧恢复动作。"})
                    else:
                        self._finish_projection_pending_work(chapter)
                except (OSError, UnicodeError, ValueError, KeyError, TypeError, sqlite3.Error, ProjectError) as exc:
                    self.recovery_warnings.append(f"第 {chapter['chapter_no']} 章投影待办核验未完成：{exc}")
            elif item["kind"] == "planning_source":
                from .planning_pipeline import load_active_planning
                try:
                    active = load_active_planning(self)
                except (ProjectError, ValidationGateError, ValueError, OSError):
                    continue
                if active:
                    self.update_pending_work(item["id"], status="completed",
                        resolution={"run_id": active[0]["trace_id"], "revision_no": active[0].get("revision_no", 1)})

    def _reconcile_completed_discussions(self, *, current_pass=None) -> None:
        """Retire resolved review risks separately from unfinished acceptance work."""
        from datetime import datetime
        active = self.db.list_collaboration_messages(active_only=True, limit=500)
        receipts: dict[int, dict[str, Any] | None] = {}
        passes = {}
        def accepted(number: int, created: str, version: int | None = None, *, repeated_accept: bool = False) -> bool:
            chapter = self.db.get_chapter(number)
            if not chapter or (version is not None and chapter["version"] != version):
                return False
            if number not in receipts:
                receipts[number] = self.completed_acceptance_receipt(number)
            if not receipts[number]:
                return False
            try:
                return repeated_accept or datetime.fromisoformat(chapter["accepted_at"]) >= datetime.fromisoformat(created)
            except (ValueError, TypeError, KeyError):
                return False
        completed: set[str] = set()
        for item in active:
            if item.get("message_type") not in {"risk", "task_assignment"}:
                continue
            number, created = item.get("chapter_no"), item["created_at"]
            if number and item["message_type"] == "risk" and current_pass is not None:
                chapter = self.db.get_chapter(int(number))
                review = self.db.latest_review_record(int(number))
                if chapter and review and (item.get("chapter_version") is None or item["chapter_version"] <= chapter["version"]):
                    try:
                        if number not in passes:
                            passes[number] = current_pass(int(number))
                        passed = passes[number]
                        if (passed and passed.get("source_hash") == chapter["content_hash"]
                                and datetime.fromisoformat(review["created_at"]) >= datetime.fromisoformat(created)):
                            completed.add(item["message_id"])
                            continue
                    except (ProjectError, ValidationGateError, ValueError, OSError, TypeError, KeyError):
                        pass
            if number and accepted(int(number), created, item.get("chapter_version")):
                completed.add(item["message_id"])
                continue
            # An accept-only duplicate may have been reported after acceptance.
            # Read its actual local route, never infer intent from error wording.
            run_id = str(item.get("run_id") or "")
            if number and item.get("sender_role") == "coordinator" and re.fullmatch(r"[\w+-]+", run_id):
                try:
                    events = (self.internal / "runs" / run_id / "events.jsonl").read_text(encoding="utf-8").splitlines()
                    routes = [event.get("metadata", {}) for line in events if (event := json.loads(line)).get("stage") == "session.route"]
                    if len(routes) == 1 and routes[0].get("action") == "accept" and routes[0].get("chapter_no") == number and accepted(int(number), created, item.get("chapter_version"), repeated_accept=True):
                        completed.add(item["message_id"])
                        continue
                except (OSError, ValueError, TypeError, AttributeError):
                    pass
            if number is not None:
                continue
            batch_ids = [ref[6:] for ref in item.get("evidence_refs", []) if isinstance(ref, str) and re.fullmatch(r"batch:batch-[\w-]+", ref)]
            if len(batch_ids) != 1:
                continue
            try:
                batch = json.loads((self.internal / "batches" / f"{batch_ids[0]}.json").read_text(encoding="utf-8"))
                first, last = batch["start_chapter_no"], batch["end_chapter_no"]
                versions = {entry["chapter_no"]: entry["version"] for entry in batch["chapters"]}
                if (batch["batch_id"] == batch_ids[0] and batch["status"] == "accepted" and 0 < first <= last
                        and all(number in versions and accepted(number, created, versions[number]) for number in range(first, last + 1))):
                    completed.add(item["message_id"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if completed:
            # Resolve individual old messages, preserving newer questions in the same thread.
            with self.db.connect() as connection:
                connection.executemany("UPDATE collaboration_messages SET status='resolved',resolved_at=? WHERE message_id=? AND status IN ('pending','responded','escalated')",
                    [(utc_now(), message_id) for message_id in completed])
                connection.commit()
            self.db.reconcile_collaboration_queue()

    def completed_acceptance_receipt(self, chapter_no: int) -> dict[str, Any] | None:
        """A prior complete commit can satisfy a repeated accept-only request."""
        chapter = self.db.get_chapter(chapter_no)
        if not chapter or chapter["status"] != "accepted" or self.db.canonical_content_migration_required():
            return None
        body = self.db.canonical_chapter_content(chapter_no)
        path = self.resolve_user_path(chapter["path"])
        if not body or content_hash(body) != chapter["content_hash"]:
            return None
        try:
            if not path.is_file() or content_hash(path.read_text(encoding="utf-8")) != chapter["content_hash"]:
                return None
        except (OSError, UnicodeError):
            return None
        with self.db.connect() as connection:
            rows = connection.execute("SELECT value_json FROM metadata WHERE key LIKE ?", (f"workflow_accept:%:{chapter_no}",)).fetchall()
        for row in rows:
            receipt = json.loads(row["value_json"])
            if (same_acceptance_version(chapter, receipt)
                    and receipt.get("path") == chapter["path"]
                    and all(receipt.get("post_commit", {}).get(step) == "completed" for step in ("settings", "checkpoint"))):
                return receipt
        return None

    def _reconcile_workflow_outputs(self, items: list[dict[str, Any]], *, current_pass: Callable[[int], dict[str, Any] | None] | None = None) -> None:
        """依据较新的正式接受稿归档旧正文断点，不重放请求，也不代替审核或接受。

        接受时间必须晚于旧待办，避免把后来新提的审查/改稿要求误判完成。
        正文已接受时仍检查原任务的收尾回执。未完成的附属项保持等待，不重放正文。
        """
        if self.db.canonical_content_migration_required():
            return
        from datetime import datetime
        def later(value: str | None, created: str | None) -> bool:
            """旧数据缺日期或日期格式异常时保留待核，不猜测先后关系。"""
            try:
                return bool(value and created and datetime.fromisoformat(value) >= datetime.fromisoformat(created))
            except (ValueError, TypeError):
                return False
        active = None
        active_checked = False
        task_runs = None
        validated: dict[int, dict[str, Any] | None] = {}
        accept_actions = {"accept", "review_accept", "write_review_accept", "revise_review_accept",
                          "continue_run", "batch_accept", "batch_draft_accept"}
        # write仅兼容历史动作名；当前写草稿动作是write_draft。
        # revise_draft/revise_review不在此列，不能仅凭旧章已接受核销新的改稿要求。
        prose_stages = {"write", "write_draft", "write_review", "batch_draft", "review"}
        for item in items:
            if item.get("kind") != "workflow" or item.get("status") in {"superseded", "rejected", "running"}:
                continue
            # 旧版可能凭正文回执误报完成，只有留有收尾线索的已结束任务需要重新核对。
            if item.get("status") == "completed" and not (isinstance(item.get("resolution"), dict)
                    and item["resolution"].get("pending_finalization_ids")):
                continue
            intent = item.get("intent") or {}
            action = intent.get("action")
            task_id = item.get("source", {}).get("task_id")
            if task_id and (self.internal / "studio.db").is_file():
                if task_runs is None:
                    from .studio import StudioDatabase
                    task_runs = StudioDatabase(self.internal / "studio.db")
                latest_run = task_runs.latest_task_run_for_settings(task_id)
                if (latest_run and latest_run.get("method") == "conversation.send"
                        and latest_run.get("settings_snapshot", {}).get("status") == "captured"
                        and latest_run["settings_snapshot"].get("novel_id") == self.project_id
                        and latest_run.get("run_id") != item.get("run_id")
                        and latest_run.get("status") in {"failed", "interrupted", "cancelled", "waiting_user", "waiting_condition"}
                        and later(latest_run.get("started_at"), item.get("updated_at"))):
                    item = self.update_pending_work(item["id"], run_id=latest_run["run_id"],
                        status="interrupted" if latest_run["status"] == "cancelled" else latest_run["status"],
                        resolution=latest_run.get("error_message") or latest_run.get("summary") or "请查看本次实际运行结果。",
                        previous_run_id=item.get("run_id"))
            if action == "story_settings_manage":
                change = intent.get("setting_change", {})
                expected = change.get("expected_revision")
                if (change.get("operation") == "record_supplement" and type(expected) is int and expected > 0
                        and change.get("collection_id") and change.get("record_id")):
                    from .story_settings import StorySettingsService
                    service = StorySettingsService(self)
                    record = next((value for value in service.records(change["collection_id"])
                                   if value["record_id"] == change["record_id"]), None)
                    collection = next((value for value in service.list_collections()
                                       if value["collection_id"] == change["collection_id"]), None)
                    live = service._context_record(record, collection, None, {}) if record and collection else None
                    if (live and live.get("status") == "verified_reference"
                            and live.get("revision", 0) > expected and not live.get("classification_issues")
                            and any(event.get("action") == "record_supplement" and event.get("revision", 0) > expected
                                    and later(event.get("at"), item.get("created_at")) for event in record.get("history", []))):
                        self.update_pending_work(item["id"], status="superseded", resolution={
                            "record_id": record["record_id"], "revision": record["revision"],
                            "reason": "同一设定已由后续补充并核对的新修订接管；旧失败留档，不重复按旧修订号写入，也不代表其他设定检查完成。"})
                        key = item.get("source", {}).get("conversation")
                        pending = self.db.get_metadata(key) if isinstance(key, str) and key else None
                        if isinstance(pending, dict) and pending.get("task_id") == item.get("source", {}).get("task_id"):
                            self.db.set_metadata(key, {**pending, "status": "superseded"})
                continue
            span = self._pending_work_chapter_range(item)
            if span is None:
                continue
            first, last = span
            # 按总字数运行的目标不能靠“起始章已接受”算完成，须另核终点证据。
            if action == "continue_run" and intent.get("target_characters") and not intent.get("end_chapter_no"):
                continue
            status, resolution = None, None
            if action in accept_actions or action in prose_stages:
                chapters = [self.db.get_chapter(number) for number in range(first, last + 1)]
                if (all(chapter and chapter["status"] == "accepted" and (later(chapter.get("accepted_at"), item.get("created_at"))
                            or action in {"accept", "batch_accept"} and self.completed_acceptance_receipt(chapter["chapter_no"])) for chapter in chapters)
                        and all((body := self.db.canonical_chapter_content(chapter["chapter_no"]))
                                and content_hash(body) == chapter["content_hash"] for chapter in chapters)):
                    original_span = (intent.get("chapter_no"), intent.get("end_chapter_no") or intent.get("chapter_no"))
                    receipts = {chapter["chapter_no"]: self.db.get_metadata(f"workflow_accept:{task_id}:{chapter['chapter_no']}", {})
                                for chapter in chapters} if task_id else {}
                    own_commits = bool(receipts) and all(
                        (receipt := receipts[chapter["chapter_no"]]).get("version") == chapter["version"]
                        and receipt.get("content_hash") == chapter["content_hash"]
                        and receipt.get("path") == chapter["path"] for chapter in chapters)
                    unfinished = {number for number, receipt in receipts.items() if any(
                        receipt.get("post_commit", {}).get(step) != "completed" for step in ("settings", "checkpoint"))}
                    pending_tails = [work["id"] for work in items if work.get("kind") == "accept_finalization"
                                     and work.get("chapter_no") in unfinished
                                     and work.get("status") not in {"completed", "superseded", "rejected"}
                                     and work.get("source", {}).get("task_id") == task_id
                                     and all(work["source"].get(key) == receipts[work["chapter_no"]].get(key)
                                             for key in ("version", "content_hash"))]
                    # 正文完成与任务完成分别从原回执核验，其他任务的稿只能接管旧断点。
                    if action in accept_actions and span == original_span and own_commits:
                        status = "waiting_condition" if unfinished else "completed"
                        reason = "正文已入正史，仍有本地收尾待处理。" if unfinished else "目标范围已入正史，收尾已完成。"
                    else:
                        status, reason = "superseded", "目标范围已由其他正式验收稿接管，旧正文断点留档。"
                    resolution = {"reason": reason,
                        "chapter_range": [first, last], "original_chapter_range": list(original_span),
                        "scope_basis": "用户原话与所存目标明确一致的单章范围" if span != original_span else "原结构化章节范围",
                        "pending_finalization_ids": pending_tails,
                        "chapters": [{key: chapter[key] for key in ("chapter_no", "version", "content_hash")} for chapter in chapters]}
                elif action == "review" and current_pass is not None:
                    reports = []
                    for number in range(first, last + 1):
                        if number not in validated:
                            validated[number] = current_pass(number)
                        record = self.db.latest_review_record(number)
                        reviewed = validated[number]
                        if not reviewed or not record:
                            break
                        if not later(record.get("created_at"), item.get("created_at")):
                            break
                        reports.append({"chapter_no": number, "review_id": record["id"], "source_hash": reviewed["source_hash"]})
                    if len(reports) == last - first + 1:
                        status = "superseded"
                        resolution = {"reason": "同范围已取得当前来源的有效通过报告，旧审查断点留档，不重复补审。", "reviews": reports}
            elif action in {"plan", "redesign_story", "plan_next_arc"}:
                if not active_checked:
                    from .planning_pipeline import load_active_planning
                    try:
                        active = load_active_planning(self)
                    except (ProjectError, ValidationGateError, ValueError, OSError):
                        pass
                    active_checked = True
                if active and later(active[0].get("published_at"), item.get("created_at")):
                    start = first + 1 if action == "redesign_story" else first
                    covered = set(self.db.accepted_chapter_numbers(start, last)) | {card.chapter_no for card in active[3].chapters}
                    if (all(number in covered for number in range(start, last + 1))
                            and (not intent.get("planning_total_chapters") or intent["planning_total_chapters"] == max(volume.chapter_end for volume in active[1].volumes))
                            and (not intent.get("planning_volume_count") or intent["planning_volume_count"] == len(active[1].volumes))):
                        status = "superseded"
                        resolution = {"reason": "后续正式规划已覆盖这一范围，旧失败任务留档，继续使用当前生效版。",
                                      "run_id": active[0]["trace_id"], "revision_no": active[0].get("revision_no")}
            if status and (item.get("status") != status or item.get("resolution") != resolution):
                self.update_pending_work(item["id"], status=status, resolution=resolution)
                key = item.get("source", {}).get("conversation")
                pending = self.db.get_metadata(key) if isinstance(key, str) and key else None
                if isinstance(pending, dict) and pending.get("task_id") == item.get("source", {}).get("task_id"):
                    self.db.set_metadata(key, {**pending, "status": status})

    @classmethod
    def create(cls, root: str | Path, brief: BookBrief) -> "InkFlowProject":
        project_root = Path(root).resolve()
        project_root.mkdir(parents=True, exist_ok=True)
        internal = project_root / ".inkflow"
        if (internal / "project.json").exists():
            raise ProjectError(f"项目已经存在：{project_root}")
        for path in (
            project_root / "chapters",
            project_root / "reviews",
            internal / "runs",
            internal / "cache",
            internal / "index",
            internal / "trash",
            internal / "references" / "raw",
            internal / "references" / "features",
            internal / "checkpoints",
        ):
            path.mkdir(parents=True, exist_ok=True)
        project_id = f"inkflow-{content_hash(str(project_root))[:10]}"
        atomic_write_json(
            internal / "project.json",
            {
                "project_id": project_id,
                "product": "墨流 / InkFlow",
                "schema_version": 1,
                "created_at": utc_now(),
                "permission_profile": "trusted_workspace",
                "trace_level": "full",
                "show_provider_reasoning": False,
            },
        )
        database = ProjectDatabase(internal / "inkflow.db")
        database.set_brief(brief)
        database.set_metadata("project_id", project_id)
        atomic_write_text(project_root / "BOOK.md", render_book_brief(brief))
        atomic_write_text(
            project_root / "PLAN.md",
            "# 小说规划\n\n> 尚未生成四级规划。请在编辑器中让墨流执行 `novel_plan_generate`。\n",
        )
        atomic_write_text(
            project_root / "STATE.md",
            "# 当前正史状态\n\n> 尚无已接受章节。草稿不会进入正史。\n",
        )
        return cls(project_root)

    @property
    def project_id(self) -> str:
        return str(self.config["project_id"])

    def latest_accepted_quality_hold(self) -> dict[str, Any] | None:
        """Expose a narrow legacy review defect before later chapters depend on it."""

        if self.db.canonical_content_migration_required():
            return None
        chapter_no = self.db.latest_accepted_chapter_no()
        if chapter_no < 1:
            return None
        chapter = self.db.get_chapter(chapter_no)
        review = self.db.latest_review_record(chapter_no)
        if not chapter or not review:
            return None
        content = self.db.canonical_chapter_content(chapter_no)
        if content is None or content_hash(content) != chapter["content_hash"]:
            return None
        resolutions = self.db.list_agent_artifacts(
            chapter_no=chapter_no, artifact_type="accepted_continuity_resolution", limit=50,
        )
        current_resolution = None
        for artifact in resolutions:
            data = artifact["data"]
            if (artifact["chapter_version"] == int(chapter["version"])
                    and data.get("source_review_id") == review["id"]
                    and data.get("new_hash") == chapter["content_hash"]):
                if artifact["status"] == "user_approved":
                    return None
                if artifact["status"] == "user_rejected":
                    return {"chapter_no": chapter_no, "source_hash": chapter["content_hash"],
                        "stage": "user_rejected", "first_evidence": "", "second_evidence": "",
                        "reason": "你已拒绝当前修订版，等待按理由续修和复核。",
                        "detail": data["reason"], "decision_id": artifact["artifact_id"]}
                if artifact["status"] == "verified":
                    current_resolution = artifact
        if review["chapter_version"] == int(chapter["version"]):
            if current_resolution:
                return None
            conflict = legacy_accepted_conflict(review["report"], content)
        elif current_resolution and current_resolution["data"].get("old_hash") != chapter["content_hash"]:
            conflict = legacy_accepted_conflict(review["report"], content, require_source_hash=False)
            original_evidence_found = conflict is not None
            if not conflict:
                anchor = str(current_resolution["data"].get("verification", {}).get("anchor_excerpt") or "")
                conflict = {
                    "first_evidence": anchor if anchor in content else "",
                    "second_evidence": "",
                    "detail": "原审查引文在当前修订版中已变化，请打开正文核对本次修改和前后因果。",
                }
            if conflict:
                conflict["reason"] = f"第 {chapter_no} 章的自动修订已保存，但仍需你核对当前版本；通过或写下拒绝原因。"
                conflict["detail"] = (
                    ("原审核指出：" if original_evidence_found else "") + str(conflict.get("detail") or "")
                    + " 自动复核自述："
                    + str(current_resolution["data"].get("verification", {}).get("reason") or "未提供说明")
                    + "。请重点核对前后动作及物品去向。"
                )
        else:
            return None
        return {
            "chapter_no": chapter_no,
            "source_hash": chapter["content_hash"],
            "stage": "repair_confirmation" if review["chapter_version"] != int(chapter["version"]) else "legacy_review",
            **conflict,
        } if conflict else None

    def approve_accepted_quality_hold(self, chapter_no: int, expected_hash: str) -> dict[str, Any]:
        """Record a user's explicit choice to keep the existing wording, not an AI pass."""
        with project_write_lock_sync(self.root):
            hold = self.latest_accepted_quality_hold()
            chapter = self.db.get_chapter(chapter_no)
            review = self.db.latest_review_record(chapter_no)
            if (not hold or int(hold["chapter_no"]) != chapter_no or not chapter or not review
                    or chapter["status"] != "accepted" or chapter["content_hash"] != expected_hash
                    or self.db.latest_accepted_chapter_no() != chapter_no):
                raise ProjectError("待核问题或正史版本已变化；请刷新后重新决定，未解除复核提醒。")
            content = self.db.canonical_chapter_content(chapter_no)
            path = self.root / str(chapter["path"])
            if (content is None or content_hash(content) != expected_hash or not path.is_file()
                    or content_hash(path.read_text(encoding="utf-8")) != expected_hash):
                raise ProjectError("数据库与正文文件不一致；不能按旧版本记录用户决定。")
            artifact = self.db.save_agent_artifact(
                artifact_type="accepted_continuity_resolution",
                run_id=f"user-hold-{chapter_no}-{uuid.uuid4().hex[:8]}",
                role="coordinator",
                chapter_no=chapter_no, chapter_version=int(chapter["version"]),
                dimension="continuity", status="user_approved",
                data={"source_review_id": review["id"], "old_hash": expected_hash,
                      "new_hash": expected_hash, "decision_by": "user",
                      "decision": "keep_current_text", "hold": hold},
            )
            resolutions = self.db.list_agent_artifacts(chapter_no=chapter_no,
                artifact_type="accepted_continuity_resolution", limit=200)
            for item in self.pending_work(chapter_no=chapter_no):
                if item["kind"] != "accepted_repair" or item.get("chapter_no") != chapter_no:
                    continue
                if hold.get("decision_id") and item["source"].get("decision_id") != hold["decision_id"]:
                    continue
                origin = next((value for value in resolutions
                    if value["artifact_id"] == item["source"].get("decision_id")
                    and value["status"] == "user_rejected"), None)
                if origin is None or origin["data"].get("source_review_id") != review["id"]:
                    continue
                hashes = {origin["data"]["new_hash"]}
                # ponytail: bounded artifact history; explicit audit lookup if more than 200 repairs are needed.
                for repair in reversed(resolutions):
                    data = repair["data"]
                    if (repair["status"] == "verified" and data.get("source_review_id") == review["id"]
                            and repair["chapter_version"] >= origin["chapter_version"]
                            and data.get("old_hash") in hashes):
                        hashes.add(data.get("new_hash"))
                if expected_hash in hashes:
                    self.update_pending_work(item["id"], status="completed",
                        resolution={"decision_by": "user", "decision": "keep_current_text",
                            "decision_id": artifact["artifact_id"], "source_decision_id": origin["artifact_id"],
                            "version": chapter["version"], "content_hash": expected_hash})
            return {"chapter_no": chapter_no, "version": int(chapter["version"]),
                    "content_hash": expected_hash, "decision": "user_approved",
                    "artifact_id": artifact["artifact_id"],
                    "summary": "已按你的选择保留当前正文并解除这处提醒；这不是模型复核通过。"}

    def reject_accepted_quality_hold(self, chapter_no: int, expected_hash: str, reason: str) -> dict[str, Any]:
        reason = reason.strip()
        if not reason or len(reason) > 4000:
            raise ProjectError("请填写 1～4000 字的明确拒绝理由。")
        with project_write_lock_sync(self.root):
            hold = self.latest_accepted_quality_hold()
            chapter = self.db.get_chapter(chapter_no)
            review = self.db.latest_review_record(chapter_no)
            if (not hold or hold["chapter_no"] != chapter_no or not chapter or not review
                    or chapter["status"] != "accepted" or chapter["content_hash"] != expected_hash):
                raise ProjectError("待核问题或当前正文已变化，请刷新后重新决定。")
            content = self.db.canonical_chapter_content(chapter_no)
            path = self.resolve_user_path(chapter["path"])
            if (content is None or content_hash(content) != expected_hash or not path.is_file()
                    or content_hash(path.read_text(encoding="utf-8")) != expected_hash):
                raise ProjectError("正文来源不一致，未按旧版本记录拒绝。")
            artifact = self.db.save_agent_artifact(artifact_type="accepted_continuity_resolution",
                run_id=f"user-reject-{uuid.uuid4().hex}", role="coordinator", chapter_no=chapter_no,
                chapter_version=chapter["version"], dimension="continuity", status="user_rejected",
                data={"decision_by": "user", "decision": "reject_current_repair", "reason": reason,
                      "source_review_id": review["id"], "old_hash": expected_hash, "new_hash": expected_hash,
                      "hold": hold})
            self.record_pending_work(kind="accepted_repair", reason=reason,
                next_action="按用户拒绝理由定向续修并复核，保留旧版；必要创作选择先询问。",
                source={"decision_id": artifact["artifact_id"], "version": chapter["version"], "content_hash": expected_hash,
                        "source_review_id": review["id"]},
                intent={"action": "repair_accepted", "chapter_no": chapter_no, "authorization": "proposed",
                        "requested_outcome": "按用户拒绝理由定向修复已接受章节并复核",
                        "visible_reason": "已有独立用户拒绝决定，等待明确续修授权。",
                        "operation_instruction": f"用户决定 ID：{artifact['artifact_id']}。请按以下拒绝理由局部修复并重新审核，保留旧版：{reason}"[:4000]},
                chapter_no=chapter_no, status="waiting_condition")
            return {"chapter_no": chapter_no, "version": chapter["version"], "content_hash": expected_hash,
                    "decision_id": artifact["artifact_id"], "summary": "已单独记录你的拒绝理由，当前正文保留，继续等待续修和复核。"}

    def accepted_revision_impact(self, chapter_no: int) -> dict[str, Any]:
        chapter = self.db.get_chapter(chapter_no)
        later = [{key: row[key] for key in ("chapter_no", "version", "content_hash", "path")}
                 for row in self.db.accepted_chapters() if row["chapter_no"] > chapter_no]
        with self.db.connect() as connection:
            own_facts = [row["fact_id"] for row in connection.execute("SELECT fact_id FROM facts WHERE source_chapter=?", (chapter_no,))]
            evidence_rows = connection.execute("SELECT key,value_json FROM metadata WHERE key LIKE 'memory.evidence:%'").fetchall()
        references = [row["key"].split(":", 1)[1] for row in evidence_rows
                      if any(ref.get("source_chapter") == chapter_no for ref in json.loads(row["value_json"]))]
        return {"source": {key: chapter[key] for key in ("chapter_no", "version", "content_hash", "path")} if chapter else None,
                "downstream_chapters": later, "source_fact_ids": own_facts, "referencing_fact_ids": references,
                "coverage": "direct_evidence_and_conservative_later_chapters",
                "explanation": "直接证据引用可定位；后续章是待核范围，不表示已证实每章都依赖这处改动。"}

    def _canonical_content_migration_preflight(self) -> tuple[dict[str, Any], dict[str, Any], dict[int, str]]:
        snapshot = self.db.canonical_content_sources()
        checks: list[dict[str, Any]] = []
        verified: dict[int, str] = {}
        for source in snapshot["sources"]:
            if not source["canonical_missing"]:
                continue
            check = {**source, "observed_hash": None, "reason": ""}
            try:
                path = self.resolve_user_path(str(source["path"]))
                if not path.is_file():
                    raise ProjectError("正文文件不存在或不是普通文件")
                text = path.read_text(encoding="utf-8")
                check["observed_hash"] = content_hash(text)
                if check["observed_hash"] == source["content_hash"]:
                    verified[int(source["chapter_no"])] = text
                else:
                    check["reason"] = "当前 Markdown 与已接受版本哈希不同，保留改稿，不自动回填"
            except (OSError, UnicodeError, ProjectError) as exc:
                check["reason"] = str(exc)
            checks.append(check)
        required = bool(snapshot["schema_required"] or checks)
        token = "canon-migration-" + content_hash(json.dumps(
            {"project_id": self.project_id, "snapshot": snapshot, "checks": checks},
            ensure_ascii=False, sort_keys=True,
        ))[:24]
        unresolved = [check for check in checks if check["reason"]]
        impact = (
            "会先在 .inkflow/backups 创建并核验 SQLite 备份，再在同一事务内增补正文列及回填缺失正文；"
            f"仅回填与原已接受版本哈希一致的 {len(verified)} 章，不修改章节版本、审查、事实或用户文件。"
            + ("不能自动回填：" + "；".join(f"第 {row['chapter_no']} 章：{row['reason']}" for row in unresolved) + "。可修复原文件后重新确认。" if unresolved else "")
            if required else "当前项目已具备可恢复的 SQLite 正史正文，无需升级。"
        )
        status = {
            "required": required,
            "confirmation_token": token if required else "",
            "accepted_chapter_count": len(snapshot["sources"]),
            "schema_required": snapshot["schema_required"],
            "missing_content_count": len(checks),
            "verified_chapter_count": len(verified),
            "source_checks": checks,
            "impact": impact,
        }
        return status, snapshot, verified

    def canonical_content_migration_status(self) -> dict[str, Any]:
        """Describe sources, hash mismatches and backup impact without applying changes."""
        return self._canonical_content_migration_preflight()[0]

    def apply_canonical_content_migration(self, confirmation_token: str) -> dict[str, Any]:
        """Back up and upgrade legacy projects after the user has explicitly confirmed."""

        with project_write_lock_sync(self.root):
            status, snapshot, verified = self._canonical_content_migration_preflight()
            if not status["required"]:
                return {**status, "applied": False, "message": "当前项目无需升级。"}
            if confirmation_token != status["confirmation_token"]:
                raise ProjectError("正史正文升级确认缺失或来源已变化；请重新查看逐章影响并确认。")
            backups = self.resolve_user_path(".inkflow/backups", allow_internal=True)
            backups.mkdir(parents=True, exist_ok=True)
            backup_path = backups / f"inkflow-before-canon-content-{utc_now().replace(':', '').replace('+00:00', 'Z')}-{uuid.uuid4().hex[:8]}.db"
            # A raw file copy can miss uncheckpointed WAL pages.  SQLite's
            # backup API creates a transactionally consistent local snapshot.
            with self.db.connect() as source:
                destination = sqlite3.connect(backup_path)
                try:
                    source.backup(destination)
                    integrity = destination.execute("PRAGMA quick_check").fetchall()
                    if integrity != [("ok",)]:
                        raise ProjectError(f"正史数据库备份未通过完整性核验：{integrity}；未执行迁移。")
                finally:
                    destination.close()
            refreshed, refreshed_snapshot, refreshed_verified = self._canonical_content_migration_preflight()
            if refreshed["confirmation_token"] != status["confirmation_token"]:
                raise ProjectError("备份期间正史来源或文件变化，备份已保留，尚未迁移；请重新确认。")
            backfilled = self.db.migrate_canonical_content(
                expected_sources=refreshed_snapshot, verified_contents=refreshed_verified,
                audit={"backup_path": str(backup_path), "confirmed_token": confirmation_token,
                       "sources": snapshot, "source_checks": status["source_checks"], "applied_at": utc_now()},
            )
            unresolved = [int(row["chapter_no"]) for row in status["source_checks"] if row["reason"]]
            self.recovery_warnings = self.recover_accepted_chapter_projections()
            return {
                **self.canonical_content_migration_status(),
                "applied": True,
                "backup_path": str(backup_path),
                "backfilled_chapters": len(backfilled),
                "unresolved_chapters": unresolved,
                "message": "已核验本地备份并完成可恢复正史正文升级。" if not unresolved else "已完成可验证正文回填；未解决章节保留断点与原因，修复原文件后可再次确认回填。",
            }

    def resolve_user_path(self, relative_path: str | Path, *, allow_internal: bool = False) -> Path:
        candidate = (self.root / relative_path).resolve()
        if not candidate.is_relative_to(self.root):
            raise ProjectError("路径越出小说项目根目录。")
        if not allow_internal and candidate.is_relative_to(self.internal):
            raise ProjectError("通用文件工具不能直接修改 .inkflow；请调用对应的结构化工具。")
        return candidate

    def read_file(self, relative_path: str) -> str:
        path = self.resolve_user_path(relative_path)
        if not path.is_file():
            raise ProjectError(f"文件不存在：{relative_path}")
        return path.read_text(encoding="utf-8")

    def write_file(self, relative_path: str, content: str, *, overwrite: bool = True) -> Path:
        with project_write_lock_sync(self.root):
            path = self.resolve_user_path(relative_path)
            if path.exists() and not overwrite:
                raise ProjectError(f"文件已经存在：{relative_path}")
            return atomic_write_text(path, content)

    def delete_file(self, relative_path: str, *, permanent: bool = False) -> dict[str, Any]:
        with project_write_lock_sync(self.root):
            return self._delete_file_locked(relative_path, permanent=permanent)

    def _delete_file_locked(self, relative_path: str, *, permanent: bool = False) -> dict[str, Any]:
        path = self.resolve_user_path(relative_path)
        if not path.exists():
            raise ProjectError(f"目标不存在：{relative_path}")
        if permanent:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            return {"deleted": str(path), "recoverable": False}
        stamp = utc_now().replace(":", "").replace("+00:00", "Z")
        trash_id = f"{stamp}-file-{uuid.uuid4().hex[:10]}"
        trash_dir = self.internal / "trash" / trash_id
        trash_dir.mkdir(parents=True, exist_ok=False)
        destination = trash_dir / safe_filename(path.name)
        digest = content_hash(path.read_bytes()) if path.is_file() else ""
        shutil.move(str(path), str(destination))
        atomic_write_json(
            trash_dir / "manifest.json",
            {
                "operation": "file_delete",
                "trash_id": trash_id,
                "source": str(path),
                "source_relative_path": path.relative_to(self.root).as_posix(),
                "destination": str(destination),
                "content_hash": digest,
                "deleted_at": utc_now(),
            },
        )
        return {
            "deleted": str(path), "recoverable": True, "trash_id": trash_id,
            "trash_path": str(destination), "content_hash": digest,
        }

    def list_document_trash(self) -> list[dict[str, Any]]:
        """List recoverable user-file deletions, excluding internal rollback archives."""
        trash_root = (self.internal / "trash").resolve()
        if not trash_root.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for manifest_path in trash_root.glob("*/manifest.json"):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("operation") != "file_delete":
                    continue
                trash_dir = manifest_path.parent.resolve()
                if not trash_dir.is_relative_to(trash_root):
                    continue
                destination = Path(str(manifest.get("destination") or "")).resolve()
                if not destination.is_relative_to(trash_dir) or not destination.is_file():
                    continue
                relative = str(manifest.get("source_relative_path") or "").replace("\\", "/")
                if not relative:
                    continue
                target = self.resolve_user_path(relative)
                items.append({
                    "trash_id": str(manifest.get("trash_id") or trash_dir.name),
                    "relative_path": relative,
                    "deleted_at": str(manifest.get("deleted_at") or ""),
                    "content_hash": str(manifest.get("content_hash") or content_hash(destination.read_bytes())),
                    "restore_blocked": target.exists(),
                })
            except (OSError, ValueError, TypeError, json.JSONDecodeError, ProjectError):
                continue
        return sorted(items, key=lambda item: item["deleted_at"], reverse=True)

    def restore_document(self, trash_id: str, *, expected_hash: str = "") -> dict[str, Any]:
        with project_write_lock_sync(self.root):
            trash_root = (self.internal / "trash").resolve()
            trash_dir = (trash_root / str(trash_id)).resolve()
            if not trash_dir.is_relative_to(trash_root) or not trash_dir.is_dir():
                raise ProjectError("回收站项目不存在或已被移除。")
            manifest_path = trash_dir / "manifest.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ProjectError("回收站记录损坏，未恢复文件。") from exc
            if manifest.get("operation") != "file_delete":
                raise ProjectError("该回收项不是普通文件删除记录，不能从此入口恢复。")
            relative = str(manifest.get("source_relative_path") or "").replace("\\", "/")
            target = self.resolve_user_path(relative)
            if target.exists():
                raise ProjectError(f"原位置已有同名文件，未覆盖：{relative}。请先移动现有文件后再恢复。")
            destination = Path(str(manifest.get("destination") or "")).resolve()
            if not destination.is_relative_to(trash_dir) or not destination.is_file():
                raise ProjectError("回收站里的文件不存在，无法恢复。")
            digest = content_hash(destination.read_bytes())
            if expected_hash and digest != expected_hash:
                raise ProjectError("回收内容已变化，请刷新回收站后再恢复。")
            chapter_match = re.search(r"chapter_(\d+)\.draft\.md$", relative)
            existing = self.db.get_chapter(int(chapter_match.group(1))) if chapter_match else None
            if existing and existing.get("status") == "accepted":
                raise ProjectError("该章节已有正史，不能把草稿直接恢复为现行章节；请先另存为修订提案。")
            if existing and existing.get("status") == "draft" and str(existing.get("path") or "").replace("\\", "/") != relative:
                raise ProjectError("该章节已有另一份草稿记录，未覆盖。请先核对章节工作区。")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(destination), str(target))
            if chapter_match:
                chapter_no = int(chapter_match.group(1))
                title = str((existing or {}).get("title") or target.stem)
                try:
                    self.db.upsert_draft(chapter_no, title, relative, target.read_text(encoding="utf-8"))
                except Exception:
                    shutil.move(str(target), str(destination))
                    raise
            return {"restored": relative, "trash_id": str(trash_id), "content_hash": digest}

    def prepare_file_commit(self, final_relative: str | Path, content: str) -> dict[str, Any]:
        """Stage an accepted chapter before its SQLite transaction commits."""
        transactions = self.internal / "transactions"
        transactions.mkdir(parents=True, exist_ok=True)
        transaction_id = f"chapter-{uuid.uuid4().hex}"
        staged_path = transactions / f"{transaction_id}.md"
        journal_path = transactions / f"{transaction_id}.json"
        final_path = self.resolve_user_path(final_relative)
        state_path = self.resolve_user_path("STATE.md")
        previous_file_hash = self._projection_hash(final_path)
        previous_state_hash = self._projection_hash(state_path)
        chapter_no = int(final_path.stem.split("_")[-1])
        source_chapter = self.db.get_chapter(chapter_no)
        if not source_chapter:
            raise ProjectError("正史投影缺少已登记章节，未创建提交日志。")
        # Ordinary acceptance keeps the draft version; the sole accepted-repair
        # caller creates the next version in its guarded SQLite transaction.
        chapter_version = int(source_chapter["version"]) + (source_chapter["status"] == "accepted")
        atomic_write_text(staged_path, content)
        journal = {
            "transaction_id": transaction_id,
            "status": "prepared",
            "final_path": final_path.relative_to(self.root).as_posix(),
            "staged_path": staged_path.relative_to(self.root).as_posix(),
            "content_hash": content_hash(content),
            "chapter_no": chapter_no,
            "chapter_version": chapter_version,
            "source_version": int(source_chapter["version"]),
            "source_hash": str(source_chapter["content_hash"]),
            "previous_file_hash": previous_file_hash,
            "previous_state_hash": previous_state_hash,
            "created_at": utc_now(),
        }
        atomic_write_json(journal_path, journal)
        return {"journal_path": journal_path, "staged_path": staged_path, "final_path": final_path, **journal}

    def mark_file_commit_database(self, transaction: dict[str, Any]) -> None:
        journal_path = Path(transaction["journal_path"])
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        journal["status"] = "database_committed"
        journal["database_committed_at"] = utc_now()
        atomic_write_json(journal_path, journal)

    def finalize_file_commit(self, transaction: dict[str, Any]) -> None:
        """Finish only the projections whose pre-commit versions still match."""
        journal_path = Path(transaction["journal_path"])
        if not journal_path.exists():
            final_path = self.resolve_user_path(str(transaction.get("final_path", "")))
            expected_hash = str(transaction.get("content_hash", ""))
            chapter_no = int(final_path.stem.split("_")[-1])
            chapter = self.db.get_chapter(chapter_no)
            canonical = self.db.canonical_chapter_content(chapter_no)
            if (chapter and chapter["status"] == "accepted" and chapter["content_hash"] == expected_hash
                    and ("chapter_version" not in transaction or int(chapter["version"]) == int(transaction["chapter_version"]))
                    and self.resolve_user_path(str(chapter["path"])) == final_path
                    and canonical is not None and content_hash(canonical) == expected_hash
                    and final_path.is_file() and expected_hash and self._projection_hash(final_path) == expected_hash):
                desired_state = render_state(self.db.current_facts(), self.db.open_threads(), self.db.project_status())
                if self._projection_hash(self.resolve_user_path("STATE.md")) == content_hash(desired_state):
                    return
            raise ProjectError("正史提交日志不存在，且正文或状态投影尚未验证完成。")
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        final_path = self.resolve_user_path(str(journal["final_path"]))
        staged_path = (self.root / str(journal["staged_path"])).resolve()
        transactions = (self.internal / "transactions").resolve()
        if not staged_path.is_relative_to(transactions):
            raise ProjectError("正史事务暂存路径越界，已停止同步。")
        chapter_no = int(final_path.stem.split("_")[-1])
        chapter = self.db.get_chapter(chapter_no)
        expected_hash = str(journal["content_hash"])
        canonical_content = self.db.canonical_chapter_content(chapter_no)
        if (
            not chapter or chapter["status"] != "accepted"
            or ("chapter_no" in journal and int(journal["chapter_no"]) != chapter_no)
            or ("chapter_version" in journal and int(chapter["version"]) != int(journal["chapter_version"]))
            or str(chapter["path"]).replace("\\", "/") != str(journal["final_path"]).replace("\\", "/")
            or chapter["content_hash"] != expected_hash
            or canonical_content is None or content_hash(canonical_content) != expected_hash
        ):
            raise ProjectError("正史事务与数据库版本不一致，已保留日志等待核对。")
        final_hash = self._projection_hash(final_path)
        state_path = self.resolve_user_path("STATE.md")
        desired_state = render_state(self.db.current_facts(), self.db.open_threads(), self.db.project_status())
        desired_state_hash = content_hash(desired_state)
        state_hash = self._projection_hash(state_path)
        if final_hash not in {expected_hash, journal.get("previous_file_hash")}:
            raise ProjectError(f"第 {chapter_no} 章文件在提交后发生变化；正史已入库，原文件未被覆盖，等待用户核对。")
        if state_hash not in {desired_state_hash, journal.get("previous_state_hash")}:
            raise ProjectError("STATE.md 在提交后发生变化；正史已入库，用户文件未被覆盖，等待核对。")
        if final_hash != expected_hash:
            if staged_path.is_file() and self._projection_hash(staged_path) == expected_hash:
                if final_path.exists():
                    self._archive_projection(final_path)
                if self._projection_hash(final_path) != final_hash:
                    raise ProjectError(f"第 {chapter_no} 章文件在同步期间变化，已停止替换并保留事务日志。")
                final_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged_path, final_path)
            else:
                if final_path.exists():
                    self._archive_projection(final_path)
                if self._projection_hash(final_path) != final_hash:
                    raise ProjectError(f"第 {chapter_no} 章文件在同步期间变化，已停止替换并保留事务日志。")
                atomic_write_text(final_path, canonical_content)
        journal["status"] = "file_committed"
        journal["file_committed_at"] = utc_now()
        atomic_write_json(journal_path, journal)
        if self._projection_hash(state_path) not in {desired_state_hash, journal.get("previous_state_hash")}:
            raise ProjectError("STATE.md 在正文同步期间发生变化；已保留事务日志，未覆盖用户文件。")
        if self._projection_hash(state_path) != desired_state_hash:
            prior_state_hash = self._projection_hash(state_path)
            if state_path.exists():
                self._archive_projection(state_path)
            if self._projection_hash(state_path) != prior_state_hash:
                raise ProjectError("STATE.md 在同步期间变化，已停止替换并保留事务日志。")
            atomic_write_text(state_path, desired_state)
        staged_path.unlink(missing_ok=True)
        journal_path.unlink(missing_ok=True)

    @staticmethod
    def _projection_hash(path: Path) -> str | None:
        if not path.exists():
            return None
        if not path.is_file():
            raise ProjectError(f"投影路径不是普通文件：{path}")
        return content_hash(path.read_text(encoding="utf-8"))

    def _archive_projection(self, path: Path) -> None:
        """Keep the previous projection recoverable before atomic replacement."""
        stamp = utc_now().replace(":", "").replace("+00:00", "Z")
        trash_dir = self.internal / "trash" / f"projection-{stamp}-{uuid.uuid4().hex[:8]}"
        trash_dir.mkdir(parents=True, exist_ok=False)
        destination = trash_dir / safe_filename(path.name)
        shutil.copy2(path, destination)
        atomic_write_json(trash_dir / "manifest.json", {
            "source": str(path), "destination": str(destination),
            "archived_at": utc_now(), "reason": "accepted_projection_replaced",
        })

    def recover_pending_commits(self) -> list[str]:
        """Finish or discard accepted-chapter journals after a process crash."""
        transactions = self.internal / "transactions"
        if not transactions.exists():
            return []
        warnings: list[str] = []
        for journal_path in sorted(transactions.glob("chapter-*.json")):
            chapter = None
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                staged_path = (self.root / journal["staged_path"]).resolve()
                final_path = (self.root / journal["final_path"]).resolve()
                if not staged_path.is_relative_to(transactions.resolve()) or not final_path.is_relative_to(self.root):
                    warnings.append(f"已忽略越界的正史事务日志：{journal_path.name}")
                    continue
                chapter_no = int(Path(journal["final_path"]).stem.split("_")[-1])
                chapter = self.db.get_chapter(chapter_no)
                accepted = bool(chapter and chapter["status"] == "accepted")
                if not accepted:
                    if journal.get("status") != "prepared":
                        raise ProjectError("日志记录已入库，但当前数据库无对应正史；保留日志及暂存等待核对数据库来源。")
                    if (not chapter or chapter["status"] != "draft"
                            or chapter["content_hash"] != journal.get("source_hash", journal.get("content_hash"))
                            or ("source_version" in journal and int(chapter["version"]) != int(journal["source_version"]))):
                        raise ProjectError("未提交日志的原草稿来源已变化或缺失，保留日志及暂存等待核对。")
                    if staged_path.exists() and self._projection_hash(staged_path) != journal.get("content_hash"):
                        raise ProjectError("未提交暂存正文已变化，保留文件及日志等待核对。")
                    staged_path.unlink(missing_ok=True)
                    journal_path.unlink(missing_ok=True)
                    continue
                self.finalize_file_commit({"journal_path": journal_path})
                self._finish_projection_pending_work(chapter)
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError, sqlite3.Error, ProjectError) as exc:
                warning = f"正史事务恢复失败（{journal_path.name}）：{exc}"
                warnings.append(warning)
                self._record_projection_pending_work(chapter, warning, warnings)
        return warnings

    def _record_projection_pending_work(self, chapter: dict[str, Any] | None, reason: str, warnings: list[str]) -> None:
        if not chapter or chapter["status"] != "accepted":
            return
        try:
            self.record_pending_work(
                kind="accepted_projection", chapter_no=int(chapter["chapter_no"]), status="waiting_condition",
                source={key: chapter[key] for key in ("chapter_no", "version", "content_hash", "path")},
                reason=reason,
                next_action="核对原事务日志与原接受任务凭据，仅恢复本地投影；保留用户改稿，不重复接受或提交记忆。缺原数据库正文时先查看备份迁移影响。",
            )
        except (OSError, sqlite3.Error, ProjectError) as exc:
            warnings.append(f"投影待处理事项暂未保存：{exc}；请保留原事务日志。")

    def _finish_projection_pending_work(self, chapter: dict[str, Any], *, items: list[dict[str, Any]] | None = None) -> None:
        """收尾时仍核对当前正文、日志和状态文件；启动扫描可以复用一次待办查询。"""
        source = {key: chapter[key] for key in ("chapter_no", "version", "content_hash", "path")}
        if items is None:
            with self.db.connect() as connection:
                items = [json.loads(row["value_json"]) for row in connection.execute(
                    "SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%' AND json_extract(value_json,'$.kind')='accepted_projection'")]
        pending = [item for item in items if item["kind"] == "accepted_projection"
                   and item["source"] == source and item["status"] not in {"completed", "superseded", "rejected"}
                   and item.get("chapter_no") in {None, int(chapter["chapter_no"])}]
        if not pending:
            return
        current = self.db.get_chapter(int(chapter["chapter_no"]))
        if not current or current["status"] != "accepted" or any(current[key] != value for key, value in source.items()):
            return
        # An unresolved journal is still a recovery dependency, even when a
        # different journal has already made this chapter's projection match.
        for path in (self.internal / "transactions").glob("chapter-*.json"):
            journal = json.loads(path.read_text(encoding="utf-8"))
            if int(Path(journal["final_path"]).stem.split("_")[-1]) == int(chapter["chapter_no"]):
                return
        if self._projection_hash(self.resolve_user_path(str(chapter["path"]))) != chapter["content_hash"]:
            return
        canonical = self.db.canonical_chapter_content(int(chapter["chapter_no"]))
        if canonical is None or content_hash(canonical) != chapter["content_hash"]:
            return
        state = render_state(self.db.current_facts(), self.db.open_threads(), self.db.project_status())
        if self._projection_hash(self.resolve_user_path("STATE.md")) != content_hash(state):
            return
        for item in pending:
            self.update_pending_work(item["id"], status="completed", resolution={"source": source, "projection_status": "synced"})

    def recover_accepted_chapter_projections(self) -> list[str]:
        """Report projection drift; only a verified pending journal may auto-repair it."""

        warnings: list[str] = []
        with self.db.connect() as connection:
            pending = [json.loads(row["value_json"]) for row in connection.execute(
                "SELECT value_json FROM metadata WHERE key LIKE 'pending_work:%' AND json_extract(value_json,'$.kind')='accepted_projection'")]
        for chapter in self.db.accepted_chapters(include_content=True):
            chapter_no = int(chapter["chapter_no"])
            try:
                final_path = self.resolve_user_path(str(chapter["path"]))
            except ProjectError as exc:
                warning = f"第 {chapter_no} 章投影路径无效：{exc}；未改动文件。"
                warnings.append(warning)
                self._record_projection_pending_work(chapter, warning, warnings)
                continue
            canonical_content = chapter.get("content_text")
            if canonical_content is None:
                warning = f"第 {chapter_no} 章数据库中没有可恢复正文；请保留当前 Markdown 并走备份迁移。"
                warnings.append(warning)
                self._record_projection_pending_work(chapter, warning, warnings)
                continue
            expected_hash = content_hash(canonical_content)
            if expected_hash != chapter["content_hash"]:
                warning = f"第 {chapter_no} 章数据库正文与版本哈希不一致，已停止自动同步。"
                warnings.append(warning)
                self._record_projection_pending_work(chapter, warning, warnings)
                continue
            try:
                if self._projection_hash(final_path) == expected_hash:
                    if pending:
                        self._finish_projection_pending_work(chapter, items=pending)
                    continue
            except (OSError, UnicodeError, ValueError, KeyError, TypeError, sqlite3.Error, ProjectError) as exc:
                warning = f"第 {chapter_no} 章投影恢复核验未完成：{exc}；未改动该文件。"
                warnings.append(warning)
                self._record_projection_pending_work(chapter, warning, warnings)
                continue
            warning = f"第 {chapter_no} 章 Markdown 与正史数据库不一致或已被删除；未覆盖用户文件，请核对后恢复。"
            warnings.append(warning)
            self._record_projection_pending_work(chapter, warning, warnings)
        return warnings

    def run_powershell(self, command: str, timeout_seconds: int = 60) -> dict[str, Any]:
        from .config import Settings

        if not Settings.from_env(self.root).powershell_enabled:
            raise ProjectError("PowerShell 能力默认关闭。请先在设置中阅读影响并明确开启，再重试该命令。")
        if not command.strip():
            raise ProjectError("PowerShell 命令不能为空。")

        command_hash = content_hash(command)
        request = self.db.create_computer_action_request(command, command_hash, ttl_seconds=300)
        request_id = str(request["request_id"])
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            current = self.db.get_computer_action_request(request_id)
            if current is None:
                raise ProjectError("电脑操作确认请求丢失；没有执行任何命令。")
            if current["status"] in {"rejected", "expired"}:
                return {
                    "status": str(current["status"]),
                    "request_id": request_id,
                    "command_hash": command_hash,
                    "message": "用户未批准此命令；没有执行任何操作。",
                }
            if current["status"] == "approved":
                break
            time.sleep(0.25)
        else:
            # Listing pending requests also atomically marks expired tickets.
            self.db.list_pending_computer_action_requests()
            return {
                "status": "expired",
                "request_id": request_id,
                "command_hash": command_hash,
                "message": "等待确认超时；命令没有执行。请重新提出操作并在墨流弹窗中确认。",
            }

        with project_write_lock_sync(self.root):
            if not Settings.from_env(self.root).powershell_enabled:
                self.db.cancel_approved_computer_action(request_id, command_hash)
                raise ProjectError("PowerShell 权限已关闭；命令没有执行。")
            claimed = self.db.claim_approved_computer_action(request_id, command_hash)
            if claimed is None:
                raise ProjectError("电脑操作确认已失效或已被使用；命令没有执行。")
            try:
                result = self._run_powershell_locked(command, timeout_seconds)
            except Exception as exc:
                self.db.finish_computer_action_request(request_id, exit_code=None, error=str(exc))
                raise
            self.db.finish_computer_action_request(request_id, exit_code=int(result["exit_code"]))
            return {**result, "status": "completed" if int(result["exit_code"]) == 0 else "failed", "request_id": request_id}

    def _run_powershell_locked(self, command: str, timeout_seconds: int = 60) -> dict[str, Any]:
        from .config import Settings

        if not Settings.from_env(self.root).powershell_enabled:
            raise ProjectError("PowerShell 能力默认关闭。请先在设置中阅读影响并明确开启，再重试该命令。")
        if not command.strip():
            raise ProjectError("PowerShell 命令不能为空。")
        environment = os.environ.copy()
        environment["INKFLOW_PROJECT_ROOT"] = str(self.root)
        powershell = (
            Path(environment.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        completed = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=max(1, min(timeout_seconds, 600)),
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return {
            "cwd": str(self.root),
            "command_hash": content_hash(command),
            "exit_code": completed.returncode,
            "stdout": completed.stdout[-20_000:],
            "stderr": completed.stderr[-20_000:],
        }


def render_book_brief(brief: BookBrief) -> str:
    rules = "\n".join(f"- {item}" for item in brief.user_rules) or "- 暂无额外规则"
    return f"""# {brief.title}

## 项目契约

- 题材：{brief.genre}
- 目标读者：{brief.target_audience}
- 主角：{brief.protagonist}
- 核心卖点：{brief.core_selling_point or '待规划时细化'}
- 单章目标：{brief.target_chapter_words} 字
- 预计规模：{brief.estimated_volumes} 卷 / {brief.estimated_chapters} 章

## 故事前提

{brief.premise}

## 用户规则

{rules}

> 本文件是数据库的人类可读投影。修改后应通过墨流的计划补丁工具导入，不要让宿主 Agent 直接改数据库。
"""
