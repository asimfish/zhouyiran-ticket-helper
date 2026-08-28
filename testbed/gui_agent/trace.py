"""Structured, secret-safe JSONL traces for the coordinate demo agent."""

import json
import hashlib
import math
import os
import re
import threading
import time

from mock_ticketing.demo_profile import UI_VERSION, VIEWPORT


MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
FORBIDDEN_KEYS = {
    "authorization",
    "capability",
    "cookie",
    "password",
    "secret",
    "set-cookie",
    "token",
}

STATES = {
    "DETAIL_WAITING",
    "DETAIL_READY",
    "SELECT",
    "CONFIRM",
    "SUBMITTING",
    "RESULT_SUCCESS",
    "SOLD_OUT",
    "NEEDS_HUMAN",
    "GUARD_REJECTED",
    "ERROR",
}
EVENT_FIELDS = {
    "state": {
        "allowed": {
            "attempts",
            "detected_at_ms",
            "error_type",
            "order_id",
            "sale_open_at_ms",
            "submission_id",
            "tier",
            "token_digest",
        },
        "required": set(),
    },
    "clock": {
        "allowed": {"sale_open_at_ms", "server_offset_ms"},
        "required": {"sale_open_at_ms", "server_offset_ms"},
    },
    "click": {
        "allowed": {"action", "coordinate", "elapsed_ms", "page_path"},
        "required": {"action", "coordinate", "elapsed_ms", "page_path"},
    },
    "screenshot": {
        "allowed": {
            "screenshot",
            "screenshot_bytes",
            "screenshot_sha256",
            "tier",
        },
        "required": {
            "screenshot",
            "screenshot_bytes",
            "screenshot_sha256",
        },
    },
    "final": {
        "allowed": {
            "attempts",
            "error_type",
            "network_requests",
            "order_id",
            "outcome",
            "submission_id",
            "tier",
            "token_digest",
            "token_state",
        },
        "required": {"outcome"},
    },
}
FINAL_STATE_BY_OUTCOME = {
    "success": "RESULT_SUCCESS",
    "sold_out": "SOLD_OUT",
    "needs-human": "NEEDS_HUMAN",
    "guard-rejected": "GUARD_REJECTED",
    "error": "ERROR",
}


def _assert_secret_safe(value, sensitive_values, path="event"):
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).strip().lower().replace("_", "-")
            if (
                normalized in FORBIDDEN_KEYS
                or normalized.endswith("-token")
                or "capability" in normalized
                or "signing-key" in normalized
            ):
                raise ValueError(f"trace 禁止字段: {path}.{key}")
            _assert_secret_safe(
                item,
                sensitive_values,
                f"{path}.{key}",
            )
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_secret_safe(
                item,
                sensitive_values,
                f"{path}[{index}]",
            )
    elif isinstance(value, str):
        for secret in sensitive_values:
            if secret and secret in value:
                raise ValueError(f"trace 检测到敏感值: {path}")


