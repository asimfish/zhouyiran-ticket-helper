#!/usr/bin/env python3
"""Single-command localhost dashboard for the signed coordinate demo."""

import argparse
import atexit
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


TESTBED = os.path.dirname(os.path.abspath(__file__))
if TESTBED not in sys.path:
    sys.path.insert(0, TESTBED)

from mock_ticketing.demo_profile import (  # noqa: E402
    CAPABILITY_ENV,
    SIGNING_KEY_ENV,
)
from gui_agent.trace import (  # noqa: E402
    MAX_SCREENSHOT_BYTES,
    TraceSequenceValidator,
)


MOCK_SERVER = os.path.join(TESTBED, "mock_ticketing", "server.py")
COORD_AGENT = os.path.join(TESTBED, "gui_agent", "coords.py")
TIERS = ("vip", "front", "back")


class ConfigError(ValueError):
    pass


class OwnerConflict(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Dashboard readiness 禁止重定向",
            headers,
            fp,
        )


def validate_run_config(raw):
    if not isinstance(raw, dict):
        raise ConfigError("配置必须是 JSON object")
    if set(raw) != {"open_in", "inventory", "priority"}:
        raise ConfigError("配置字段必须是 open_in/inventory/priority")
    open_in = raw["open_in"]
    if (
        isinstance(open_in, bool)
        or not isinstance(open_in, (int, float))
        or not math.isfinite(open_in)
        or not 0 <= open_in <= 30
    ):
        raise ConfigError("open_in 必须是 0-30 秒有限数值")
    inventory = raw["inventory"]
    if not isinstance(inventory, dict) or set(inventory) != set(TIERS):
        raise ConfigError("inventory 必须完整包含三个票档")
    normalized_inventory = {}
    for tier in TIERS:
        value = inventory[tier]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 10_000
        ):
            raise ConfigError("库存必须是 0-10000 的整数")
        normalized_inventory[tier] = value
    priority = raw["priority"]
    if (
        not isinstance(priority, list)
        or not priority
        or len(priority) > len(TIERS)
        or len(priority) != len(set(priority))
        or any(tier not in TIERS for tier in priority)
    ):
        raise ConfigError("priority 必须是不重复的合法票档列表")
    return {
        "open_in": float(open_in),
        "inventory": normalized_inventory,
        "priority": list(priority),
    }


def _group_exists(pgid):
    if not pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_group(process, pgid=None):
    pgid = pgid or (process.pid if process is not None else None)
    if not pgid:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and _group_exists(pgid):
        if process is not None:
            process.poll()
        time.sleep(0.025)
    if _group_exists(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process is not None:
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


@dataclass
class DemoRun:
    run_id: str
    owner_session: str
    config: dict
    directory: str
    request_secret: str
    page_secret: str
    created_at: float = field(default_factory=time.time)
    status: str = "created"
    outcome: str = None
    tier: str = None
    order_id: str = None
    pending_final: dict = None
    final_received_mono: float = None
    error: str = None
    finished_at: float = None
    mock_origin: str = None
    mock_process: subprocess.Popen = None
    agent_process: subprocess.Popen = None
    mock_pgid: int = None
    agent_pgid: int = None
    mock_pid_value: int = None
    agent_pid_value: int = None
    mock_pgid_value: int = None
    agent_pgid_value: int = None
    events: list = field(default_factory=list)
    stderr: list = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock)
    condition: threading.Condition = field(init=False)
    trace_validator: TraceSequenceValidator = field(init=False, repr=False)

    def __post_init__(self):
        self.condition = threading.Condition(self.lock)
        self.trace_validator = TraceSequenceValidator(
            self.run_id,
            sensitive_values=(self.request_secret, self.page_secret),
        )

    def add_event(self, event):
        with self.condition:
            self.events.append(dict(event))
            self.condition.notify_all()

    def public(self):
        with self.lock:
            screenshots = []
            for event in self.events:
                relative = event.get("screenshot")
                digest = event.get("screenshot_sha256")
                if not relative or not digest:
                    continue
                name = os.path.basename(relative)
                screenshots.append({
                    "name": name,
                    "sha256": digest,
                    "bytes": event.get("screenshot_bytes"),
                    "url": (
                        f"/api/demo/runs/{self.run_id}/artifacts/{name}"
                    ),
                })
            last_event = dict(self.events[-1]) if self.events else None
            return {
                "run_id": self.run_id,
                "status": self.status,
                "outcome": self.outcome,
                "tier": self.tier,
                "order_id": self.order_id,
                "error": self.error,
                "created_at": self.created_at,
                "finished_at": self.finished_at,
                "mock_origin": self.mock_origin,
                "mock_pid": self.mock_pid_value,
                "agent_pid": self.agent_pid_value,
                "mock_pgid": self.mock_pgid_value,
                "agent_pgid": self.agent_pgid_value,
                "event_count": len(self.events),
                "last_event": last_event,
                "screenshots": screenshots,
                "config": self.config,
            }


