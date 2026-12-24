"""Small, safe timeline summaries for native Codex lifecycle items."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

ACTIVITIES = {
    "sleep": "等待",
    "enteredReviewMode": "进入审查模式",
    "exitedReviewMode": "退出审查模式",
    "hookPrompt": "已应用钩子提示",
    "imageView": "查看图片",
    "imageGeneration": "生成图片",
}


def activity_status(
    raw: Mapping[str, Any], turn_status: str | None = None
) -> str | None:
    status = raw.get("status")
    if status in ("failed", "cancelled", "interrupted"):
        return status
    if raw.get("completedAtMs") is not None or status in (
        "completed",
        "done",
        "succeeded",
    ):
        return "completed"
    if raw.get("type") == "sleep" and turn_status is not None:
        if turn_status in ("failed", "interrupted", "cancelled"):
            return turn_status
        if turn_status in ("inProgress", "in_progress", "running"):
            return "inProgress"
        return "completed"
    return status if isinstance(status, str) else None


def activity_timing(raw: Mapping[str, Any]) -> dict[str, int]:
    # Never project hook bodies, image data or private file ids into the summary.
    return {
        key: value
        for key in ("durationMs", "startedAtMs", "completedAtMs")
        if type(value := raw.get(key)) is int and 0 <= value < 2**63
    }


def activity_content(
    raw_type: str,
    status: str | None,
    timing: Mapping[str, int],
    text: str | None = None,
) -> dict[str, Any]:
    running = status in ("inProgress", "running", "in_progress")
    label = ACTIVITIES[raw_type]
    if raw_type == "sleep":
        duration = timing.get("durationMs")
        label = "正在等待" if running else "等待结束"
        if status in ("interrupted", "cancelled", "failed"):
            label = "等待已中断"
        if duration is not None:
            seconds, remainder = divmod(duration, 1000)
            value = f"{seconds}.{remainder:03d}".rstrip("0").rstrip(".")
            label = f"{label}（{value} 秒）"
    elif raw_type == "imageGeneration":
        if status == "failed":
            label = "图片生成失败"
        elif running:
            label = "正在生成图片"
    return {
        "kind": "system",
        "label": label,
        **timing,
        **(
            {"text": text}
            if text and raw_type in {"enteredReviewMode", "exitedReviewMode"}
            else {}
        ),
    }