def _finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _validate_event(event, state, fields):
    if event not in EVENT_FIELDS:
        raise ValueError(f"未知 trace event: {event}")
    if state not in STATES:
        raise ValueError(f"未知 trace state: {state}")
    schema = EVENT_FIELDS[event]
    unknown = set(fields) - schema["allowed"]
    missing = schema["required"] - set(fields)
    if unknown:
        raise ValueError(f"未知 trace 字段: {sorted(unknown)}")
    if missing:
        raise ValueError(f"trace 缺少字段: {sorted(missing)}")
    if any(fields[key] is None for key in schema["required"]):
        raise ValueError("trace 必填字段不能为 None")

    for key in (
        "detected_at_ms",
        "elapsed_ms",
        "sale_open_at_ms",
        "server_offset_ms",
    ):
        if key in fields and not _finite_number(fields[key]):
            raise ValueError(f"trace 数值字段无效: {key}")
    if "network_requests" in fields and (
        not isinstance(fields["network_requests"], int)
        or isinstance(fields["network_requests"], bool)
        or fields["network_requests"] < 0
    ):
        raise ValueError("network_requests 必须是非负整数")
    if "coordinate" in fields:
        coordinate = fields["coordinate"]
        if (
            not isinstance(coordinate, dict)
            or set(coordinate) != {"x", "y"}
            or not all(_finite_number(value) for value in coordinate.values())
        ):
            raise ValueError("coordinate 必须只包含有限 x/y")
    if "attempts" in fields:
        attempts = fields["attempts"]
        if not isinstance(attempts, list) or any(
            not isinstance(item, dict)
            or set(item) != {"tier", "result"}
            or item["tier"] not in {"vip", "front", "back"}
            or not isinstance(item["result"], str)
            for item in attempts
        ):
            raise ValueError("attempts 结构无效")
    if "tier" in fields and fields["tier"] not in {
        None,
        "vip",
        "front",
        "back",
    }:
        raise ValueError("tier 无效")
    if "outcome" in fields and fields["outcome"] not in {
        "success",
        "sold_out",
        "needs-human",
        "guard-rejected",
        "error",
    }:
        raise ValueError("outcome 无效")
    if (
        event == "final"
        and FINAL_STATE_BY_OUTCOME.get(fields["outcome"]) != state
    ):
        raise ValueError("final state 与 outcome 不一致")
    if "screenshot" in fields:
        screenshot = fields["screenshot"]
        if (
            not isinstance(screenshot, str)
            or os.path.isabs(screenshot)
            or ".." in screenshot.split(os.sep)
            or not re.fullmatch(
                r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.png",
                screenshot,
            )
        ):
            raise ValueError("screenshot 路径无效")
    if "screenshot_bytes" in fields and (
        not isinstance(fields["screenshot_bytes"], int)
        or isinstance(fields["screenshot_bytes"], bool)
        or fields["screenshot_bytes"] <= 0
        or fields["screenshot_bytes"] > MAX_SCREENSHOT_BYTES
    ):
        raise ValueError("screenshot_bytes 必须是正整数")
    string_patterns = {
        "action": r".{1,80}",
        "error_type": r"[A-Za-z][A-Za-z0-9_]{0,79}",
        "order_id": r"[0-9a-f]{8}",
        "page_path": r"/[^#]*",
        "submission_id": r"[0-9a-f]{32}",
        "screenshot_sha256": r"[0-9a-f]{64}",
        "token_digest": r"[0-9a-f]{16}",
        "token_state": r"(prepared|submitting|succeeded|failed|expired)",
    }
    for key, pattern in string_patterns.items():
        if key in fields and fields[key] is not None:
            if not isinstance(fields[key], str) or not re.fullmatch(
                pattern,
                fields[key],
            ):
                raise ValueError(f"trace 字符串字段无效: {key}")