class RunManager:
    def __init__(self, artifacts, headed=True, run_timeout=60):
        self.artifacts = os.path.abspath(artifacts)
        os.makedirs(self.artifacts, mode=0o700, exist_ok=True)
        if os.path.islink(self.artifacts):
            raise ValueError("artifacts 不能是 symlink")
        os.chmod(self.artifacts, 0o700)
        self.headed = bool(headed)
        self.run_timeout = float(run_timeout)
        self.runs = {}
        self.current_id = None
        self.lock = threading.RLock()
        self.operation_lock = threading.RLock()
        self.closed = False

    @staticmethod
    def _lifecycle(record, state, **fields):
        event = {
            "run_id": record.run_id,
            "event": "lifecycle",
            "state": state,
            "timestamp_ms": time.time_ns() // 1_000_000,
            **fields,
        }
        record.add_event(event)

    @staticmethod
    def _terminal(record, outcome, error_type=None):
        event = {
            "run_id": record.run_id,
            "event": "terminal",
            "state": record.status,
            "outcome": outcome,
            "timestamp_ms": time.time_ns() // 1_000_000,
        }
        if error_type:
            event["error_type"] = error_type
        record.add_event(event)

    @staticmethod
    def _safe_error(record, message):
        text = str(message)
        for secret in (record.request_secret, record.page_secret):
            text = text.replace(secret, "[redacted]")
        return text[:500]

    def create(self, raw_config, owner_session):
        with self.operation_lock:
            return self._create_locked(raw_config, owner_session)

    def _create_locked(self, raw_config, owner_session):
        config = validate_run_config(raw_config)
        with self.lock:
            if self.closed:
                raise RuntimeError("Dashboard 已关闭")
            previous = self.runs.get(self.current_id)
        if previous is not None:
            if previous.owner_session != owner_session:
                raise OwnerConflict("当前运行属于另一个控制会话")
            self._cancel_locked(previous)

        run_id = secrets.token_urlsafe(32)
        request_secret = secrets.token_urlsafe(32)
        page_secret = secrets.token_urlsafe(32)
        while len({run_id, request_secret, page_secret}) != 3:
            page_secret = secrets.token_urlsafe(32)
        directory = os.path.join(self.artifacts, run_id)
        os.mkdir(directory, mode=0o700)
        record = DemoRun(
            run_id=run_id,
            owner_session=owner_session,
            config=config,
            directory=directory,
            request_secret=request_secret,
            page_secret=page_secret,
        )
        with self.lock:
            self.runs[run_id] = record
            self.current_id = run_id
        self._lifecycle(record, "created")

        try:
            self._start_mock(record)
            self._start_agent(record)
        except Exception as exc:
            with record.condition:
                record.error = self._safe_error(record, exc)
                record.status = "failed"
                record.outcome = "error"
                record.finished_at = time.time()
                record.condition.notify_all()
            self._stop_children(record)
            self._terminal(record, "error", type(exc).__name__)
        return record

    def _child_env(self, record):
        allowed = {
            "DISPLAY",
            "HOME",
            "LANG",
            "LC_ALL",
            "PATH",
            "PLAYWRIGHT_BROWSERS_PATH",
            "TMPDIR",
            "WAYLAND_DISPLAY",
            "XAUTHORITY",
            "__CF_USER_TEXT_ENCODING",
        }
        env = {
            key: value
            for key, value in os.environ.items()
            if key in allowed
        }
        env["NO_PROXY"] = "127.0.0.1"
        env["no_proxy"] = "127.0.0.1"
        env["PYTHONUNBUFFERED"] = "1"
        env[CAPABILITY_ENV] = record.request_secret
        env[SIGNING_KEY_ENV] = record.page_secret
        return env

    def _start_mock(self, record):
        inventory = ",".join(
            f"{tier}:{record.config['inventory'][tier]}"
            for tier in TIERS
        )
        ready_read, ready_write = os.pipe()
        command = [
            sys.executable,
            "-u",
            MOCK_SERVER,
            "--demo",
            "--demo-run-id",
            record.run_id,
            "--port",
            "0",
            "--open-in",
            str(record.config["open_in"]),
            "--inventory",
            inventory,
            "--pay-timeout",
            "60",
            "--ready-fd",
            str(ready_write),
        ]
        try:
            record.mock_process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                env=self._child_env(record),
                start_new_session=True,
                pass_fds=(ready_write,),
            )
        except Exception:
            os.close(ready_read)
            raise
        finally:
            os.close(ready_write)
        record.mock_pgid = record.mock_process.pid
        record.mock_pid_value = record.mock_process.pid
        record.mock_pgid_value = record.mock_pgid
        threading.Thread(
            target=self._read_stderr,
            args=(record, record.mock_process, "mock"),
            daemon=True,
        ).start()
        readable, _, _ = select.select([ready_read], [], [], 5)
        try:
            if not readable:
                raise RuntimeError("Mock 未返回 readiness")
            ready_raw = os.read(ready_read, 4096)
        finally:
            os.close(ready_read)
        try:
            ready = json.loads(ready_raw.decode("utf-8"))
            origin = ready["origin"]
            parsed = urlparse(origin)
            if (
                parsed.scheme != "http"
                or parsed.hostname != "127.0.0.1"
                or parsed.port is None
                or parsed.path not in ("", "/")
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("Mock readiness 无效") from exc
        record.mock_origin = (
            f"http://127.0.0.1:{parsed.port}"
        )
        request = urllib.request.Request(
            record.mock_origin + "/api/demo/meta",
            headers={"X-Demo-Capability": record.request_secret},
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if record.mock_process.poll() is not None:
                raise RuntimeError("Mock 子进程提前退出")
            try:
                with opener.open(request, timeout=0.3) as response:
                    if (
                        response.status == 200
                        and response.geturl() == request.full_url
                    ):
                        return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(0.025)
        raise RuntimeError("Mock 启动超时")

    def _start_agent(self, record):
        trace_path = os.path.join(record.directory, "trace.jsonl")
        screenshots = os.path.join(record.directory, "screenshots")
        command = [
            sys.executable,
            "-u",
            COORD_AGENT,
            "--base",
            record.mock_origin,
            "--run-id",
            record.run_id,
            "--tiers",
            ",".join(record.config["priority"]),
            "--trace",
            trace_path,
            "--screenshots",
            screenshots,
            "--timeout",
            str(min(45, record.config["open_in"] + 15)),
        ]
        if self.headed:
            command.append("--headed")
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._child_env(record),
            start_new_session=True,
            bufsize=1,
        )
        with record.lock:
            record.agent_process = process
            record.agent_pgid = process.pid
            record.agent_pid_value = process.pid
            record.agent_pgid_value = process.pid
            record.status = "running"
        self._lifecycle(record, "running")
        reader = threading.Thread(
            target=self._read_agent,
            args=(record, process),
            daemon=True,
        )
        reader.start()
        threading.Thread(
            target=self._read_stderr,
            args=(record, process, "agent"),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._watch_agent,
            args=(record, process, reader),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._watch_timeout,
            args=(record,),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._watch_mock,
            args=(record, record.mock_process),
            daemon=True,
        ).start()

    @staticmethod
    def _take_child(record, kind):
        process_name = f"{kind}_process"
        pgid_name = f"{kind}_pgid"
        with record.lock:
            process = getattr(record, process_name)
            pgid = getattr(record, pgid_name)
            setattr(record, process_name, None)
            setattr(record, pgid_name, None)
        return process, pgid

    def _stop_child(self, record, kind):
        process, pgid = self._take_child(record, kind)
        _terminate_group(process, pgid)

    def _stop_children(self, record):
        self._stop_child(record, "agent")
        self._stop_child(record, "mock")

    def _read_stderr(self, record, process, label):
        if process.stderr is None:
            return
        for line in process.stderr:
            safe = self._safe_error(record, line.rstrip())
            with record.lock:
                record.stderr.append(f"{label}: {safe}")
                del record.stderr[:-100]

    def _read_agent(self, record, process):
        if process.stdout is None:
            return
        for line in process.stdout:
            if (
                record.request_secret in line
                or record.page_secret in line
            ):
                with record.condition:
                    if record.status != "running":
                        return
                    record.status = "failed"
                    record.outcome = "error"
                    record.error = "Agent stdout 包含私密值"
                    record.finished_at = time.time()
                    record.condition.notify_all()
                self._stop_child(record, "agent")
                self._terminal(record, "error", "SecretInTrace")
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            invalid = False
            with record.condition:
                if record.status != "running":
                    return
                try:
                    record.trace_validator.accept(event)
                    if (
                        event.get("event") == "final"
                        and event.get("outcome") == "success"
                    ):
                        for name in (
                            "detail-ready.png",
                            "tier-selected.png",
                            "confirm-ready.png",
                            "submitted.png",
                        ):
                            self.read_artifact(record, name)
                except (OSError, ValueError):
                    invalid = True
                    record.status = "failed"
                    record.outcome = "error"
                    record.error = "Agent 输出不符合 trace schema"
                    record.finished_at = time.time()
                else:
                    if event.get("event") == "final":
                        record.pending_final = dict(event)
                        record.final_received_mono = time.monotonic()
                    else:
                        record.events.append(dict(event))
                record.condition.notify_all()
            if invalid:
                self._stop_child(record, "agent")
                self._terminal(record, "error", "InvalidTrace")
                return

    def _watch_agent(self, record, process, reader):
        code = process.wait()
        reader.join(timeout=2)
        self._stop_child(record, "agent")
        failed_without_final = False
        with record.condition:
            if record.status in {"cancelling", "finished", "failed"}:
                return
            pending = record.pending_final
            expected_codes = {
                "success": 0,
                "error": 1,
                "guard-rejected": 2,
                "needs-human": 3,
                "sold_out": 4,
            }
            if (
                pending is not None
                and expected_codes.get(pending.get("outcome")) == code
            ):
                record.events.append(pending)
                record.outcome = pending.get("outcome")
                record.tier = pending.get("tier")
                record.order_id = pending.get("order_id")
                record.finished_at = time.time()
                record.status = (
                    "failed"
                    if record.outcome == "error"
                    else "finished"
                )
            else:
                failed_without_final = True
                record.status = "failed"
                record.outcome = "error"
                record.error = (
                    f"Agent 退出码 {code} 与 final 事件不一致"
                    if pending is not None
                    else f"Agent 退出码 {code} 且没有 final 事件"
                )
                record.finished_at = time.time()
            record.pending_final = None
            record.condition.notify_all()
        if failed_without_final:
            self._terminal(record, "error", "AgentExit")

    def _watch_mock(self, record, process):
        code = process.wait()
        unexpected = False
        with record.condition:
            if record.status == "running":
                unexpected = True
                record.status = "failed"
                record.outcome = "error"
                record.error = f"Mock 意外退出码 {code}"
                record.finished_at = time.time()
                record.condition.notify_all()
        self._stop_child(record, "mock")
        if unexpected:
            self._stop_child(record, "agent")
            self._terminal(record, "error", "MockExit")

    def _watch_timeout(self, record):
        deadline = time.monotonic() + self.run_timeout
        final_stalled = False
        while time.monotonic() < deadline:
            with record.condition:
                if record.status in {"finished", "failed", "cancelling"}:
                    return
                if (
                    record.final_received_mono is not None
                    and time.monotonic() - record.final_received_mono > 3
                ):
                    final_stalled = True
                    break
            time.sleep(0.1)
        with record.condition:
            if record.status != "running":
                return
            record.status = "failed"
            record.outcome = "error"
            record.error = (
                "Agent 写出 final 后未及时退出"
                if final_stalled
                else "Agent 运行超时"
            )
            record.finished_at = time.time()
            record.condition.notify_all()
        self._stop_children(record)
        self._terminal(
            record,
            "error",
            "FinalExitTimeout" if final_stalled else "RunTimeout",
        )

    def get(self, run_id):
        with self.lock:
            return self.runs.get(run_id)

    def transfer_owner(self, old_session, new_session):
        if not old_session or old_session == new_session:
            return
        with self.operation_lock:
            with self.lock:
                for record in self.runs.values():
                    if record.owner_session == old_session:
                        with record.lock:
                            record.owner_session = new_session

    def cancel(self, run_id):
        with self.operation_lock:
            record = self.get(run_id)
            if record is None:
                return None
            return self._cancel_locked(record)

    def _cancel_locked(self, record):
        with record.condition:
            terminal = record.status in {"finished", "failed"}
            if not terminal:
                record.status = "cancelling"
                record.condition.notify_all()
        if not terminal:
            self._lifecycle(record, "cancelling")
        self._stop_children(record)
        if not terminal:
            with record.condition:
                record.status = "finished"
                record.outcome = "cancelled"
                record.finished_at = time.time()
                record.condition.notify_all()
            self._terminal(record, "cancelled")
        with self.lock:
            if self.current_id == record.run_id:
                self.current_id = None
        return record

    def shutdown(self):
        with self.operation_lock:
            with self.lock:
                self.closed = True
                records = list(self.runs.values())
            for record in records:
                self._stop_children(record)

    def read_artifact(self, record, name):
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.png", name):
            raise FileNotFoundError(name)
        expected = None
        with record.lock:
            for event in record.events:
                if (
                    os.path.basename(event.get("screenshot", "")) == name
                    and event.get("screenshot_sha256")
                ):
                    expected = event
                    break
        if expected is None:
            raise FileNotFoundError(name)
        screenshots = os.path.join(record.directory, "screenshots")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        directory = os.open(screenshots, flags)
        try:
            descriptor = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory,
            )
            try:
                info = os.fstat(descriptor)
                expected_size = expected.get("screenshot_bytes")
                if not stat.S_ISREG(info.st_mode):
                    raise FileNotFoundError(name)
                if (
                    not isinstance(expected_size, int)
                    or not 0 < expected_size <= MAX_SCREENSHOT_BYTES
                    or info.st_size != expected_size
                ):
                    raise ValueError("截图大小不匹配")
                chunks = []
                hasher = hashlib.sha256()
                remaining = expected_size
                while remaining:
                    chunk = os.read(
                        descriptor,
                        min(64 * 1024, remaining),
                    )
                    if not chunk:
                        raise ValueError("截图读取时被截断")
                    chunks.append(chunk)
                    hasher.update(chunk)
                    remaining -= len(chunk)
                if os.read(descriptor, 1):
                    raise ValueError("截图读取时增长")
                raw = b"".join(chunks)
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)
        if (
            len(raw) != expected_size
            or hasher.hexdigest() != expected["screenshot_sha256"]
        ):
            raise ValueError("截图摘要不匹配")
        return raw


