"""One request-scoped budget and public event stream for nested workflows."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4
from dataclasses import dataclass, field
import time
import warnings
from typing import Any, Callable

from .errors import ProviderError
from .model_usage import normalized_usage


COMPLETION_ATTEMPT_LIMIT = 10  # 同任务同节点的累计处理上限；续接不重置历史次数。


def _attempt_summary(fragment: dict[str, Any]) -> str:
    """把本地整理决策与本次实报分开解释，不从前缀长度推断命中或外部服务状态。"""
    if not fragment.get("request_sent"):
        return "请求未记为已发送，无法确认缓存命中。"
    info = fragment.get("diagnostic") or {}
    action = info.get("session_context_action_reason")
    role = {"editor": "编辑", "coordinator": "协调", "writer": "写作", "reviewer": "审查",
            "memory_keeper": "记忆整理"}.get(fragment.get("role"), "模型")
    # 只根据这次实际异常解释。接收失败不能推断账户、费用或服务端是否已完成。
    failures = {
        "ValidationError": "返回内容没有通过格式或字段校验，请查看缺项。",
        "JSONDecodeError": "回复没有解析成完整的结构化结果。",
        "HTTP_401": "模型服务未通过身份验证。",
        "HTTP_402": "模型服务拒绝计费，请核对余额或订阅。",
        "HTTP_403": "模型服务拒绝访问，请核对权限。",
        "HTTP_429": "服务限制了这次请求，请核对调用频率和额度。",
        "HTTP_503": "服务暂不可用。",
        "ReadTimeout": "读取超时，是否完整返回仍待核实。",
        "ConnectError": "未能连接模型服务，请核对网络和服务地址。",
        "RemoteProtocolError": "传输协议异常，返回完整性待核。",
    }
    status = fragment.get("outcome")
    parts = [role + " · " + (failures.get(fragment.get("error_type"), "本次请求未完成，具体原因见运行记录。")
             if status == "failed" else "已停止本次请求。" if status == "cancelled" else "本次请求已记录。")]
    if action:
        before, after, capacity, threshold, keep, removed, reused, added = (
            info.get("session_context_" + k) for k in ("before_tokens", "estimated_input_tokens", "input_ceiling_tokens",
                "compaction_threshold_tokens", "retained_turns", "removed_turns", "reused_blocks", "new_blocks"))
        if all(type(v) is int and v >= 0 for v in (before, after, capacity, threshold, keep, removed, reused, added)):
            if action == "index_overhead":
                parts.append("会话索引放不下，单独发送完整当前资料，保留原会话。")
            elif action == "capacity":
                parts.append(f"预计 {before:,} 已触及 {capacity:,} 的输入上限。移出旧的 {removed} 轮，按当前规则和资料重新组装。")
            elif action == "reclaim":
                parts.append(f"预计 {before:,} 达到整理线 {threshold:,}。移出中间 {removed} 轮，保留 {keep} 轮（含首尾），补回仍需的材料。")
            elif action == "first":
                parts.append("当前会话没有可接续的同角色、同配置历史。")
            elif action == "pending_validation":
                parts.append("前一轮仍待校验，暂缓局部整理。")
            elif action == "preserve_prefix":
                parts.append("达到整理线，保护首尾和资料依赖后未找到足够省空间的切法，继续追加。")
            else:
                parts.append(f"未到整理线 {threshold:,}，沿用 {keep} 轮。")
            parts.append(f"本地复用 {reused} 块，新增 {added} 块，预计输入 {after:,} 个词元。")
    elif info.get("message_layout") == "system/history/repair":
        parts.append("补交缺项时沿用了上一次请求的历史。")
    elif info.get("message_layout") == "system/history/user/schema-tail":
        parts.append("本次沿用上一次请求，追加新的交付要求。")
    elif info.get("message_layout") == "system/user":
        parts.append("本次单独发送当前资料，没有携带历史回合。")
    actual, hit = fragment.get("input_tokens"), fragment.get("cache_hit_tokens")
    if type(actual) is int and type(hit) is int and 0 <= hit <= actual and actual:
        parts.append(f"服务商实报命中 {hit:,}/{actual:,}（{hit / actual:.1%}）。")
    else:
        parts.append("缺少完整缓存用量，命中率未知。")
    return "".join(parts)


class RunBudgetExceeded(ProviderError):
    """A resumable request-slice boundary, not a failed novel workflow."""


@dataclass
class RunRuntime:
    publish: Callable[[dict[str, Any]], None]
    max_calls: int = 100
    # Only an explicit task limit may cap raw tokens. A Coordinator estimate is
    # not a user-approved stop condition for an otherwise healthy chapter.
    max_tokens: int | None = None
    calls: int = 0
    tokens: int = 0
    unknown_calls: int = 0
    unknown_estimate_calls: int = 0
    output_policy: str = "provider_default"
    output_policy_source: str = "current_application_policy"
    task_id: str = ""
    run_id: str = ""
    request_priority: int = 1
    # 附件与父执行片段共用持久账本上限；run_id仍独立用于事件与恢复。
    budget_source_run_id: str = ""
    attempt_fragments: list[dict[str, Any]] = field(default_factory=list)
    role_attempt_limits: dict[str, int] = field(default_factory=dict)
    # 仅由原报告续接入口装入的显式单次编辑授权；不进入公开事件或配置快照。
    # 实际发送仍由 role_attempt_limits 和持久化账本共同拦截，不能靠此字段重置次数。
    editor_review_grant: dict[str, Any] | None = None
    # 仅显式原报告续接装入的单次记忆补核，沿原账本限制所有格式及网络发送。
    memory_review_grant: dict[str, Any] | None = None
    # 工具栏只授权接收点击时已保存的版本，异步等待后也不能悄悄改为另一稿。
    chapter_acceptance_source: dict[str, Any] | None = None
    started: float = field(default_factory=time.monotonic)

    def reserve(self, estimated_tokens: int | None) -> int | None:
        """在发送前区分调用次数、未知占用与额度不足，保留原预算及已有进度。"""
        reason = ""
        if self.calls >= self.max_calls:
            reason = f"本次执行已使用 {self.calls}/{self.max_calls} 次模型调用机会。"
        elif self.max_tokens is not None:
            if estimated_tokens is None or self.unknown_estimate_calls:
                reason = "本次或此前请求的用量上界尚不明确，暂时无法确认剩余额度。"
            elif self.tokens + estimated_tokens > self.max_tokens:
                reason = (f"已用或预留 {self.tokens:,} 个词元，本步还需预留 {estimated_tokens:,} 个，"
                          f"合计将超过 {self.max_tokens:,} 的预算。")
        if reason:
            raise RunBudgetExceeded(reason + "本步新请求未发出。请核对用量记录和剩余额度，再从原任务断点继续。")
        self.calls += 1
        if estimated_tokens is None:
            self.unknown_estimate_calls += 1
        else:
            self.tokens += estimated_tokens
        self.unknown_calls += 1
        return estimated_tokens

    def settle(self, reserved: int | None, usage: dict[str, Any], *, anthropic: bool = False) -> None:
        """Settle the observed usage once; notification failure must not replay a paid request."""
        counts = normalized_usage(usage, anthropic=anthropic)
        prompt, output = counts["input_tokens"], counts["output_tokens"]
        total = prompt + output if prompt is not None and output is not None else None
        if total is None and type(usage.get("total_tokens")) is int and usage["total_tokens"] >= 0:
            total = usage["total_tokens"]
        if total is not None:
            self.tokens += total - (reserved if reserved is not None else 0)
            if reserved is None:
                self.unknown_estimate_calls -= 1
            self.unknown_calls -= 1
        try:
            self.publish({"type": "usage.updated", "summary": f"本次已请求 {self.calls} 次模型", "metadata": self.snapshot()})
        except Exception as exc:
            warnings.warn(f"用量通知暂未送达（{type(exc).__name__}）；已保留本次结算。", RuntimeWarning, stacklevel=2)

    def record_attempt(self, fragment: dict[str, Any]) -> None:
        """同一尝试只解释一次，不增加请求，不修改预算结算。"""
        if any(item["attempt_id"] == fragment["attempt_id"] for item in self.attempt_fragments):
            return
        self.attempt_fragments.append(fragment)
        self.publish({"type": "usage.attempt_finished", "stage": "usage.receipt", "summary": _attempt_summary(fragment),
                      "metadata": fragment})

    def snapshot(self) -> dict[str, Any]:
        return {"calls": self.calls, "tokens": None if self.unknown_estimate_calls else self.tokens,
                "known_or_reserved_tokens": self.tokens, "unknown_calls": self.unknown_calls,
                "unknown_estimate_calls": self.unknown_estimate_calls,
                "output_policy": self.output_policy, "output_policy_source": self.output_policy_source,
                "max_calls": self.max_calls, "max_tokens": self.max_tokens,
                "role_attempt_limits": dict(self.role_attempt_limits),
                "request_priority": self.request_priority,
                "failed_calls": sum(item["outcome"] == "failed" for item in self.attempt_fragments),
                "cancelled_calls": sum(item["outcome"] == "cancelled" for item in self.attempt_fragments),
                "sent_calls": sum(item.get("request_sent") is True for item in self.attempt_fragments),
                "not_sent_calls": sum(item.get("request_sent") is False for item in self.attempt_fragments),
                "elapsed_ms": max(0, round((time.monotonic() - self.started) * 1000)),
                "attempt_fragments": list(self.attempt_fragments),
                "token_note": "unknown_calls 保留预算估计；未知实际用量不算零费用。"}


active_runtime: ContextVar[RunRuntime | None] = ContextVar("inkflow_runtime", default=None)
active_generation_attempt_limit: ContextVar[int | None] = ContextVar("inkflow_generation_attempt_limit", default=None)
active_generation_request_id: ContextVar[str | None] = ContextVar("inkflow_generation_request_id", default=None)


@contextmanager
def ensure_run_runtime():
    """Reuse a caller's budget, or attribute standalone requests and their retries."""
    existing = active_runtime.get()
    if existing is not None:
        yield existing
        return
    scope_id = f"standalone-{uuid4().hex}"
    from .task_settings import active_task_settings
    task_scope = active_task_settings.get()
    runtime = RunRuntime(publish=lambda event: None,
                         task_id=task_scope.task_id if task_scope else scope_id, run_id=scope_id)
    token = active_runtime.set(runtime)
    try:
        yield runtime
    finally:
        active_runtime.reset(token)