def validate_trace_event(payload, expected_run_id=None, sensitive_values=()):
    if not isinstance(payload, dict):
        raise ValueError("trace event 必须是 object")
    base_fields = {
        "sequence",
        "timestamp_ms",
        "monotonic_ms",
        "run_id",
        "ui_version",
        "viewport",
        "event",
        "state",
    }
    missing = base_fields - set(payload)
    if missing:
        raise ValueError(f"trace event 缺少基础字段: {sorted(missing)}")
    event = payload["event"]
    if event not in EVENT_FIELDS:
        raise ValueError(f"未知 trace event: {event}")
    allowed = base_fields | EVENT_FIELDS[event]["allowed"]
    unknown = set(payload) - allowed
    if unknown:
        raise ValueError(f"trace event 含未知字段: {sorted(unknown)}")
    if (
        not isinstance(payload["sequence"], int)
        or isinstance(payload["sequence"], bool)
        or payload["sequence"] <= 0
    ):
        raise ValueError("trace sequence 无效")
    for key in ("timestamp_ms", "monotonic_ms"):
        if (
            not isinstance(payload[key], int)
            or isinstance(payload[key], bool)
            or payload[key] < 0
        ):
            raise ValueError(f"{key} 无效")
    if (
        not isinstance(payload["run_id"], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", payload["run_id"])
        or (
            expected_run_id is not None
            and payload["run_id"] != expected_run_id
        )
    ):
        raise ValueError("trace run_id 无效")
    if payload["ui_version"] != UI_VERSION:
        raise ValueError("trace ui_version 无效")
    if payload["viewport"] != VIEWPORT:
        raise ValueError("trace viewport 无效")
    fields = {
        key: value
        for key, value in payload.items()
        if key not in base_fields
    }
    _validate_event(event, payload["state"], fields)
    _assert_secret_safe(payload, tuple(sensitive_values))
    return True


TRACE_TRANSITIONS = {
    "DETAIL_WAITING": {
        "DETAIL_READY",
        "NEEDS_HUMAN",
        "GUARD_REJECTED",
        "ERROR",
    },
    "DETAIL_READY": {
        "SELECT",
        "NEEDS_HUMAN",
        "GUARD_REJECTED",
        "ERROR",
    },
    "SELECT": {
        "SELECT",
        "CONFIRM",
        "SOLD_OUT",
        "NEEDS_HUMAN",
        "GUARD_REJECTED",
        "ERROR",
    },
    "CONFIRM": {
        "SUBMITTING",
        "NEEDS_HUMAN",
        "GUARD_REJECTED",
        "ERROR",
    },
    "SUBMITTING": {
        "RESULT_SUCCESS",
        "SELECT",
        "SOLD_OUT",
        "NEEDS_HUMAN",
        "GUARD_REJECTED",
        "ERROR",
    },
}


class TraceSequenceValidator:
    def __init__(self, run_id, sensitive_values=()):
        self.run_id = run_id
        self.sensitive_values = tuple(sensitive_values)
        self.sequence = 0
        self.state = None
        self.screenshots = set()
        self.success_state = None
        self.finished = False

    def accept(self, event):
        validate_trace_event(
            event,
            expected_run_id=self.run_id,
            sensitive_values=self.sensitive_values,
        )
        if self.finished:
            raise ValueError("final 之后不能继续追加 trace")
        if event["sequence"] != self.sequence + 1:
            raise ValueError("trace sequence 不连续")
        if event["event"] == "state":
            if self.state is None:
                if event["state"] != "DETAIL_WAITING":
                    raise ValueError("trace 必须从 DETAIL_WAITING 开始")
            elif event["state"] not in TRACE_TRANSITIONS.get(
                self.state,
                set(),
            ):
                raise ValueError("trace 状态迁移非法")
            self.state = event["state"]
            if self.state == "RESULT_SUCCESS":
                required = (
                    "tier",
                    "order_id",
                    "submission_id",
                    "token_digest",
                )
                if any(event.get(key) is None for key in required):
                    raise ValueError("RESULT_SUCCESS 缺少成功证据")
                self.success_state = {
                    key: event[key]
                    for key in required
                }
        elif self.state is None or event["state"] != self.state:
            raise ValueError("trace 事件 state 与当前状态不一致")

        if event["event"] == "screenshot":
            name = os.path.basename(event["screenshot"])
            if name in self.screenshots:
                raise ValueError("截图事件文件名重复")
            self.screenshots.add(name)
        if event["event"] == "final":
            if event["outcome"] == "success":
                required = {
                    "tier",
                    "order_id",
                    "submission_id",
                    "token_digest",
                    "token_state",
                }
                if (
                    not required.issubset(event)
                    or any(event.get(key) is None for key in required)
                    or event["token_state"] != "succeeded"
                    or self.success_state is None
                    or any(
                        event[key] != self.success_state[key]
                        for key in self.success_state
                    )
                    or not {
                        "detail-ready.png",
                        "tier-selected.png",
                        "confirm-ready.png",
                        "submitted.png",
                    }.issubset(self.screenshots)
                ):
                    raise ValueError("success final 缺少完整成功证据")
            self.finished = True
        self.sequence = event["sequence"]
        return True


class TraceRecorder:
    def __init__(
        self,
        path,
        run_id,
        screenshots_dir=None,
        sensitive_values=(),
    ):
        if not path:
            raise ValueError("trace path 不能为空")
        if not run_id:
            raise ValueError("run_id 不能为空")
        self.path = os.path.abspath(path)
        self.run_id = str(run_id)
        self.sensitive_values = tuple(
            str(value) for value in sensitive_values if value
        )
        _assert_secret_safe(self.run_id, self.sensitive_values, "run_id")
        self.screenshots_dir = (
            os.path.abspath(screenshots_dir)
            if screenshots_dir
            else os.path.join(os.path.dirname(self.path), "screenshots")
        )
        self._sequence = 0
        self._lock = threading.Lock()
        parent = os.path.dirname(self.path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.islink(parent):
            raise ValueError("trace 父目录不能是 symlink")
        if os.path.lexists(self.path):
            raise ValueError("trace 文件必须是本轮新文件")
        if os.path.lexists(self.screenshots_dir):
            if (
                os.path.islink(self.screenshots_dir)
                or not os.path.isdir(self.screenshots_dir)
                or os.listdir(self.screenshots_dir)
            ):
                raise ValueError("截图目录必须是空的真实目录")
        else:
            os.makedirs(self.screenshots_dir, mode=0o700)
        if os.path.islink(self.screenshots_dir):
            raise ValueError("截图目录不能是 symlink")
        directory_flags = os.O_RDONLY
        directory_flags |= getattr(os, "O_DIRECTORY", 0)
        directory_flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            self._screenshots_fd = os.open(
                self.screenshots_dir,
                directory_flags,
            )
        except OSError as exc:
            raise ValueError("无法安全打开截图目录") from exc
        try:
            self._handle = open(
                self.path,
                "x",
                encoding="utf-8",
            )
        except OSError as exc:
            raise ValueError("无法安全创建 trace 文件") from exc

    def emit(self, event, *, state, **fields):
        _validate_event(event, state, fields)
        with self._lock:
            sequence = self._sequence + 1
            payload = {
                "sequence": sequence,
                "timestamp_ms": time.time_ns() // 1_000_000,
                "monotonic_ms": time.monotonic_ns() // 1_000_000,
                "run_id": self.run_id,
                "ui_version": UI_VERSION,
                "viewport": dict(VIEWPORT),
                "event": str(event),
                "state": str(state),
                **fields,
            }
            validate_trace_event(
                payload,
                expected_run_id=self.run_id,
                sensitive_values=self.sensitive_values,
            )
            line = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            self._handle.write(line + "\n")
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._sequence = sequence
        print(line, flush=True)
        return payload

    def screenshot(self, page, filename, *, state, **fields):
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.png", filename):
            raise ValueError("截图名必须是简单 .png 文件名")
        absolute = os.path.join(self.screenshots_dir, filename)
        raw = page.screenshot()
        if (
            not isinstance(raw, bytes)
            or not 0 < len(raw) <= MAX_SCREENSHOT_BYTES
        ):
            raise ValueError("Playwright 截图 bytes 大小无效")
        digest = hashlib.sha256(raw).hexdigest()
        descriptor = None
        try:
            descriptor = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
                dir_fd=self._screenshots_fd,
            )
            view = memoryview(raw)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
            self._verify_screenshot_entry(filename, descriptor, digest)
            relative = os.path.relpath(
                absolute,
                os.path.dirname(self.path),
            )
            self.emit(
                "screenshot",
                state=state,
                screenshot=relative,
                screenshot_bytes=len(raw),
                screenshot_sha256=digest,
                **fields,
            )
            self._verify_screenshot_entry(filename, descriptor, digest)
        finally:
            if descriptor is not None:
                os.close(descriptor)
        return relative

    def _verify_screenshot_entry(self, filename, descriptor, digest):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        path_descriptor = os.open(
            filename,
            flags,
            dir_fd=self._screenshots_fd,
        )
        try:
            expected = os.fstat(descriptor)
            actual = os.fstat(path_descriptor)
            if (
                expected.st_dev != actual.st_dev
                or expected.st_ino != actual.st_ino
                or not os.path.isfile(
                    os.path.join(self.screenshots_dir, filename)
                )
            ):
                raise ValueError("截图目录项在写入期间被替换")
            hasher = hashlib.sha256()
            while True:
                chunk = os.read(path_descriptor, 64 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
            if hasher.hexdigest() != digest:
                raise ValueError("截图内容校验失败")
        finally:
            os.close(path_descriptor)

    def close(self):
        with self._lock:
            if not self._handle.closed:
                self._handle.close()
            if self._screenshots_fd is not None:
                os.close(self._screenshots_fd)
                self._screenshots_fd = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