def render_dashboard(csrf, session_id):
    safe_csrf = html.escape(csrf, quote=True)
    safe_session = html.escape(session_id, quote=True)
    return f"""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="demo-csrf" content="{safe_csrf}">
<meta name="demo-session" content="{safe_session}">
<title>本地票务演示控制台</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#0d0e13;color:#f7f7fb;
font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif}}
.shell{{max-width:1180px;margin:auto;padding:28px}}h1{{margin:0;font-size:28px}}
.sub{{color:#9da0ad;margin:8px 0 24px}}.grid{{display:grid;grid-template-columns:
340px 1fr;gap:18px}}.panel{{background:#171820;border:1px solid #292b36;
border-radius:16px;padding:18px;box-shadow:0 18px 45px rgba(0,0,0,.22)}}
label{{display:block;color:#b9bbc6;font-size:12px;margin:15px 0 6px}}
input,select{{width:100%;height:42px;border:1px solid #343644;border-radius:9px;
background:#101117;color:#fff;padding:0 11px}}.stocks{{display:grid;
grid-template-columns:repeat(3,1fr);gap:8px}}button{{height:44px;border:0;
border-radius:10px;font-weight:800;cursor:pointer}}#run{{width:100%;margin-top:18px;
background:linear-gradient(90deg,#ff1268,#ff5c98);color:#fff}}
#cancel{{width:100%;margin-top:8px;background:#2a2c36;color:#ddd}}
.status{{display:inline-flex;padding:5px 9px;border-radius:14px;background:#292b36;
font-size:11px}}#timeline{{height:290px;overflow:auto;font:12px/1.6 ui-monospace;
white-space:pre-wrap;background:#101117;border-radius:10px;padding:12px}}
.shots{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:14px}}
.shots img{{width:100%;border-radius:10px;border:1px solid #333;background:#222}}
.origin{{font:12px ui-monospace;color:#ff78ab;word-break:break-all}}
@media(max-width:800px){{.grid{{grid-template-columns:1fr}}.shots{{
grid-template-columns:repeat(2,1fr)}}}}
</style></head><body><main class="shell"><h1>本地票务演示控制台</h1>
<p class="sub">一键运行坐标演示 · 高保真移动 Mock · LOCAL DEMO ONLY</p>
<div class="grid"><section class="panel"><h3>场景配置</h3>
<label>开售倒计时（秒）</label><input id="open" type="number" min="0" max="30"
step="0.05" value="1"><label>本地库存</label><div class="stocks">
<input id="vip" type="number" min="0" value="0" title="VIP">
<input id="front" type="number" min="0" value="1" title="前排">
<input id="back" type="number" min="0" value="2" title="后排"></div>
<label>票档优先级</label><select id="priority">
<option value="vip,front,back">VIP → 前排 → 后排</option>
<option value="front,back,vip">前排 → 后排 → VIP</option></select>
<button id="run">一键运行坐标演示</button><button id="cancel">取消当前运行</button>
</section><section class="panel"><div class="status" id="status">等待运行</div>
<p>本轮 Mock：<span class="origin" id="origin">—</span></p>
<div id="timeline"></div><div class="shots" id="shots"></div>
</section></div></main><script>
const bootSession=document.querySelector('meta[name="demo-session"]').content;
const bootCsrf=document.querySelector('meta[name="demo-csrf"]').content;
if(!sessionStorage.getItem('demo-session')){{
 sessionStorage.setItem('demo-session',bootSession);
 sessionStorage.setItem('demo-csrf',bootCsrf);
}}
let session=sessionStorage.getItem('demo-session');
let csrf=sessionStorage.getItem('demo-csrf');
let current='',streamController=null,streamGeneration=0,streamCursor=0;
let shotVersion='',shotUrls=[],refreshPromise=null;
const timeline=document.getElementById('timeline');
function log(value){{timeline.textContent+=JSON.stringify(value)+'\\n';
timeline.scrollTop=timeline.scrollHeight}}
async function refreshSession(){{
 if(!refreshPromise){{
  const expired=session;
  refreshPromise=(async()=>{{
   const response=await fetch('/api/demo/session',{{method:'POST',
    headers:{{'Content-Type':'application/json','X-Demo-Session':expired}},
    body:'{{}}'}});
   if(!response.ok)return false;
   const credentials=await response.json();
   session=credentials.session;csrf=credentials.csrf;
   sessionStorage.setItem('demo-session',session);
   sessionStorage.setItem('demo-csrf',csrf);return true;
  }})().finally(()=>{{refreshPromise=null}});
 }}
 return refreshPromise;
}}
async function apiFetch(path,options={{}}){{
 const headers=new Headers(options.headers||{{}});
 headers.set('X-Demo-Session',session);options.headers=headers;
 let response=await fetch(path,options);
 if(response.status===401){{
  if(!await refreshSession())return response;
  headers.set('X-Demo-Session',session);
  if(headers.has('X-Demo-CSRF'))headers.set('X-Demo-CSRF',csrf);
  response=await fetch(path,options);
 }}
 return response;
}}
async function renderShots(items){{
 const version=items.map(item=>item.name+':'+item.sha256).join('|');
 if(version===shotVersion)return;
 shotVersion=version;
 const elements=[],urls=[];
 for(const item of items){{
  const response=await apiFetch(item.url);if(!response.ok)continue;
  const url=URL.createObjectURL(await response.blob()),image=document.createElement('img');
  image.alt=item.name;image.src=url;elements.push(image);urls.push(url);
 }}
 if(version!==shotVersion){{for(const url of urls)URL.revokeObjectURL(url);return}}
 for(const url of shotUrls)URL.revokeObjectURL(url);
 shotUrls=urls;
 document.getElementById('shots').replaceChildren(...elements);
}}
async function status(){{
 if(!current)return;const r=await apiFetch('/api/demo/runs/'+current);
 if(!r.ok)return;const data=await r.json();
 document.getElementById('status').textContent=data.status+' / '+(data.outcome||'—');
 document.getElementById('origin').textContent=data.mock_origin||'—';
 await renderShots(data.screenshots);
}}
document.getElementById('run').onclick=async()=>{{
 const body={{open_in:Number(document.getElementById('open').value),
 inventory:{{vip:Number(document.getElementById('vip').value),
 front:Number(document.getElementById('front').value),
 back:Number(document.getElementById('back').value)}},
 priority:document.getElementById('priority').value.split(',')}};
 const r=await apiFetch('/api/demo/runs',{{method:'POST',
 headers:{{'Content-Type':'application/json','X-Demo-CSRF':csrf}},
 body:JSON.stringify(body)}});const data=await r.json();if(!r.ok){{log(data);return}}
 current=data.run_id;timeline.textContent='';startStream();status();
}};
function startStream(){{
 if(streamController)streamController.abort();
 streamGeneration+=1;streamCursor=0;streamLoop(streamGeneration);
}}
async function streamLoop(generation){{
 while(generation===streamGeneration){{
  const controller=new AbortController();streamController=controller;
  let terminal=false,pendingId=streamCursor;
  try{{const r=await apiFetch('/api/demo/runs/'+current+'/events',{{
   headers:{{'Last-Event-ID':String(streamCursor)}},signal:controller.signal}});
   if(!r.ok){{if([401,403,404].includes(r.status))return;
    throw new Error('SSE '+r.status)}}
   const reader=r.body.getReader(),decoder=new TextDecoder();let buffer='';
   while(true){{const part=await reader.read();if(part.done)break;
    buffer+=decoder.decode(part.value,{{stream:true}});const lines=buffer.split('\\n');
    buffer=lines.pop();for(const raw of lines){{const line=raw.replace(/\\r$/,'');
     if(line.startsWith('id:')){{const value=Number(line.slice(3));
      if(Number.isSafeInteger(value)&&value>=0)pendingId=value;continue}}
     if(!line.startsWith('data:'))continue;
     const event=JSON.parse(line.slice(5));streamCursor=pendingId;log(event);status();
     if(event.event==='final'||event.event==='terminal'){{
      terminal=true;controller.abort();break;
     }}
    }}
    if(terminal)break;
   }}
  }}catch(error){{if(error.name==='AbortError'&&terminal)return;
   if(generation!==streamGeneration)return;log({{stream_error:error.name}})}}
  if(terminal||generation!==streamGeneration)return;
  await new Promise(resolve=>setTimeout(resolve,500));
 }}
}}
document.getElementById('cancel').onclick=async()=>{{
 if(!current)return;await apiFetch('/api/demo/runs/'+current,{{method:'DELETE',
 headers:{{'Content-Type':'application/json','X-Demo-CSRF':csrf}},body:'{{}}'}});
 streamGeneration+=1;if(streamController)streamController.abort();status();
}};
const requested=new URLSearchParams(location.search).get('run');
if(requested&&/^[A-Za-z0-9_-]{{43}}$/.test(requested)){{
 current=requested;startStream();status();
}}
setInterval(status,500);
</script></body></html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    manager: RunManager = None
    origin = ""
    sessions = {}
    refreshes = {}
    session_lock = threading.Lock()
    session_ttl = 3600.0
    sse_lock = threading.Lock()
    sse_counts = {}
    sse_total = 0
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, *args):
        pass

    def _send(self, body, content_type, status=200):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; connect-src 'self'; "
            "img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'",
        )
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, value, status=200):
        self._send(
            json.dumps(
                value,
                ensure_ascii=False,
                allow_nan=False,
            ),
            "application/json; charset=utf-8",
            status,
        )

    def _host_ok(self):
        if self.headers.get("Host", "") != urlparse(self.origin).netloc:
            self.close_connection = True
            self._json({"error": "invalid_host"}, 403)
            return False
        return True

    def _session(self, create=False):
        supplied = self.headers.get("X-Demo-Session", "")
        now = time.monotonic()
        with self.session_lock:
            stale = [
                key for key, value in self.sessions.items()
                if value["expires"] <= now
            ]
            for key in stale:
                del self.sessions[key]
            if supplied in self.sessions:
                self.sessions[supplied]["expires"] = now + self.session_ttl
                return supplied, self.sessions[supplied], False
            if not create:
                return None, None, False
            if len(self.sessions) >= 4096:
                oldest = min(
                    self.sessions,
                    key=lambda key: self.sessions[key]["expires"],
                )
                del self.sessions[oldest]
            session_id = secrets.token_urlsafe(32)
            data = {
                "csrf": secrets.token_urlsafe(32),
                "expires": now + self.session_ttl,
            }
            self.sessions[session_id] = data
            return session_id, data, True

    def _rotate_session(self, old_session):
        now = time.monotonic()
        with self.session_lock:
            stale = [
                key for key, value in self.sessions.items()
                if value["expires"] <= now
            ]
            for key in stale:
                del self.sessions[key]
            stale_refreshes = [
                key for key, value in self.refreshes.items()
                if value["expires"] <= now
                or value["session"] not in self.sessions
            ]
            for key in stale_refreshes:
                del self.refreshes[key]
            if old_session in self.sessions:
                self.sessions[old_session]["expires"] = (
                    now + self.session_ttl
                )
                return old_session, self.sessions[old_session]
            mapped = self.refreshes.get(old_session)
            if mapped is not None:
                session_id = mapped["session"]
                self.sessions[session_id]["expires"] = (
                    now + self.session_ttl
                )
                mapped["expires"] = now + self.session_ttl
                return session_id, self.sessions[session_id]
            if len(self.sessions) >= 4096:
                oldest = min(
                    self.sessions,
                    key=lambda key: self.sessions[key]["expires"],
                )
                del self.sessions[oldest]
            session_id = secrets.token_urlsafe(32)
            data = {
                "csrf": secrets.token_urlsafe(32),
                "expires": now + self.session_ttl,
            }
            self.sessions[session_id] = data
            if re.fullmatch(r"[A-Za-z0-9_-]{43,128}", old_session):
                self.refreshes[old_session] = {
                    "session": session_id,
                    "expires": now + self.session_ttl,
                }
            return session_id, data

    def _read_json(self, session):
        if self.headers.get("Origin", "") != self.origin:
            self.close_connection = True
            self._json({"error": "invalid_origin"}, 403)
            return None
        supplied_csrf = self.headers.get("X-Demo-CSRF", "")
        if not supplied_csrf or not hmac.compare_digest(
            supplied_csrf,
            session["csrf"],
        ):
            self.close_connection = True
            self._json({"error": "invalid_csrf"}, 403)
            return None
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            self.close_connection = True
            self._json({"error": "json_required"}, 415)
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            self._json({"error": "invalid_content_length"}, 400)
            return None
        if length < 0 or length > 16 * 1024:
            self.close_connection = True
            self._json({"error": "request_too_large"}, 413)
            return None
        try:
            self.connection.settimeout(2)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8") or "{}")
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ):
            self.close_connection = True
            self._json({"error": "invalid_json"}, 400)
            return None
        finally:
            self.connection.settimeout(5)
        if not isinstance(body, dict):
            self._json({"error": "json_object_required"}, 400)
            return None
        return body

    def do_GET(self):
        if not self._host_ok():
            return
        path = urlparse(self.path).path
        if path == "/demo/dashboard":
            session_id, session, _ = self._session(create=True)
            return self._send(
                render_dashboard(session["csrf"], session_id),
                "text/html; charset=utf-8",
            )
        session_id, session, _ = self._session()
        if session is None:
            return self._json({"error": "invalid_session"}, 401)
        match = re.fullmatch(r"/api/demo/runs/([A-Za-z0-9_-]{43})", path)
        if match:
            record = self.manager.get(match.group(1))
            if record is None:
                return self._json({"error": "not_found"}, 404)
            if record.owner_session != session_id:
                return self._json({"error": "forbidden"}, 403)
            return self._json(record.public())
        match = re.fullmatch(
            r"/api/demo/runs/([A-Za-z0-9_-]{43})/events",
            path,
        )
        if match:
            record = self.manager.get(match.group(1))
            if record is None:
                return self._json({"error": "not_found"}, 404)
            if record.owner_session != session_id:
                return self._json({"error": "forbidden"}, 403)
            return self._events(record, session_id)
        match = re.fullmatch(
            r"/api/demo/runs/([A-Za-z0-9_-]{43})/artifacts/([^/]+)",
            path,
        )
        if match:
            record = self.manager.get(match.group(1))
            if record is None:
                return self._json({"error": "not_found"}, 404)
            if record.owner_session != session_id:
                return self._json({"error": "forbidden"}, 403)
            try:
                raw = self.manager.read_artifact(record, match.group(2))
            except FileNotFoundError:
                return self._json({"error": "not_found"}, 404)
            except ValueError:
                return self._json({"error": "artifact_integrity"}, 409)
            return self._send(raw, "image/png")
        return self._json({"error": "not_found"}, 404)

    def _events(self, record, session_id):
        with self.sse_lock:
            count = self.sse_counts.get(session_id, 0)
            if type(self).sse_total >= 32 or count >= 2:
                return self._json({"error": "too_many_streams"}, 429)
            type(self).sse_total += 1
            self.sse_counts[session_id] = count + 1
        try:
            self._stream_events(record)
        finally:
            with self.sse_lock:
                type(self).sse_total -= 1
                remaining = self.sse_counts.get(session_id, 1) - 1
                if remaining:
                    self.sse_counts[session_id] = remaining
                else:
                    self.sse_counts.pop(session_id, None)

    def _stream_events(self, record):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            cursor = max(
                0,
                int(self.headers.get("Last-Event-ID", "0") or 0),
            )
        except ValueError:
            cursor = 0
        with record.lock:
            cursor = min(cursor, len(record.events))
        try:
            self.wfile.write(b"retry:1000\n\n")
            self.wfile.flush()
            while True:
                with record.condition:
                    if cursor >= len(record.events):
                        if record.status in {"finished", "failed"}:
                            return
                        record.condition.wait(timeout=0.25)
                    pending = list(record.events[cursor:])
                for event in pending:
                    cursor += 1
                    data = json.dumps(
                        event,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    self.wfile.write(
                        f"id:{cursor}\ndata:{data}\n\n".encode("utf-8")
                    )
                    self.wfile.flush()
                if not pending:
                    self.wfile.write(b":keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _mutation_context(self):
        if not self._host_ok():
            return None, None
        session_id, session, _ = self._session()
        if session is None:
            self.close_connection = True
            self._json({"error": "invalid_session"}, 401)
            return None, None
        body = self._read_json(session)
        return session_id, body

    def _refresh_session(self):
        if not self._host_ok():
            return
        if self.headers.get("Origin", "") != self.origin:
            self.close_connection = True
            return self._json({"error": "invalid_origin"}, 403)
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0]
        if content_type.strip().lower() != "application/json":
            self.close_connection = True
            return self._json({"error": "json_required"}, 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.close_connection = True
            return self._json({"error": "invalid_content_length"}, 400)
        if not 0 <= length <= 1024:
            self.close_connection = True
            return self._json({"error": "request_too_large"}, 413)
        try:
            payload = json.loads(
                self.rfile.read(length).decode("utf-8") or "{}"
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            self.close_connection = True
            return self._json({"error": "invalid_json"}, 400)
        if payload != {}:
            return self._json({"error": "empty_object_required"}, 400)
        old_session = self.headers.get("X-Demo-Session", "")
        session_id, session = self._rotate_session(old_session)
        self.manager.transfer_owner(old_session, session_id)
        return self._json({
            "session": session_id,
            "csrf": session["csrf"],
        })

    def do_POST(self):
        if urlparse(self.path).path == "/api/demo/session":
            return self._refresh_session()
        session_id, body = self._mutation_context()
        if body is None:
            return
        if urlparse(self.path).path != "/api/demo/runs":
            return self._json({"error": "not_found"}, 404)
        try:
            record = self.manager.create(body, session_id)
        except ConfigError as exc:
            return self._json({"error": str(exc)}, 400)
        except OwnerConflict as exc:
            return self._json({"error": str(exc)}, 409)
        except Exception:
            return self._json({"error": "run_create_failed"}, 500)
        return self._json(record.public(), 202)

    def do_DELETE(self):
        session_id, body = self._mutation_context()
        if body is None:
            return
        path = urlparse(self.path).path
        match = re.fullmatch(r"/api/demo/runs/([A-Za-z0-9_-]{43})", path)
        if not match:
            return self._json({"error": "not_found"}, 404)
        existing = self.manager.get(match.group(1))
        if existing is not None and existing.owner_session != session_id:
            return self._json({"error": "forbidden"}, 403)
        record = self.manager.cancel(match.group(1))
        if record is None:
            return self._json({"error": "not_found"}, 404)
        return self._json(record.public())


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(
        description="本地高保真票务演示控制台"
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--artifacts",
        default=os.path.join(TESTBED, "artifacts", "demo_runs"),
    )
    parser.add_argument("--headless-agent", action="store_true")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--run-timeout", type=float, default=60)
    parser.add_argument(
        "--session-ttl",
        type=float,
        default=3600,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("port 必须是 0-65535")
    if (
        not math.isfinite(args.run_timeout)
        or args.run_timeout <= 0
    ):
        parser.error("run-timeout 必须是有限正数")
    if not math.isfinite(args.session_ttl) or args.session_ttl <= 0:
        parser.error("session-ttl 必须是有限正数")

    manager = RunManager(
        args.artifacts,
        headed=not args.headless_agent,
        run_timeout=args.run_timeout,
    )
    server = DashboardServer(("127.0.0.1", args.port), DashboardHandler)
    actual_port = server.server_address[1]
    DashboardHandler.manager = manager
    DashboardHandler.origin = f"http://127.0.0.1:{actual_port}"
    DashboardHandler.session_ttl = args.session_ttl
    DashboardHandler.sessions = {}
    DashboardHandler.refreshes = {}
    DashboardHandler.session_lock = threading.Lock()
    DashboardHandler.sse_counts = {}
    DashboardHandler.sse_total = 0
    DashboardHandler.sse_lock = threading.Lock()

    def stop_handler(_signum, _frame):
        raise KeyboardInterrupt

    for signal_name in ("SIGTERM", "SIGHUP", "SIGINT"):
        signum = getattr(signal, signal_name, None)
        if signum is not None:
            signal.signal(signum, stop_handler)
    atexit.register(manager.shutdown)
    print(f"演示控制台: {DashboardHandler.origin}/demo/dashboard", flush=True)
    if not args.no_open:
        webbrowser.open(DashboardHandler.origin + "/demo/dashboard")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.shutdown()
        atexit.unregister(manager.shutdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
