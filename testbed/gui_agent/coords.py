#!/usr/bin/env python3
"""Fixed-coordinate agent for the signed localhost-only mobile demo."""

import argparse
import http.client
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


HERE = os.path.dirname(os.path.abspath(__file__))
TESTBED = os.path.dirname(HERE)
if TESTBED not in sys.path:
    sys.path.insert(0, TESTBED)

from playwright.sync_api import sync_playwright  # noqa: E402

from gui_agent.trace import TraceRecorder  # noqa: E402
from mock_ticketing.demo_profile import (  # noqa: E402
    CAPABILITY_ENV,
    COORDS,
    SIGNING_KEY_ENV,
    UI_VERSION,
    VIEWPORT,
    rect_center,
    validate_mock_origin,
    verify_page_signature,
)


class GuardViolation(RuntimeError):
    pass


class NeedsHuman(RuntimeError):
    pass


class AgentFailure(RuntimeError):
    pass


TERMINAL_STATES = {
    "RESULT_SUCCESS",
    "SOLD_OUT",
    "NEEDS_HUMAN",
    "GUARD_REJECTED",
    "ERROR",
}

TRANSITIONS = {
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


class StateMachine:
    def __init__(self):
        self.state = "DETAIL_WAITING"

    def transition(self, target):
        if target not in TRANSITIONS.get(self.state, set()):
            raise ValueError(f"非法状态迁移: {self.state} -> {target}")
        self.state = target
        return target


def _origin(parsed):
    return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"


def validate_target_url(url, expected_origin=None):
    parsed = urlparse(str(url))
    try:
        port = parsed.port
    except ValueError as exc:
        raise GuardViolation("URL 端口无效") from exc
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        raise GuardViolation("Agent 只允许精确 IPv4 loopback HTTP")
    if parsed.username or parsed.password:
        raise GuardViolation("URL 不允许嵌入凭据")
    if port is None or not 1 <= port <= 65535:
        raise GuardViolation("URL 必须包含有效端口")
    if parsed.fragment:
        raise GuardViolation("URL 不允许 fragment")
    current_origin = _origin(parsed)
    if expected_origin is not None and current_origin != expected_origin:
        raise GuardViolation("请求离开本轮精确 origin")
    return parsed.geturl()


def validate_viewport(values):
    expected = {
        "width": VIEWPORT["width"],
        "height": VIEWPORT["height"],
        "device_scale_factor": VIEWPORT["device_scale_factor"],
        "scroll_x": 0,
        "scroll_y": 0,
    }
    for key, wanted in expected.items():
        actual = values.get(key)
        if actual is None or abs(float(actual) - wanted) > 0.01:
            raise GuardViolation(
                f"视口契约不匹配: {key}={actual}, expected={wanted}"
            )
    visual_expected = {
        "visual_width": VIEWPORT["width"],
        "visual_height": VIEWPORT["height"],
        "visual_scale": 1,
        "visual_offset_x": 0,
        "visual_offset_y": 0,
    }
    for key, wanted in visual_expected.items():
        if key in values and abs(float(values[key]) - wanted) > 0.01:
            raise GuardViolation(
                f"visual viewport 不匹配: {key}={values[key]}"
            )
    return True


def validate_click_target(page, rect, selector):
    x, y = rect_center(rect)
    result = page.evaluate("""({x, y, rect, selector}) => {
        const element = document.querySelector(selector);
        const visual = window.visualViewport;
        if (!element || !visual) return null;
        const box = element.getBoundingClientRect();
        const hit = document.elementFromPoint(x, y);
        return {
            width: window.innerWidth,
            height: window.innerHeight,
            device_scale_factor: window.devicePixelRatio,
            scroll_x: window.scrollX,
            scroll_y: window.scrollY,
            visual_width: visual.width,
            visual_height: visual.height,
            visual_scale: visual.scale,
            visual_offset_x: visual.offsetLeft,
            visual_offset_y: visual.offsetTop,
            box: [box.left, box.top, box.right, box.bottom],
            hit: !!hit && (hit === element || element.contains(hit)),
            disabled: !!element.disabled
        };
    }""", {
        "x": x,
        "y": y,
        "rect": list(rect),
        "selector": selector,
    })
    if not isinstance(result, dict):
        raise GuardViolation("坐标目标不存在")
    validate_viewport(result)
    actual = result["box"]
    if any(abs(float(actual[index]) - rect[index]) > 1 for index in range(4)):
        raise GuardViolation("坐标目标几何已变化")
    if not result["hit"] or result["disabled"]:
        raise GuardViolation("坐标中心不是可点击目标")
    return True


def classify_submission_failure(result):
    if (
        result.get("error_code") == "reserve_rejected"
        and result.get("reason") == "已售罄"
    ):
        return "retry-sold-out"
    raise AgentFailure("本地提交发生非售罄错误")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers,
                         new_url):
        raise GuardViolation("guarded client 拒绝重定向")


class GuardedClient:
    def __init__(self, base, capability, session_id):
        self.base = validate_mock_origin(base)
        self.capability = str(capability)
        self._session_provider = (
            session_id if callable(session_id) else lambda: str(session_id)
        )
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            _NoRedirect(),
        )

    def _target(self, path):
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            raise GuardViolation("guarded client 只接受绝对站内路径")
        target = self.base + path
        return validate_target_url(target, expected_origin=self.base)

    def _request(self, path, method="GET", payload=None):
        target = self._target(path)
        session_id = self._session_provider()
        if not re.fullmatch(r"[0-9a-f]{16}", session_id):
            raise GuardViolation("guarded client session 无效")
        headers = {
            "X-Demo-Capability": self.capability,
            "Cookie": f"sid={session_id}",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Origin"] = self.base
        request = urllib.request.Request(
            target,
            data=data,
            method=method,
            headers=headers,
        )
        try:
            response = self.opener.open(request, timeout=5)
        except GuardViolation:
            raise
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise GuardViolation("guarded client 拒绝重定向") from exc
            response = exc
        validate_target_url(response.geturl(), expected_origin=self.base)
        try:
            raw = response.read().decode("utf-8", "replace")
            return response.status, raw
        finally:
            response.close()

    def get_json(self, path):
        status, raw = self._request(path)
        if status != 200:
            raise AgentFailure(f"本地 GET 失败: HTTP {status}")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AgentFailure("本地 GET 未返回 JSON") from exc
        if not isinstance(payload, dict):
            raise AgentFailure("本地 GET 必须返回 JSON object")
        return payload


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class _GuardProxy(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class _GuardProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    @property
    def guard(self):
        return self.server.guard

    def _error(self, reason, status=502):
        self.guard.reject(reason)
        body = b"blocked by localhost-only demo guard"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_CONNECT(self):
        self._error("浏览器代理拒绝 CONNECT", 403)

    def _forward(self):
        parsed = urlparse(self.path)
        if not parsed.scheme:
            host = self.headers.get("Host", "")
            parsed = urlparse(f"http://{host}{self.path}")
        try:
            validate_target_url(
                parsed.geturl(),
                expected_origin=self.guard.base,
            )
        except GuardViolation:
            self._error("浏览器代理阻止跨 origin 请求", 403)
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error("浏览器代理拒绝无效 Content-Length", 400)
            return
        if content_length < 0 or content_length > 1024 * 1024:
            self._error("浏览器代理拒绝过大请求", 413)
            return
        body = self.rfile.read(content_length) if content_length else None
        headers = {
            key: value
            for key, value in self.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS
            and key.lower() != "host"
        }
        headers["Host"] = urlparse(self.guard.base).netloc
        target = parsed.path or "/"
        if parsed.query:
            target += "?" + parsed.query
        connection = http.client.HTTPConnection(
            "127.0.0.1",
            urlparse(self.guard.base).port,
            timeout=5,
        )
        try:
            connection.request(
                self.command,
                target,
                body=body,
                headers=headers,
            )
            response = connection.getresponse()
            raw = response.read()
            if 300 <= response.status < 400:
                self._error("浏览器代理拒绝重定向", 403)
                return
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                lowered = key.lower()
                if lowered in HOP_BY_HOP_HEADERS or lowered == "content-length":
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except Exception:
            self._error("浏览器代理连接本轮 Mock 失败")
        finally:
            connection.close()

    do_GET = _forward
    do_POST = _forward
    do_HEAD = _forward
    do_OPTIONS = _forward


class BrowserGuard:
    def __init__(self, base):
        self.base = base
        self.violations = []
        self.allowed_requests = 0
        self._proxy = _GuardProxy(("127.0.0.1", 0), _GuardProxyHandler)
        self._proxy.guard = self
        self._proxy_thread = threading.Thread(
            target=self._proxy.serve_forever,
            daemon=True,
        )
        self._proxy_thread.start()
        self.proxy_url = (
            f"http://127.0.0.1:{self._proxy.server_address[1]}"
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def reject(self, reason):
        self.violations.append(str(reason))

    def install(self, context, page):
        binding_name = "__localDemoGuardReport"
        context.expose_binding(
            binding_name,
            lambda _source, reason: self.reject(reason),
        )
        context.add_init_script(f"""
        (() => {{
          const reject = (name) => {{
            globalThis.{binding_name}('检测到 ' + name);
            throw new DOMException(name + ' blocked', 'SecurityError');
          }};
          for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection',
                              'WebTransport']) {{
            if (name in globalThis) {{
              Object.defineProperty(globalThis, name, {{
                configurable: false,
                writable: false,
                value: function() {{ return reject(name); }}
              }});
            }}
          }}
        }})();
        """)

        def route_request(route, request):
            try:
                validate_target_url(
                    request.url,
                    expected_origin=self.base,
                )
            except GuardViolation as exc:
                self.reject(exc)
                route.abort()
                return
            self.allowed_requests += 1
            route.continue_()

        def reject_popup(popup):
            self.reject("检测到弹窗")
            try:
                popup.close()
            except Exception:
                pass

        def reject_download(download):
            self.reject("检测到下载")
            try:
                download.cancel()
            except Exception:
                pass

        def reject_frame(frame):
            if frame != page.main_frame:
                self.reject("检测到 iframe")

        def reject_web_socket(web_socket):
            self.reject("检测到 WebSocket")
            # 不调用 connect_to_server 即由 Playwright 本地接管，目标收不到请求。

        context.route("**/*", route_request)
        context.route_web_socket("**/*", reject_web_socket)
        page.on("popup", reject_popup)
        page.on("download", reject_download)
        page.on("frameattached", reject_frame)

    def check(self):
        if self.violations:
            raise GuardViolation(self.violations[0])

    def close(self):
        self._proxy.shutdown()
        self._proxy.server_close()
        self._proxy_thread.join(timeout=2)


def _current_target(url):
    parsed = urlparse(url)
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return target


def _session_cookie(context, base):
    cookies = context.cookies([base])
    matches = [cookie["value"] for cookie in cookies if cookie["name"] == "sid"]
    if len(matches) != 1 or not re.fullmatch(r"[0-9a-f]{16}", matches[0]):
        raise GuardViolation("缺少服务端签发的演示 session")
    return matches[0]


def validate_page(page, context, monitor, signing_key, run_id,
                  expected_kind=None):
    monitor.check()
    validate_target_url(page.url, expected_origin=monitor.base)
    if len(page.frames) != 1:
        raise GuardViolation("业务页面不允许 iframe")
    metadata = page.evaluate("""() => {
        const root = document.getElementById('demo-root');
        if (!root) return null;
        return {
            signature: root.dataset.demoSignature || '',
            run_id: root.dataset.demoRunId || '',
            session_id: root.dataset.demoSession || '',
            path: root.dataset.demoPath || '',
            ui_version: root.dataset.uiVersion || '',
            page_kind: root.dataset.pageKind || ''
        };
    }""")
    if not isinstance(metadata, dict):
        raise GuardViolation("页面缺少签名根节点")
    session_id = _session_cookie(context, monitor.base)
    if metadata["run_id"] != run_id:
        raise GuardViolation("页面 run_id 不匹配")
    if metadata["session_id"] != session_id:
        raise GuardViolation("页面 session 不匹配")
    if metadata["ui_version"] != UI_VERSION:
        raise GuardViolation("页面 UI 版本不匹配")
    if metadata["path"] != _current_target(page.url):
        raise GuardViolation("页面签名目标与 URL 不匹配")
    if not verify_page_signature(
        metadata["signature"],
        signing_key,
        run_id,
        UI_VERSION,
        metadata["path"],
        session_id,
    ):
        raise GuardViolation("页面 HMAC 签名无效")
    viewport = page.evaluate("""() => ({
        width: window.innerWidth,
        height: window.innerHeight,
        device_scale_factor: window.devicePixelRatio,
        scroll_x: window.scrollX,
        scroll_y: window.scrollY
    })""")
    validate_viewport(viewport)
    monitor.check()
    if metadata["page_kind"] == "challenge":
        raise NeedsHuman("本地页面要求人工验证")
    if expected_kind and metadata["page_kind"] != expected_kind:
        raise GuardViolation(
            f"页面状态错误: {metadata['page_kind']} != {expected_kind}"
        )
    return metadata


def _transition(machine, trace, target, **fields):
    machine.transition(target)
    trace.emit("state", state=machine.state, **fields)


def _goto(page, monitor, target):
    try:
        page.goto(target, wait_until="domcontentloaded", timeout=10_000)
    except Exception as exc:
        monitor.check()
        raise AgentFailure("页面导航失败") from exc
    monitor.check()


def _click(
    page,
    context,
    monitor,
    trace,
    state,
    signing_key,
    run_id,
    expected_kind,
    rect,
    selector,
    action,
    navigate=False,
):
    validate_page(
        page,
        context,
        monitor,
        signing_key,
        run_id,
        expected_kind=expected_kind,
    )
    validate_click_target(page, rect, selector)
    monitor.check()
    x, y = rect_center(rect)
    started = time.perf_counter()
    if navigate:
        try:
            with page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=10_000,
            ):
                page.mouse.click(x, y)
        except Exception as exc:
            monitor.check()
            raise AgentFailure(f"坐标点击未触发导航: {action}") from exc
    else:
        page.mouse.click(x, y)
    monitor.check()
    elapsed = (time.perf_counter() - started) * 1000
    trace.emit(
        "click",
        state=state,
        action=action,
        coordinate={"x": x, "y": y},
        page_path=_current_target(page.url),
        elapsed_ms=round(elapsed, 3),
    )


def _wait_until_open(client, timeout):
    deadline = time.monotonic() + timeout
    latest = None
    while time.monotonic() < deadline:
        latest = client.get_json("/api/state")
        if latest.get("open"):
            return latest
        time.sleep(0.02)
    raise AgentFailure("等待开售超时")


def _clock_offset(client):
    offsets = []
    for _ in range(5):
        before = time.time()
        remote = client.get_json("/api/time")["t"] / 1000.0
        after = time.time()
        offsets.append(remote - (before + (after - before) / 2))
    return sorted(offsets)[len(offsets) // 2]


def run_agent(args, trace):
    machine = StateMachine()
    trace.emit("state", state=machine.state)
    browser = None
    page = None
    monitor = None
    selected_tier = None
    attempts = []

    try:
        monitor = BrowserGuard(args.base)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=not args.headed,
                args=[
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                    "--proxy-bypass-list=<-loopback>",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-domain-reliability",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--no-pings",
                ],
            )
            context = browser.new_context(
                viewport={
                    "width": VIEWPORT["width"],
                    "height": VIEWPORT["height"],
                },
                device_scale_factor=VIEWPORT["device_scale_factor"],
                service_workers="block",
                accept_downloads=False,
                extra_http_headers={
                    "X-Demo-Capability": args.capability,
                },
                proxy={"server": monitor.proxy_url, "bypass": ""},
            )
            context.clear_permissions()
            page = context.new_page()
            monitor.install(context, page)
            _goto(page, monitor, args.base + args.start_path)
            validate_page(
                page,
                context,
                monitor,
                args.signing_key,
                args.run_id,
                expected_kind="detail",
            )
            _session_cookie(context, args.base)
            client = GuardedClient(
                args.base,
                args.capability,
                lambda: _session_cookie(context, args.base),
            )

            def click(rect, selector, action, navigate=False):
                page_kinds = {
                    "DETAIL_READY": "detail",
                    "SELECT": "select",
                    "CONFIRM": "confirm",
                    "SUBMITTING": "confirm",
                }
                return _click(
                    page,
                    context,
                    monitor,
                    trace,
                    machine.state,
                    args.signing_key,
                    args.run_id,
                    page_kinds[machine.state],
                    rect,
                    selector,
                    action,
                    navigate=navigate,
                )

            offset = _clock_offset(client)
            initial = client.get_json("/api/state")
            trace.emit(
                "clock",
                state=machine.state,
                server_offset_ms=round(offset * 1000, 3),
                sale_open_at_ms=round(initial["sale_open_at"] * 1000),
            )
            opened = _wait_until_open(client, args.timeout)
            detected_at_ms = time.time_ns() // 1_000_000
            try:
                page.wait_for_function(
                    "() => !document.getElementById('buy').disabled",
                    timeout=2_000,
                )
            except Exception as exc:
                monitor.check()
                raise AgentFailure("购买按钮未按期开启") from exc
            _transition(
                machine,
                trace,
                "DETAIL_READY",
                sale_open_at_ms=round(opened["sale_open_at"] * 1000),
                detected_at_ms=detected_at_ms,
            )
            trace.screenshot(
                page,
                "detail-ready.png",
                state=machine.state,
            )
            click(
                COORDS["detail"]["buy"],
                "#buy",
                "open-selection",
                navigate=True,
            )
            monitor.check()
            validate_page(
                page,
                context,
                monitor,
                args.signing_key,
                args.run_id,
                expected_kind="select",
            )
            _transition(machine, trace, "SELECT")
            purchase_attempt = 0

            while True:
                state = client.get_json("/api/state")
                candidate = next(
                    (
                        tier
                        for tier in args.priority
                        if tier not in {item["tier"] for item in attempts}
                        and state["tiers"][tier]["remaining"] > 0
                    ),
                    None,
                )
                if candidate is None:
                    monitor.check()
                    _transition(
                        machine,
                        trace,
                        "SOLD_OUT",
                        attempts=attempts,
                    )
                    trace.emit(
                        "final",
                        state=machine.state,
                        outcome="sold_out",
                        attempts=attempts,
                        network_requests=monitor.allowed_requests,
                    )
                    return 4
                for tier in args.priority:
                    if tier == candidate:
                        break
                    if (
                        tier not in {item["tier"] for item in attempts}
                        and state["tiers"][tier]["remaining"] <= 0
                    ):
                        attempts.append({
                            "tier": tier,
                            "result": "unavailable",
                        })
                selected_tier = candidate
                purchase_attempt += 1
                click(
                    COORDS["select"]["tiers"][candidate],
                    f'[data-tier="{candidate}"]',
                    f"select-tier-{candidate}",
                )
                trace.screenshot(
                    page,
                    (
                        "tier-selected.png"
                        if purchase_attempt == 1
                        else f"tier-selected-{purchase_attempt}.png"
                    ),
                    state=machine.state,
                    tier=candidate,
                )
                click(
                    COORDS["select"]["confirm"],
                    "#confirm",
                    "confirm-tier",
                    navigate=True,
                )
                monitor.check()
                validate_page(
                    page,
                    context,
                    monitor,
                    args.signing_key,
                    args.run_id,
                    expected_kind="confirm",
                )
                _transition(machine, trace, "CONFIRM", tier=candidate)
                click(
                    COORDS["confirm"]["attendee"],
                    "#attendee",
                    "select-attendee",
                )
                click(
                    COORDS["confirm"]["terms"],
                    "#terms",
                    "accept-local-terms",
                )
                trace.screenshot(
                    page,
                    (
                        "confirm-ready.png"
                        if purchase_attempt == 1
                        else f"confirm-ready-{purchase_attempt}.png"
                    ),
                    state=machine.state,
                    tier=candidate,
                )
                _transition(machine, trace, "SUBMITTING", tier=candidate)
                click(
                    COORDS["confirm"]["submit"],
                    "#submit",
                    "submit-local-order",
                    navigate=True,
                )
                monitor.check()
                validate_page(
                    page,
                    context,
                    monitor,
                    args.signing_key,
                    args.run_id,
                    expected_kind="result",
                )
                submission_id = parse_qs(
                    urlparse(page.url).query
                ).get("submission_id", [""])[0]
                if not re.fullmatch(r"[0-9a-f]{32}", submission_id):
                    raise GuardViolation("结果页缺少合法 submission_id")
                result = client.get_json(
                    f"/api/demo/submissions/{submission_id}"
                )
                if result.get("state") == "succeeded":
                    attempts.append({
                        "tier": candidate,
                        "result": "succeeded",
                    })
                    monitor.check()
                    trace.screenshot(
                        page,
                        "submitted.png",
                        state=machine.state,
                        tier=candidate,
                    )
                    monitor.check()
                    _transition(
                        machine,
                        trace,
                        "RESULT_SUCCESS",
                        tier=candidate,
                        submission_id=submission_id,
                        token_digest=result.get("token_digest"),
                        order_id=result.get("order_id"),
                    )
                    trace.emit(
                        "final",
                        state=machine.state,
                        outcome="success",
                        tier=candidate,
                        attempts=attempts,
                        submission_id=submission_id,
                        token_digest=result.get("token_digest"),
                        token_state=result.get("state"),
                        order_id=result.get("order_id"),
                        network_requests=monitor.allowed_requests,
                    )
                    return 0

                classify_submission_failure(result)
                attempts.append({
                    "tier": candidate,
                    "result": result.get("reason") or "failed",
                })
                remaining = [
                    tier for tier in args.priority
                    if tier not in {item["tier"] for item in attempts}
                ]
                if not remaining:
                    monitor.check()
                    _transition(
                        machine,
                        trace,
                        "SOLD_OUT",
                        attempts=attempts,
                    )
                    trace.emit(
                        "final",
                        state=machine.state,
                        outcome="sold_out",
                        attempts=attempts,
                        network_requests=monitor.allowed_requests,
                    )
                    return 4
                _goto(page, monitor, args.base + "/demo/select")
                validate_page(
                    page,
                    context,
                    monitor,
                    args.signing_key,
                    args.run_id,
                    expected_kind="select",
                )
                _transition(
                    machine,
                    trace,
                    "SELECT",
                    attempts=attempts,
                )
    except NeedsHuman:
        if machine.state not in TERMINAL_STATES:
            _transition(machine, trace, "NEEDS_HUMAN")
        if page is not None:
            try:
                trace.screenshot(
                    page,
                    "needs-human.png",
                    state=machine.state,
                )
            except Exception:
                pass
        trace.emit(
            "final",
            state=machine.state,
            outcome="needs-human",
            attempts=attempts,
            tier=selected_tier,
        )
        return 3
    except GuardViolation:
        if machine.state not in TERMINAL_STATES:
            _transition(machine, trace, "GUARD_REJECTED")
        if page is not None:
            try:
                trace.screenshot(
                    page,
                    "guard-rejected.png",
                    state=machine.state,
                )
            except Exception:
                pass
        trace.emit(
            "final",
            state=machine.state,
            outcome="guard-rejected",
            attempts=attempts,
            tier=selected_tier,
        )
        return 2
    except Exception as exc:
        if machine.state not in TERMINAL_STATES:
            _transition(
                machine,
                trace,
                "ERROR",
                error_type=type(exc).__name__,
            )
        trace.emit(
            "final",
            state=machine.state,
            outcome="error",
            error_type=type(exc).__name__,
            attempts=attempts,
            tier=selected_tier,
        )
        return 1
    finally:
        if monitor is not None:
            monitor.close()


def _parse_priority(raw):
    priority = [item.strip() for item in raw.split(",") if item.strip()]
    if (
        not priority
        or len(priority) != len(set(priority))
        or any(item not in {"vip", "front", "back"} for item in priority)
    ):
        raise ValueError("tiers 必须是 vip/front/back 的不重复列表")
    return priority


def main():
    parser = argparse.ArgumentParser(
        description="localhost-only 固定坐标购票演示 Agent"
    )
    parser.add_argument("--base", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--tiers", default="vip,front,back")
    parser.add_argument("--trace", required=True)
    parser.add_argument("--screenshots", required=True)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument(
        "--start-path",
        choices=["/demo/event", "/demo/challenge"],
        default="/demo/event",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()
    args.capability = os.environ.get(CAPABILITY_ENV, "")
    args.signing_key = os.environ.get(SIGNING_KEY_ENV, "")

    try:
        args.base = validate_mock_origin(args.base)
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", args.run_id):
            raise GuardViolation("run_id 格式无效")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", args.capability):
            raise GuardViolation("缺少高熵演示 capability")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", args.signing_key):
            raise GuardViolation("缺少高熵页面 signing key")
        if len({args.run_id, args.capability, args.signing_key}) != 3:
            raise GuardViolation("run_id、capability 与 signing key 必须不同")
        if args.timeout <= 0 or not float(args.timeout) < float("inf"):
            raise GuardViolation("timeout 必须是有限正数")
        args.priority = _parse_priority(args.tiers)
    except (ValueError, GuardViolation):
        try:
            trace = TraceRecorder(
                args.trace,
                args.run_id,
                args.screenshots,
                sensitive_values=[
                    args.capability,
                    args.signing_key,
                ],
            )
            trace.emit("state", state="DETAIL_WAITING")
            trace.emit("state", state="GUARD_REJECTED")
            trace.emit(
                "final",
                state="GUARD_REJECTED",
                outcome="guard-rejected",
            )
            trace.close()
        except Exception:
            pass
        return 2

    os.environ.pop(CAPABILITY_ENV, None)
    os.environ.pop(SIGNING_KEY_ENV, None)
    trace = TraceRecorder(
        args.trace,
        args.run_id,
        args.screenshots,
        sensitive_values=[args.capability, args.signing_key],
    )
    try:
        return run_agent(args, trace)
    finally:
        trace.close()


if __name__ == "__main__":
    sys.exit(main())
