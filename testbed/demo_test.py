#!/usr/bin/env python3
"""本地高保真购票演示验收测试。"""

import argparse
import contextlib
import hashlib
import http.cookiejar
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request


TESTBED = os.path.dirname(os.path.abspath(__file__))
if TESTBED not in sys.path:
    sys.path.insert(0, TESTBED)

PASSED = []
FAILED = []
SERVER = os.path.join(TESTBED, "mock_ticketing", "server.py")
DASHBOARD = os.path.join(TESTBED, "demo_dashboard.py")


def check(name, condition, detail=""):
    bucket = PASSED if condition else FAILED
    bucket.append(name)
    status = "PASS" if condition else "FAIL"
    suffix = f" — {detail}" if detail else ""
    print(f"  {status}  {name}{suffix}")


def expect_error(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type:
        return True
    except Exception:
        return False
    return False


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_call(opener, url, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=headers or {},
    )
    try:
        response = opener.open(request, timeout=5)
    except urllib.error.HTTPError as exc:
        response = exc
    with contextlib.closing(response):
        return (
            response.status,
            response.read().decode("utf-8", "replace"),
            dict(response.headers.items()),
        )


def http_call_bytes(opener, url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        response = opener.open(request, timeout=5)
    except urllib.error.HTTPError as exc:
        response = exc
    with contextlib.closing(response):
        return (
            response.status,
            response.read(),
            dict(response.headers.items()),
        )


class RunningServer:
    def __init__(
        self,
        *,
        demo,
        inventory="vip:0,front:2,back:3",
        open_in=0.05,
        capability="d" * 64,
        signing_key="s" * 64,
        run_id="test-run",
        pay_timeout=60,
    ):
        self.demo = demo
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.capability = capability
        self.signing_key = signing_key
        self.run_id = run_id
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        command = [
            sys.executable,
            SERVER,
            "--port",
            str(self.port),
            "--open-in",
            str(open_in),
            "--inventory",
            inventory,
            "--pay-timeout",
            str(pay_timeout),
        ]
        env = os.environ.copy()
        if demo:
            command.extend(["--demo", "--demo-run-id", run_id])
            env["ZHOUYIRAN_DEMO_CAPABILITY"] = capability
            env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = signing_key
        self.process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def __enter__(self):
        try:
            path = "/api/demo/meta" if self.demo else "/api/state"
            headers = (
                {"X-Demo-Capability": self.capability}
                if self.demo
                else {}
            )
            for _ in range(80):
                if self.process.poll() is not None:
                    error = self.process.stderr.read()
                    raise RuntimeError(f"server exited: {error}")
                try:
                    status, _, _ = http_call(
                        self.opener,
                        self.base + path,
                        headers=headers,
                    )
                    if status == 200:
                        return self
                except OSError:
                    pass
                time.sleep(0.025)
            raise RuntimeError("server did not become ready")
        except Exception:
            self._stop()
            raise

    def __exit__(self, *args):
        self._stop()

    def _stop(self):
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)

    def get(self, path, capability=True):
        headers = {}
        if capability and self.demo:
            headers["X-Demo-Capability"] = self.capability
        return http_call(self.opener, self.base + path, headers=headers)

    def post(self, path, body, *, origin=True, capability=True,
             content_type="application/json"):
        headers = {"Content-Type": content_type}
        if origin:
            headers["Origin"] = self.base
        if capability and self.demo:
            headers["X-Demo-Capability"] = self.capability
        return http_call(
            self.opener,
            self.base + path,
            method="POST",
            body=body,
            headers=headers,
        )


class RunningDashboard:
    def __init__(self, artifacts, env=None, session_ttl=None):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        process_env = os.environ.copy()
        if env:
            process_env.update(env)
        command = [
            sys.executable,
            "-u",
            DASHBOARD,
            "--port",
            str(self.port),
            "--artifacts",
            artifacts,
            "--headless-agent",
            "--no-open",
        ]
        if session_ttl is not None:
            command.extend(["--session-ttl", str(session_ttl)])
        self.process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=process_env,
        )
        self.csrf = ""
        self.session = ""
        self.html = ""

    def __enter__(self):
        try:
            for _ in range(120):
                if self.process.poll() is not None:
                    raise RuntimeError(
                        "dashboard exited: " + self.process.stderr.read()
                    )
                try:
                    status, html, _ = http_call(
                        self.opener,
                        self.base + "/demo/dashboard",
                    )
                    if status == 200:
                        self.html = html
                        match = re.search(
                            r'<meta name="demo-csrf" content="([^"]+)"',
                            html,
                        )
                        if not match:
                            raise RuntimeError("dashboard missing csrf")
                        self.csrf = match.group(1)
                        session_match = re.search(
                            r'<meta name="demo-session" content="([^"]+)"',
                            html,
                        )
                        if not session_match:
                            raise RuntimeError("dashboard missing session")
                        self.session = session_match.group(1)
                        return self
                except OSError:
                    pass
                time.sleep(0.025)
            raise RuntimeError("dashboard did not become ready")
        except Exception:
            self._stop()
            raise

    def __exit__(self, *args):
        self._stop()

    def _stop(self):
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)

    def get(self, path):
        return http_call(
            self.opener,
            self.base + path,
            headers={"X-Demo-Session": self.session},
        )

    def mutate(self, path, body=None, *, method="POST", origin=True,
               csrf=True, content_type="application/json"):
        headers = {"Content-Type": content_type}
        headers["X-Demo-Session"] = self.session
        if origin:
            headers["Origin"] = self.base
        if csrf:
            headers["X-Demo-CSRF"] = self.csrf
        return http_call(
            self.opener,
            self.base + path,
            method=method,
            body={} if body is None else body,
            headers=headers,
        )


def section_profile():
    print("\n[profile] 安全原语与演示配置")
    try:
        from mock_ticketing.demo_profile import (
            ATTENDEES,
            COORDS,
            UI_VERSION,
            VIEWPORT,
            sign_page,
            validate_mock_origin,
            verify_page_signature,
        )
    except Exception as exc:
        check("可导入 demo_profile", False, repr(exc))
        return

    check(
        "接受精确 IPv4 loopback",
        validate_mock_origin("http://127.0.0.1:8899")
        == "http://127.0.0.1:8899",
    )
    invalid = (
        "https://127.0.0.1:8899",
        "http://localhost:8899",
        "http://127.0.0.1",
        "http://127.0.0.1:8899/path",
        "https://detail.damai.cn/item.htm",
    )
    for base in invalid:
        check(
            f"拒绝非法 origin: {base}",
            expect_error(ValueError, validate_mock_origin, base),
        )

    capability = "c" * 64
    run_id = "run-test"
    session_id = "sid-test"
    signature = sign_page(
        capability, run_id, UI_VERSION, "/demo/event", session_id
    )
    check(
        "正确页面签名",
        verify_page_signature(
            signature,
            capability,
            run_id,
            UI_VERSION,
            "/demo/event",
            session_id,
        ),
    )
    check(
        "路径变化后签名失效",
        not verify_page_signature(
            signature,
            capability,
            run_id,
            UI_VERSION,
            "/demo/confirm",
            session_id,
        ),
    )
    check(
        "run 变化后签名失效",
        not verify_page_signature(
            signature,
            capability,
            "other-run",
            UI_VERSION,
            "/demo/event",
            session_id,
        ),
    )
    check(
        "UI 版本变化后签名失效",
        not verify_page_signature(
            signature,
            capability,
            run_id,
            "other-ui-version",
            "/demo/event",
            session_id,
        ),
    )
    check(
        "session 变化后签名失效",
        not verify_page_signature(
            signature,
            capability,
            run_id,
            UI_VERSION,
            "/demo/event",
            "other-session",
        ),
    )

    width, height = VIEWPORT["width"], VIEWPORT["height"]
    rectangles = []
    for page in COORDS.values():
        for value in page.values():
            if isinstance(value, dict):
                rectangles.extend(value.values())
            else:
                rectangles.append(value)
    inside = all(
        0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height
        for x1, y1, x2, y2 in rectangles
    )
    check("所有坐标矩形位于 390×844 内", inside)
    check(
        "演示固定一个虚构观演人",
        list(ATTENDEES) == ["demo-attendee-001"],
    )


def section_flow():
    print("\n[flow] 幂等提交状态")
    try:
        from mock_ticketing.demo_flow import DemoFlowError, DemoSubmissionStore
    except Exception as exc:
        check("可导入 DemoSubmissionStore", False, repr(exc))
        return

    check(
        "拒绝非有限或非正 TTL",
        all(
            expect_error(ValueError, DemoSubmissionStore, ttl_seconds=value)
            for value in (0, -1, float("nan"), float("inf"))
        ),
    )
    check(
        "拒绝非有限或非正终态保留期",
        all(
            expect_error(
                ValueError,
                DemoSubmissionStore,
                retention_seconds=value,
            )
            for value in (0, -1, float("nan"), float("inf"))
        ),
    )

    store = DemoSubmissionStore(ttl_seconds=30)
    prepared = store.prepare(
        run_id="run-a",
        session_id="sid-a",
        tier="front",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    check("prepare 返回 submission_id", bool(prepared.get("submission_id")))
    check("prepare 返回 demo token", bool(prepared.get("token")))
    check("prepare 初始状态为 prepared", prepared.get("state") == "prepared")
    check(
        "公开记录只有 token 摘要",
        prepared.get("token_digest")
        and prepared["token"] not in repr(store.get(prepared["submission_id"])),
    )

    for kwargs, label in (
        ({"quantity": 2}, "拒绝数量不为 1"),
        ({"attendee_id": "real-person"}, "拒绝未知观演人"),
        ({"terms_accepted": False}, "拒绝未同意条款"),
    ):
        payload = {
            "run_id": "run-b",
            "session_id": "sid-b",
            "tier": "vip",
            "attendee_id": "demo-attendee-001",
            "quantity": 1,
            "terms_accepted": True,
        }
        payload.update(kwargs)
        check(
            label,
            expect_error(DemoFlowError, store.prepare, **payload),
        )

    calls = []

    def reserve(tier, session_id):
        calls.append((tier, session_id))
        return True, "order-001", 0.125

    first, first_created = store.submit(
        run_id="run-a",
        session_id="sid-a",
        submission_id=prepared["submission_id"],
        token=prepared["token"],
        reserve=reserve,
    )
    second, second_created = store.submit(
        run_id="run-a",
        session_id="sid-a",
        submission_id=prepared["submission_id"],
        token=prepared["token"],
        reserve=reserve,
    )
    check("首次提交创建结果", first_created and first["state"] == "succeeded")
    check("重复提交返回已有结果", not second_created and second == first)
    check("重复提交只占用一次库存", calls == [("front", "sid-a")])
    check("结果可用 prepare 阶段 ID 查询", store.get(
        prepared["submission_id"]) == first)

    concurrent_store = DemoSubmissionStore(ttl_seconds=30)
    concurrent = concurrent_store.prepare(
        run_id="run-c",
        session_id="sid-c",
        tier="back",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    concurrent_calls = []
    concurrent_results = []

    def slow_reserve(tier, session_id):
        concurrent_calls.append((tier, session_id))
        time.sleep(0.03)
        return True, "order-concurrent", 0.2

    def submit_once():
        concurrent_results.append(concurrent_store.submit(
            run_id="run-c",
            session_id="sid-c",
            submission_id=concurrent["submission_id"],
            token=concurrent["token"],
            reserve=slow_reserve,
        )[0])

    threads = [threading.Thread(target=submit_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("并发重复提交只预占一次", len(concurrent_calls) == 1)
    check(
        "并发调用得到相同结果",
        len(concurrent_results) == 2
        and concurrent_results[0] == concurrent_results[1],
    )

    mismatch = concurrent_store.prepare(
        run_id="run-d",
        session_id="sid-d",
        tier="vip",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    try:
        concurrent_store.submit(
            run_id="wrong-run",
            session_id="sid-d",
            submission_id=mismatch["submission_id"],
            token=mismatch["token"],
            reserve=reserve,
        )
    except DemoFlowError as exc:
        mismatch_status = exc.status
    else:
        mismatch_status = None
    check("请求绑定不一致返回 conflict", mismatch_status == 409)
    for changed, label in (
        ({"session_id": "wrong-session"}, "错误 session 返回 conflict"),
        ({"token": "wrong-token"}, "错误 token 返回 conflict"),
    ):
        payload = {
            "run_id": "run-d",
            "session_id": "sid-d",
            "submission_id": mismatch["submission_id"],
            "token": mismatch["token"],
            "reserve": reserve,
        }
        payload.update(changed)
        try:
            concurrent_store.submit(**payload)
        except DemoFlowError as exc:
            status = exc.status
        else:
            status = None
        check(label, status == 409)

    expiring = DemoSubmissionStore(ttl_seconds=0.01)
    expired = expiring.prepare(
        run_id="run-e",
        session_id="sid-e",
        tier="vip",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    time.sleep(0.02)
    try:
        expiring.submit(
            run_id="run-e",
            session_id="sid-e",
            submission_id=expired["submission_id"],
            token=expired["token"],
            reserve=reserve,
        )
    except DemoFlowError as exc:
        expired_status = exc.status
    else:
        expired_status = None
    check("过期 token 返回 gone", expired_status == 410)

    direct_expiring = DemoSubmissionStore(ttl_seconds=0.01)
    direct_expired = direct_expiring.prepare(
        run_id="run-direct-expiry",
        session_id="sid-direct-expiry",
        tier="vip",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    time.sleep(0.02)
    check(
        "直接查询会刷新过期状态",
        direct_expiring.get(direct_expired["submission_id"])["state"]
        == "expired",
    )

    error_store = DemoSubmissionStore(ttl_seconds=30)
    error_submission = error_store.prepare(
        run_id="run-f",
        session_id="sid-f",
        tier="front",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )

    def broken_reserve(tier, session_id):
        raise RuntimeError("sensitive internal detail")

    error_first, error_created = error_store.submit(
        run_id="run-f",
        session_id="sid-f",
        submission_id=error_submission["submission_id"],
        token=error_submission["token"],
        reserve=broken_reserve,
    )
    error_retry, error_retry_created = error_store.submit(
        run_id="run-f",
        session_id="sid-f",
        submission_id=error_submission["submission_id"],
        token=error_submission["token"],
        reserve=broken_reserve,
    )
    check(
        "内部异常形成稳定幂等失败结果",
        error_created
        and not error_retry_created
        and error_first == error_retry
        and error_first["state"] == "failed",
    )
    check(
        "内部异常详情不对外泄露",
        "sensitive internal detail" not in repr(error_first),
    )

    parallel_store = DemoSubmissionStore(ttl_seconds=30)
    parallel_items = [
        parallel_store.prepare(
            run_id="run-g",
            session_id=f"sid-{index}",
            tier="back",
            attendee_id="demo-attendee-001",
            quantity=1,
            terms_accepted=True,
        )
        for index in range(2)
    ]
    entered = 0
    entered_lock = threading.Lock()
    both_entered = threading.Event()
    release_reserve = threading.Event()
    parallel_results = []

    def blocking_reserve(tier, session_id):
        nonlocal entered
        with entered_lock:
            entered += 1
            if entered == 2:
                both_entered.set()
        release_reserve.wait(0.5)
        return True, f"order-{session_id}", 0.1

    def submit_parallel(index):
        item = parallel_items[index]
        parallel_results.append(parallel_store.submit(
            run_id="run-g",
            session_id=f"sid-{index}",
            submission_id=item["submission_id"],
            token=item["token"],
            reserve=blocking_reserve,
        ))

    parallel_threads = [
        threading.Thread(target=submit_parallel, args=(index,))
        for index in range(2)
    ]
    for thread in parallel_threads:
        thread.start()
    independent = both_entered.wait(0.2)
    release_reserve.set()
    for thread in parallel_threads:
        thread.join()
    check("不同 submission 的 reserve 可并行", independent)
    check("并行 submission 均得到结果", len(parallel_results) == 2)

    cleanup_store = DemoSubmissionStore(
        ttl_seconds=0.01,
        retention_seconds=0.01,
    )
    stale = cleanup_store.prepare(
        run_id="run-stale",
        session_id="sid-stale",
        tier="back",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    time.sleep(0.03)
    cleanup_store.prepare(
        run_id="run-new",
        session_id="sid-new",
        tier="back",
        attendee_id="demo-attendee-001",
        quantity=1,
        terms_accepted=True,
    )
    check(
        "新建记录时清理超过保留期的终态",
        expect_error(
            DemoFlowError,
            cleanup_store.get,
            stale["submission_id"],
        ),
    )


def section_http():
    print("\n[http] 高保真页面与本地接口")
    try:
        server_context = RunningServer(demo=True)
        server = server_context.__enter__()
    except Exception as exc:
        check("demo server 可启动", False, repr(exc))
        return

    try:
        from mock_ticketing.demo_profile import UI_VERSION

        pages = (
            "/demo/event",
            "/demo/select",
            "/demo/confirm?tier=front",
            "/demo/challenge",
        )
        for path in pages:
            status, html, response_headers = server.get(path)
            check(f"{path} 返回 200", status == 200)
            check(f"{path} 标明 LOCAL DEMO", "LOCAL DEMO" in html)
            check(f"{path} 包含 UI 版本", UI_VERSION in html)
            check(
                f"{path} 包含签名元数据",
                all(
                    marker in html
                    for marker in (
                        "data-demo-signature",
                        "data-demo-run-id",
                        "data-demo-session",
                        "data-demo-path",
                    )
                ),
            )
            check(
                f"{path} 不加载外部资源",
                "https://" not in html and "http://" not in html,
            )
            check(
                f"{path} 不在 Cookie 泄露 capability",
                server.capability not in repr(response_headers),
            )

        _, front_html, _ = server.get("/demo/confirm?tier=front")
        _, vip_html, _ = server.get("/demo/confirm?tier=vip")
        front_signature = re.search(
            r'data-demo-signature="([^"]+)"', front_html
        ).group(1)
        vip_signature = re.search(
            r'data-demo-signature="([^"]+)"', vip_html
        ).group(1)
        check("确认页签名绑定票档查询", front_signature != vip_signature)
        from mock_ticketing.demo_profile import verify_page_signature

        event_html = server.get("/demo/event")[1]
        event_signature = re.search(
            r'data-demo-signature="([^"]+)"', event_html
        ).group(1)
        event_session = re.search(
            r'data-demo-session="([^"]+)"', event_html
        ).group(1)
        check(
            "请求 capability 不能伪造页面 HMAC",
            not verify_page_signature(
                event_signature,
                server.capability,
                server.run_id,
                UI_VERSION,
                "/demo/event",
                event_session,
            )
            and verify_page_signature(
                event_signature,
                server.signing_key,
                server.run_id,
                UI_VERSION,
                "/demo/event",
                event_session,
            ),
        )

        try:
            from playwright.sync_api import sync_playwright
            from mock_ticketing.demo_profile import COORDS

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=1,
                    extra_http_headers={
                        "X-Demo-Capability": server.capability,
                    },
                )
                page = context.new_page()
                page.goto(server.base + "/demo/select")
                geometry_ok = True
                geometry_detail = []
                for tier in ("vip", "front", "back"):
                    box = page.locator(
                        f'[data-tier="{tier}"]'
                    ).bounding_box()
                    rect = COORDS["select"]["tiers"][tier]
                    expected = [
                        rect[0],
                        rect[1],
                        rect[2] - rect[0],
                        rect[3] - rect[1],
                    ]
                    actual = [
                        box["x"],
                        box["y"],
                        box["width"],
                        box["height"],
                    ]
                    if any(
                        abs(actual[index] - expected[index]) > 1
                        for index in range(4)
                    ):
                        geometry_ok = False
                        geometry_detail.append(
                            f"{tier}: expected={expected}, actual={actual}"
                        )
                context.close()
                browser.close()
            check(
                "票档 DOM 几何与坐标契约一致",
                geometry_ok,
                "; ".join(geometry_detail),
            )
        except Exception:
            check("票档 DOM 几何可验证", False, traceback.format_exc())

        forged = urllib.request.build_opener()
        forged_status, forged_html, _ = http_call(
            forged,
            server.base + "/demo/event",
            headers={
                "X-Demo-Capability": server.capability,
                "Cookie": "sid=aaaaaaaaaaaaaaaa",
            },
        )
        forged_sid = re.search(
            r'data-demo-session="([^"]+)"', forged_html
        ).group(1)
        check(
            "服务端不接受客户端伪造 session",
            forged_status == 200 and forged_sid != "aaaaaaaaaaaaaaaa",
        )

        reset_status, _, _ = server.get(
            "/api/reset?open_in=1&inventory=vip:1"
        )
        check("demo 模式禁用副作用 GET reset", reset_status == 405)

        wrong_cap_status, _, _ = http_call(
            urllib.request.build_opener(),
            server.base + "/api/demo/meta",
        )
        check("只读接口拒绝缺失 capability", wrong_cap_status == 403)
        leaked_status, _, _ = http_call(
            urllib.request.build_opener(),
            server.base + "/api/fpcheck",
        )
        check(
            "demo GET 白名单外路由 fail closed",
            leaked_status in (403, 404),
        )

        bad_origin_status, _, _ = server.post(
            "/api/demo/prepare",
            {
                "run_id": server.run_id,
                "tier": "front",
                "attendee_id": "demo-attendee-001",
                "quantity": 1,
                "terms_accepted": True,
            },
            origin=False,
        )
        check("副作用接口拒绝缺失 Origin", bad_origin_status == 403)

        bad_type_status, _, _ = server.post(
            "/api/demo/prepare",
            {
                "run_id": server.run_id,
                "tier": "front",
                "attendee_id": "demo-attendee-001",
                "quantity": 1,
                "terms_accepted": True,
            },
            content_type="text/plain",
        )
        check("副作用接口拒绝非 JSON", bad_type_status == 415)

        try:
            malformed_status, _, _ = server.post(
                "/api/demo/prepare",
                ["not", "an", "object"],
            )
        except Exception:
            malformed_status = None
        check("JSON 数组返回 400 而非断开连接", malformed_status == 400)

        try:
            nested_prepare_status, _, _ = server.post(
                "/api/demo/prepare",
                {
                    "run_id": server.run_id,
                    "tier": [],
                    "attendee_id": "demo-attendee-001",
                    "quantity": 1,
                    "terms_accepted": True,
                },
            )
        except Exception:
            nested_prepare_status = None
        check("prepare 嵌套类型错误返回 400", nested_prepare_status == 400)

        try:
            nested_submit_status, _, _ = server.post(
                "/api/demo/submit",
                {
                    "run_id": server.run_id,
                    "submission_id": [],
                    "token": "x",
                },
            )
        except Exception:
            nested_submit_status = None
        check("submit 嵌套类型错误返回 400", nested_submit_status == 400)

        oversized = {"padding": "x" * 20000}
        oversized_status, _, _ = server.post(
            "/api/demo/prepare",
            oversized,
        )
        check("请求体超过上限返回 413", oversized_status == 413)

        invalid_status, _, _ = server.post(
            "/api/demo/prepare",
            {
                "run_id": server.run_id,
                "tier": "front",
                "attendee_id": "demo-attendee-001",
                "quantity": 2,
                "terms_accepted": False,
            },
        )
        check("prepare 校验数量与条款", invalid_status == 400)

        before_status, before_raw, _ = server.get("/api/state")
        before = json.loads(before_raw)
        check("可读取提交前库存", before_status == 200)
        for tier in ("vip", "front", "back"):
            check(
                f"{tier} UI 与 API 价格一致",
                f"¥{before['tiers'][tier]['price']}" in (
                    front_html if tier == "front" else server.get(
                        f"/demo/confirm?tier={tier}"
                    )[1]
                ),
            )
        for _ in range(20):
            if before.get("open"):
                break
            time.sleep(0.01)
            _, before_raw, _ = server.get("/api/state")
            before = json.loads(before_raw)

        prepare_status, prepared_raw, _ = server.post(
            "/api/demo/prepare",
            {
                "run_id": server.run_id,
                "tier": "front",
                "attendee_id": "demo-attendee-001",
                "quantity": 1,
                "terms_accepted": True,
            },
        )
        prepared = json.loads(prepared_raw)
        check(
            "prepare 创建稳定 submission",
            prepare_status == 201
            and prepared.get("submission_id")
            and prepared.get("token"),
        )
        submit_body = {
            "run_id": server.run_id,
            "submission_id": prepared["submission_id"],
            "token": prepared["token"],
        }
        submit_status, submitted_raw, _ = server.post(
            "/api/demo/submit",
            submit_body,
        )
        submitted = json.loads(submitted_raw)
        check(
            "首次 submit 预占本地库存",
            submit_status == 201
            and submitted.get("state") == "succeeded",
            f"status={submit_status}, body={submitted}",
        )
        repeat_status, repeated_raw, _ = server.post(
            "/api/demo/submit",
            submit_body,
        )
        repeated = json.loads(repeated_raw)
        check(
            "重复 submit 返回同一结果",
            repeat_status == 200 and repeated == submitted,
        )

        _, after_raw, _ = server.get("/api/state")
        after = json.loads(after_raw)
        check(
            "重复提交只扣一张库存",
            before["tiers"]["front"]["remaining"]
            - after["tiers"]["front"]["remaining"]
            == 1,
            f"before={before['tiers']['front']}, after={after['tiers']['front']}",
        )
        result_status, result_html, _ = server.get(
            "/demo/result?submission_id=" + prepared["submission_id"]
        )
        check(
            "结果页只声明本地预占",
            result_status == 200
            and "本地库存已预占" in result_html
            and "付款成功" not in result_html,
            f"status={result_status}",
        )
    except Exception:
        check("HTTP 场景完整执行", False, traceback.format_exc())
    finally:
        server_context.__exit__(None, None, None)

    missing_port = free_port()
    env = os.environ.copy()
    env.pop("ZHOUYIRAN_DEMO_CAPABILITY", None)
    missing = subprocess.Popen(
        [
            sys.executable,
            SERVER,
            "--demo",
            "--demo-run-id",
            "missing-cap",
            "--port",
            str(missing_port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    missing_rejected = True
    try:
        missing.wait(timeout=2)
    except subprocess.TimeoutExpired:
        missing_rejected = False
        missing.terminate()
        missing.wait(timeout=2)
    check(
        "缺少 capability 时拒绝启动",
        missing_rejected and missing.returncode != 0,
    )

    missing_signing_env = os.environ.copy()
    missing_signing_env["ZHOUYIRAN_DEMO_CAPABILITY"] = "p" * 64
    missing_signing_env.pop("ZHOUYIRAN_DEMO_SIGNING_KEY", None)
    missing_signing = subprocess.Popen(
        [
            sys.executable,
            SERVER,
            "--demo",
            "--demo-run-id",
            "missing-signing",
            "--port",
            str(free_port()),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=missing_signing_env,
    )
    signing_rejected = True
    try:
        missing_signing.wait(timeout=2)
    except subprocess.TimeoutExpired:
        signing_rejected = False
        missing_signing.terminate()
        missing_signing.wait(timeout=2)
    check(
        "缺少独立 signing key 时拒绝启动",
        signing_rejected and missing_signing.returncode != 0,
    )

    for label, capability, run_id, extra in (
        ("过短 capability", "short", "valid-run", []),
        (
            "不安全 run id",
            "e" * 64,
            "</script><script>window.pwned=1</script>",
            [],
        ),
        ("demo 与 realistic 冲突", "e" * 64, "valid-run", ["--realistic"]),
    ):
        port = free_port()
        env = os.environ.copy()
        env["ZHOUYIRAN_DEMO_CAPABILITY"] = capability
        env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = "q" * 64
        process = subprocess.Popen(
            [
                sys.executable,
                SERVER,
                "--demo",
                "--demo-run-id",
                run_id,
                "--port",
                str(port),
                *extra,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        rejected = True
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            rejected = False
            process.terminate()
            process.wait(timeout=2)
        check(f"{label} 被拒绝", rejected and process.returncode != 0)

    try:
        with RunningServer(
            demo=True,
            open_in=0,
            pay_timeout=0.05,
            inventory="vip:1,front:1,back:1",
            run_id="release-test",
            capability="f" * 64,
        ) as persistent:
            persistent.get("/demo/event")
            prepare_status, raw, _ = persistent.post(
                "/api/demo/prepare",
                {
                    "run_id": persistent.run_id,
                    "tier": "vip",
                    "attendee_id": "demo-attendee-001",
                    "quantity": 1,
                    "terms_accepted": True,
                },
            )
            item = json.loads(raw)
            persistent.post(
                "/api/demo/submit",
                {
                    "run_id": persistent.run_id,
                    "submission_id": item["submission_id"],
                    "token": item["token"],
                },
            )
            time.sleep(0.12)
            _, state_raw, _ = persistent.get("/api/state")
            persistent_state = json.loads(state_raw)
            check(
                "demo 提交不因付款超时释放",
                prepare_status == 201
                and persistent_state["tiers"]["vip"]["remaining"] == 0,
            )
    except Exception as exc:
        check("demo 预占持久性测试可执行", False, repr(exc))

    try:
        from playwright.sync_api import sync_playwright

        with RunningServer(
            demo=True,
            run_id="retry-same-submission",
            inventory="vip:0,front:2,back:0",
            open_in=0,
        ) as retry_server:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                _, state_raw, _ = retry_server.get("/api/state")
                retry_state = json.loads(state_raw)
                if retry_state["open"]:
                    break
                time.sleep(0.02)
            before_retry = retry_state["tiers"]["front"]["remaining"]
            submit_hits = []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(
                    extra_http_headers={
                        "X-Demo-Capability": retry_server.capability,
                    }
                )

                def drop_first_submit(route):
                    submit_hits.append(route.request.url)
                    response = route.fetch()
                    response.body()
                    response.dispose()
                    route.abort()

                context.route("**/api/demo/submit", drop_first_submit)
                page = context.new_page()
                page.goto(retry_server.base + "/demo/confirm?tier=front")
                page.click("#attendee")
                page.click("#terms")
                page.click("#submit")
                page.wait_for_function(
                    "() => document.querySelector('#submit')"
                    ".textContent === '重试提交'",
                    timeout=5_000,
                )
                page.click("#submit")
                page.wait_for_url("**/demo/result?submission_id=**")
                retry_result = page.locator("body").inner_text()
                browser.close()
            _, after_raw, _ = retry_server.get("/api/state")
            after_retry = json.loads(after_raw)["tiers"]["front"]["remaining"]
            check(
                "提交响应丢失后复用同一 submission",
                len(submit_hits) == 1
                and before_retry - after_retry == 1
                and "本地库存已预占" in retry_result,
            )
    except Exception:
        check("提交响应丢失重试场景可执行", False, traceback.format_exc())

    try:
        with RunningServer(demo=False) as legacy:
            status, _, _ = legacy.get(
                "/api/reset?open_in=1&inventory=vip:1"
            )
            check("非 demo 模式 reset 保持兼容", status == 200)
    except Exception as exc:
        check("非 demo 模式可启动", False, repr(exc))


def section_agent():
    print("\n[agent] 坐标状态机、trace 与零外联保护")
    try:
        from gui_agent.coords import (
            AgentFailure,
            GuardViolation,
            GuardedClient,
            StateMachine,
            classify_submission_failure,
            validate_click_target,
            validate_target_url,
            validate_viewport,
        )
        from gui_agent.trace import TraceRecorder, TraceSequenceValidator
        from mock_ticketing.demo_profile import UI_VERSION, VIEWPORT
    except Exception as exc:
        check("可导入坐标 Agent 与 trace", False, repr(exc))
        return

    check(
        "Agent 接受精确本地 origin",
        validate_target_url("http://127.0.0.1:8899/demo/event")
        == "http://127.0.0.1:8899/demo/event",
    )
    for invalid in (
        "https://127.0.0.1:8899/demo/event",
        "http://localhost:8899/demo/event",
        "http://127.0.0.1:8899.evil.test/demo/event",
        "http://127.0.0.1:8899@evil.test/demo/event",
        "https://detail.damai.cn/item.htm",
    ):
        check(
            f"Agent 启动前拒绝 {invalid}",
            expect_error(GuardViolation, validate_target_url, invalid),
        )

    machine = StateMachine()
    legal = [
        "DETAIL_READY",
        "SELECT",
        "CONFIRM",
        "SUBMITTING",
        "RESULT_SUCCESS",
    ]
    for state in legal:
        machine.transition(state)
    check("状态机接受完整成功路径", machine.state == "RESULT_SUCCESS")
    check(
        "状态机拒绝终态继续跳转",
        expect_error(ValueError, machine.transition, "SELECT"),
    )
    check(
        "视口 seam 拒绝 DPR 2",
        expect_error(
            GuardViolation,
            validate_viewport,
            {
                "width": 390,
                "height": 844,
                "device_scale_factor": 2,
                "scroll_x": 0,
                "scroll_y": 0,
            },
        ),
    )
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                device_scale_factor=1,
            )
            page.set_content(
                "<style>body{margin:0;height:2000px}"
                "#target{position:absolute;left:16px;top:782px;"
                "width:358px;height:46px}</style>"
                "<button id='target'>target</button>"
            )
            initial_contract = validate_click_target(
                page,
                (16, 782, 374, 828),
                "#target",
            )
            page.evaluate("window.scrollTo(0, 100)")
            changed_rejected = expect_error(
                GuardViolation,
                validate_click_target,
                page,
                (16, 782, 374, 828),
                "#target",
            )
            browser.close()
        check("点击前坐标契约可验证", initial_contract)
        check("点击前拒绝运行中滚动变化", changed_rejected)
    except Exception:
        check("点击前坐标契约测试可执行", False, traceback.format_exc())

    with tempfile.TemporaryDirectory() as temp_dir:
        trace_path = os.path.join(temp_dir, "trace.jsonl")
        recorder = TraceRecorder(
            trace_path,
            "trace-test",
            sensitive_values=["must-not-appear"],
        )
        recorder.emit("state", state="DETAIL_WAITING")
        check(
            "trace 禁止原始 token",
            expect_error(
                ValueError,
                recorder.emit,
                "state",
                state="ERROR",
                token="must-not-appear",
            ),
        )
        check(
            "trace 按已知敏感值阻止伪装字段泄露",
            expect_error(
                ValueError,
                recorder.emit,
                "state",
                state="ERROR",
                error_type="must-not-appear",
            ),
        )
        with open(trace_path, encoding="utf-8") as handle:
            trace_record = json.loads(handle.readline())
        check(
            "trace 自动记录序号、run 和 UI 版本",
            trace_record["sequence"] == 1
            and trace_record["run_id"] == "trace-test"
            and trace_record["ui_version"],
        )
        check(
            "trace 拒绝未知状态",
            expect_error(
                ValueError,
                recorder.emit,
                "state",
                state="NOT_A_STATE",
            ),
        )
        check(
            "trace 拒绝 NaN",
            expect_error(
                ValueError,
                recorder.emit,
                "clock",
                state="DETAIL_WAITING",
                server_offset_ms=float("nan"),
                sale_open_at_ms=1,
            ),
        )
        check(
            "trace 拒绝缺字段 click 事件",
            expect_error(
                ValueError,
                recorder.emit,
                "click",
                state="DETAIL_READY",
            ),
        )
        check(
            "trace 拒绝终态与 outcome 矛盾",
            expect_error(
                ValueError,
                recorder.emit,
                "final",
                state="RESULT_SUCCESS",
                outcome="sold_out",
            ),
        )
        check(
            "trace 截图摘要必填且不能为 None",
            expect_error(
                ValueError,
                recorder.emit,
                "screenshot",
                state="DETAIL_WAITING",
                screenshot="shots/example.png",
                screenshot_bytes=1,
                screenshot_sha256=None,
            ),
        )
        minimal_final = {
            "sequence": 1,
            "timestamp_ms": 1,
            "monotonic_ms": 1,
            "run_id": "trace-test",
            "ui_version": UI_VERSION,
            "viewport": dict(VIEWPORT),
            "event": "final",
            "state": "RESULT_SUCCESS",
            "outcome": "success",
        }
        check(
            "trace 序列拒绝无前序证据的 success",
            expect_error(
                ValueError,
                TraceSequenceValidator("trace-test").accept,
                minimal_final,
            ),
        )
        recorder.close()

    with tempfile.TemporaryDirectory() as temp_dir:
        target = os.path.join(temp_dir, "target.jsonl")
        link = os.path.join(temp_dir, "trace.jsonl")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("sentinel\n")
        os.symlink(target, link)
        check(
            "trace 拒绝 symlink 输出",
            expect_error(ValueError, TraceRecorder, link, "trace-test"),
        )

    with tempfile.TemporaryDirectory() as temp_dir:
        target = os.path.join(temp_dir, "target.bin")
        trace_path = os.path.join(temp_dir, "trace.jsonl")
        shots = os.path.join(temp_dir, "shots")
        with open(target, "wb") as handle:
            handle.write(b"sentinel")
        recorder = TraceRecorder(trace_path, "race-test", shots)
        screenshot_path = os.path.join(shots, "race.png")

        class RacingPage:
            def screenshot(self, **kwargs):
                if "path" in kwargs:
                    os.unlink(kwargs["path"])
                    os.symlink(target, kwargs["path"])
                    with open(kwargs["path"], "wb") as handle:
                        handle.write(b"overwritten")
                    return None
                os.symlink(target, screenshot_path)
                return b"safe-image"

        race_rejected = expect_error(
            (ValueError, OSError),
            recorder.screenshot,
            RacingPage(),
            "race.png",
            state="DETAIL_WAITING",
        )
        with open(target, "rb") as handle:
            target_content = handle.read()
        recorder.close()
        check(
            "截图 symlink 竞态不能覆盖目标",
            race_rejected and target_content == b"sentinel",
        )

    with tempfile.TemporaryDirectory() as temp_dir:
        recorder = TraceRecorder(
            os.path.join(temp_dir, "trace.jsonl"),
            "duplicate-shot",
            os.path.join(temp_dir, "shots"),
        )

        class BytesPage:
            def __init__(self, payload):
                self.payload = payload

            def screenshot(self):
                return self.payload

        recorder.screenshot(
            BytesPage(b"first"),
            "same.png",
            state="DETAIL_WAITING",
        )
        duplicate_rejected = expect_error(
            OSError,
            recorder.screenshot,
            BytesPage(b"second"),
            "same.png",
            state="DETAIL_WAITING",
        )
        with open(
            os.path.join(temp_dir, "shots", "same.png"),
            "rb",
        ) as handle:
            preserved = handle.read()
        recorder.close()
        check(
            "重复截图名失败时保留首份证据",
            duplicate_rejected and preserved == b"first",
        )

    with tempfile.TemporaryDirectory() as temp_dir:
        shots = os.path.join(temp_dir, "shots")

        class ReplacingRecorder(TraceRecorder):
            def emit(self, event, *, state, **fields):
                payload = super().emit(event, state=state, **fields)
                if event == "screenshot":
                    path = os.path.join(
                        os.path.dirname(self.path),
                        fields["screenshot"],
                    )
                    os.unlink(path)
                    with open(path, "wb") as handle:
                        handle.write(b"replacement")
                return payload

        recorder = ReplacingRecorder(
            os.path.join(temp_dir, "trace.jsonl"),
            "replacement-test",
            shots,
        )
        replaced_rejected = expect_error(
            ValueError,
            recorder.screenshot,
            BytesPage(b"original"),
            "replace.png",
            state="DETAIL_WAITING",
        )
        replacement_path = os.path.join(shots, "replace.png")
        replacement_preserved = os.path.isfile(replacement_path)
        if replacement_preserved:
            with open(replacement_path, "rb") as handle:
                replacement_preserved = handle.read() == b"replacement"
        recorder.close()
        check(
            "检测到目录项替换后不删除替换者文件",
            replaced_rejected and replacement_preserved,
        )

    check(
        "仅明确售罄允许票档回退",
        classify_submission_failure({
            "error_code": "reserve_rejected",
            "reason": "已售罄",
        }) == "retry-sold-out",
    )
    check(
        "内部 reserve 错误不能误报售罄",
        expect_error(
            AgentFailure,
            classify_submission_failure,
            {
                "error_code": "reserve_error",
                "reason": "内部提交失败",
            },
        ),
    )

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    target_hits = []

    class TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

    target_server = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_thread = threading.Thread(
        target=target_server.serve_forever,
        daemon=True,
    )
    target_thread.start()
    target_port = target_server.server_address[1]

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{target_port}/should-not-arrive",
            )
            self.end_headers()

    redirect_server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_thread = threading.Thread(
        target=redirect_server.serve_forever,
        daemon=True,
    )
    redirect_thread.start()
    redirect_base = (
        f"http://127.0.0.1:{redirect_server.server_address[1]}"
    )
    try:
        guarded = GuardedClient(
            redirect_base,
            "g" * 64,
            "0123456789abcdef",
        )
        redirected = expect_error(
            GuardViolation,
            guarded.get_json,
            "/redirect",
        )
        check("guarded client 拒绝跨 origin 重定向", redirected)
        check("重定向目标收到零请求", not target_hits)
    finally:
        redirect_server.shutdown()
        redirect_server.server_close()
        target_server.shutdown()
        target_server.server_close()

    coords_script = os.path.join(TESTBED, "gui_agent", "coords.py")

    def run_fixture_agent(base, run_id, capability, signing_key, root, name):
        env = os.environ.copy()
        env["ZHOUYIRAN_DEMO_CAPABILITY"] = capability
        env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = signing_key
        return subprocess.run(
            [
                sys.executable,
                coords_script,
                "--base",
                base,
                "--run-id",
                run_id,
                "--trace",
                os.path.join(root, f"{name}.jsonl"),
                "--screenshots",
                os.path.join(root, f"{name}-shots"),
                "--timeout",
                "2",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    from mock_ticketing.demo_profile import UI_VERSION, sign_page

    forged_seen = []
    forged_run = "forged-page"
    forged_sid = "1234567890abcdef"
    forged_capability = "u" * 64
    forged_signing_key = "v" * 64

    class ForgedHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            learned = self.headers.get("X-Demo-Capability", "")
            forged_seen.append(learned)
            signature = sign_page(
                learned,
                forged_run,
                UI_VERSION,
                "/demo/event",
                forged_sid,
            )
            body = (
                "<main id='demo-root' "
                f"data-demo-signature='{signature}' "
                f"data-demo-run-id='{forged_run}' "
                f"data-demo-session='{forged_sid}' "
                "data-demo-path='/demo/event' "
                f"data-ui-version='{UI_VERSION}' "
                "data-page-kind='detail'></main>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header(
                "Set-Cookie",
                f"sid={forged_sid}; Path=/; HttpOnly",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    forged_server = ThreadingHTTPServer(("127.0.0.1", 0), ForgedHandler)
    forged_thread = threading.Thread(
        target=forged_server.serve_forever,
        daemon=True,
    )
    forged_thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            forged = run_fixture_agent(
                f"http://127.0.0.1:{forged_server.server_address[1]}",
                forged_run,
                forged_capability,
                forged_signing_key,
                temp_dir,
                "forged",
            )
        check(
            "读取请求 capability 的伪服务仍不能伪造页面",
            forged.returncode == 2
            and forged_capability in forged_seen,
            forged.stderr[-500:],
        )
    finally:
        forged_server.shutdown()
        forged_server.server_close()

    websocket_hits = []

    class WebSocketTargetHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            websocket_hits.append(self.path)
            self.send_response(400)
            self.end_headers()

    websocket_target = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        WebSocketTargetHandler,
    )
    websocket_target_thread = threading.Thread(
        target=websocket_target.serve_forever,
        daemon=True,
    )
    websocket_target_thread.start()
    websocket_run = "websocket-guard"
    websocket_sid = "abcdef0123456789"
    websocket_signing_key = "w" * 64
    websocket_capability = "x" * 64
    websocket_signature = sign_page(
        websocket_signing_key,
        websocket_run,
        UI_VERSION,
        "/demo/event",
        websocket_sid,
    )

    class WebSocketPageHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            script = (
                "<script>new WebSocket('ws://127.0.0.1:"
                f"{websocket_target.server_address[1]}/leak')</script>"
            )
            body = (
                "<main id='demo-root' "
                f"data-demo-signature='{websocket_signature}' "
                f"data-demo-run-id='{websocket_run}' "
                f"data-demo-session='{websocket_sid}' "
                "data-demo-path='/demo/event' "
                f"data-ui-version='{UI_VERSION}' "
                "data-page-kind='detail'></main>"
                + script
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header(
                "Set-Cookie",
                f"sid={websocket_sid}; Path=/; HttpOnly",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    websocket_page = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        WebSocketPageHandler,
    )
    websocket_page_thread = threading.Thread(
        target=websocket_page.serve_forever,
        daemon=True,
    )
    websocket_page_thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            websocket = run_fixture_agent(
                f"http://127.0.0.1:{websocket_page.server_address[1]}",
                websocket_run,
                websocket_capability,
                websocket_signing_key,
                temp_dir,
                "websocket",
            )
        check("浏览器 WebSocket 外联触发 guard exit 2", websocket.returncode == 2)
        check("WebSocket 目标收到零请求", not websocket_hits)
    finally:
        websocket_page.shutdown()
        websocket_page.server_close()
        websocket_target.shutdown()
        websocket_target.server_close()

    webrtc_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    webrtc_socket.bind(("127.0.0.1", 0))
    webrtc_socket.settimeout(0.2)
    webrtc_hits = []
    webrtc_stop = threading.Event()

    def receive_webrtc():
        while not webrtc_stop.is_set():
            try:
                packet, _ = webrtc_socket.recvfrom(4096)
                webrtc_hits.append(packet)
            except socket.timeout:
                continue
            except OSError:
                break

    threading.Thread(target=receive_webrtc, daemon=True).start()
    webrtc_run = "webrtc-guard"
    webrtc_sid = "fedcba9876543210"
    webrtc_signing_key = "2" * 64
    webrtc_capability = "3" * 64
    webrtc_signature = sign_page(
        webrtc_signing_key,
        webrtc_run,
        UI_VERSION,
        "/demo/event",
        webrtc_sid,
    )

    class WebRtcPageHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            script = (
                "<script>(async()=>{const pc=new RTCPeerConnection({iceServers:["
                "{urls:'stun:127.0.0.1:"
                f"{webrtc_socket.getsockname()[1]}'}}]}});"
                "pc.createDataChannel('x');const offer=await pc.createOffer();"
                "await pc.setLocalDescription(offer);})();</script>"
            )
            body = (
                "<main id='demo-root' "
                f"data-demo-signature='{webrtc_signature}' "
                f"data-demo-run-id='{webrtc_run}' "
                f"data-demo-session='{webrtc_sid}' "
                "data-demo-path='/demo/event' "
                f"data-ui-version='{UI_VERSION}' "
                "data-page-kind='detail'></main>"
                + script
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header(
                "Set-Cookie",
                f"sid={webrtc_sid}; Path=/; HttpOnly",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    webrtc_page = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        WebRtcPageHandler,
    )
    threading.Thread(
        target=webrtc_page.serve_forever,
        daemon=True,
    ).start()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            webrtc = run_fixture_agent(
                f"http://127.0.0.1:{webrtc_page.server_address[1]}",
                webrtc_run,
                webrtc_capability,
                webrtc_signing_key,
                temp_dir,
                "webrtc",
            )
        time.sleep(0.1)
        check("RTCPeerConnection 触发 guard exit 2", webrtc.returncode == 2)
        check("WebRTC UDP 目标收到零数据包", not webrtc_hits)
    finally:
        webrtc_page.shutdown()
        webrtc_page.server_close()
        webrtc_stop.set()
        webrtc_socket.close()

    browser_redirect_hits = []

    class BrowserRedirectTarget(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            browser_redirect_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

    browser_redirect_target = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        BrowserRedirectTarget,
    )
    threading.Thread(
        target=browser_redirect_target.serve_forever,
        daemon=True,
    ).start()

    class BrowserRedirectSource(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header(
                "Location",
                "http://127.0.0.1:"
                f"{browser_redirect_target.server_address[1]}/leak",
            )
            self.end_headers()

    browser_redirect_source = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        BrowserRedirectSource,
    )
    threading.Thread(
        target=browser_redirect_source.serve_forever,
        daemon=True,
    ).start()
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            browser_redirect = run_fixture_agent(
                "http://127.0.0.1:"
                f"{browser_redirect_source.server_address[1]}",
                "browser-redirect",
                "y" * 64,
                "z" * 64,
                temp_dir,
                "browser-redirect",
            )
        check(
            "浏览器跨 origin 重定向映射为 guard exit 2",
            browser_redirect.returncode == 2,
            browser_redirect.stderr[-500:],
        )
        check("浏览器重定向目标收到零请求", not browser_redirect_hits)
    finally:
        browser_redirect_source.shutdown()
        browser_redirect_source.server_close()
        browser_redirect_target.shutdown()
        browser_redirect_target.server_close()

    with tempfile.TemporaryDirectory() as temp_dir:
        trace_path = os.path.join(temp_dir, "trace.jsonl")
        screenshots = os.path.join(temp_dir, "shots")
        capability = "h" * 64
        run_id = "agent-success"
        try:
            with RunningServer(
                demo=True,
                inventory="vip:0,front:1,back:1",
                open_in=0.05,
                capability=capability,
                run_id=run_id,
            ) as server:
                env = os.environ.copy()
                env["ZHOUYIRAN_DEMO_CAPABILITY"] = capability
                env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = server.signing_key
                completed = subprocess.run(
                    [
                        sys.executable,
                        coords_script,
                        "--base",
                        server.base,
                        "--run-id",
                        run_id,
                        "--tiers",
                        "vip,front,back",
                        "--trace",
                        trace_path,
                        "--screenshots",
                        screenshots,
                        "--timeout",
                        "8",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=20,
                )
            check(
                "坐标 Agent 完整跑通并自动回退票档",
                completed.returncode == 0,
                completed.stderr[-1000:],
            )
            with open(trace_path, encoding="utf-8") as handle:
                events = [json.loads(line) for line in handle if line.strip()]
            states = [
                event.get("state")
                for event in events
                if event.get("event") == "state"
            ]
            check(
                "trace 覆盖成功状态机",
                all(state in states for state in legal),
                repr(states),
            )
            sequence_validator = TraceSequenceValidator(
                run_id,
                sensitive_values=(capability, server.signing_key),
            )
            sequence_valid = True
            try:
                for event in events:
                    sequence_validator.accept(event)
            except ValueError:
                sequence_valid = False
            check("完整成功 trace 通过跨事件语义校验", sequence_valid)
            none_events = json.loads(json.dumps(events))
            for event in none_events:
                if (
                    event.get("event") == "state"
                    and event.get("state") == "RESULT_SUCCESS"
                ):
                    event["tier"] = None
                    break
            none_validator = TraceSequenceValidator(run_id)
            none_rejected = False
            try:
                for event in none_events:
                    none_validator.accept(event)
            except ValueError:
                none_rejected = True
            check("success 证据字段不能为 None", none_rejected)
            final = events[-1]
            check(
                "最终结果为前排本地预占成功",
                final.get("outcome") == "success"
                and final.get("tier") == "front"
                and final.get("order_id"),
            )
            check(
                "trace 不含原始 capability",
                capability not in json.dumps(events, ensure_ascii=False),
            )
            check(
                "生成四张关键截图",
                all(
                    os.path.isfile(os.path.join(screenshots, name))
                    for name in (
                        "detail-ready.png",
                        "tier-selected.png",
                        "confirm-ready.png",
                        "submitted.png",
                    )
                ),
            )
            screenshot_hashes_valid = True
            for event in events:
                relative = event.get("screenshot")
                if not relative:
                    continue
                artifact = os.path.join(temp_dir, relative)
                with open(artifact, "rb") as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
                if digest != event.get("screenshot_sha256"):
                    screenshot_hashes_valid = False
            check("trace 中的截图摘要均可复验", screenshot_hashes_valid)
            submitted_shot = next(
                event["sequence"]
                for event in events
                if event.get("screenshot", "").endswith("submitted.png")
            )
            success_state = next(
                event["sequence"]
                for event in events
                if event.get("event") == "state"
                and event.get("state") == "RESULT_SUCCESS"
            )
            check(
                "成功终态只在结果截图落盘后记录",
                submitted_shot < success_state,
            )
        except Exception:
            check("坐标 Agent 成功场景可执行", False, traceback.format_exc())

    with tempfile.TemporaryDirectory() as temp_dir:
        env = os.environ.copy()
        env["ZHOUYIRAN_DEMO_CAPABILITY"] = "j" * 64
        env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = "l" * 64
        preflight_trace = os.path.join(temp_dir, "trace.jsonl")
        rejected = subprocess.run(
            [
                sys.executable,
                coords_script,
                "--base",
                "https://detail.damai.cn",
                "--run-id",
                "external-reject",
                "--trace",
                preflight_trace,
                "--screenshots",
                os.path.join(temp_dir, "shots"),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        check("外部 base 在创建浏览器前退出 2", rejected.returncode == 2)
        with open(preflight_trace, encoding="utf-8") as handle:
            preflight_events = [
                json.loads(line) for line in handle if line.strip()
            ]
        preflight_validator = TraceSequenceValidator("external-reject")
        preflight_valid = True
        try:
            for event in preflight_events:
                preflight_validator.accept(event)
        except ValueError:
            preflight_valid = False
        check("启动前拒绝仍生成合法 trace 序列", preflight_valid)

        legacy_rejected = subprocess.run(
            [
                sys.executable,
                os.path.join(TESTBED, "gui_agent", "agent.py"),
                "--base",
                "https://detail.damai.cn",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        check(
            "旧 benchmark Agent 同样在联网前拒绝外部 base",
            legacy_rejected.returncode != 0,
        )

        same_secret = "m" * 64
        env["ZHOUYIRAN_DEMO_CAPABILITY"] = same_secret
        env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = "n" * 64
        collision = subprocess.run(
            [
                sys.executable,
                coords_script,
                "--base",
                "http://127.0.0.1:9",
                "--run-id",
                same_secret,
                "--trace",
                os.path.join(temp_dir, "collision.jsonl"),
                "--screenshots",
                os.path.join(temp_dir, "collision-shots"),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        check("run_id 与 capability 相同会被拒绝", collision.returncode == 2)

    with tempfile.TemporaryDirectory() as temp_dir:
        capability = "k" * 64
        run_id = "agent-challenge"
        try:
            with RunningServer(
                demo=True,
                open_in=0,
                capability=capability,
                run_id=run_id,
            ) as server:
                env = os.environ.copy()
                env["ZHOUYIRAN_DEMO_CAPABILITY"] = capability
                env["ZHOUYIRAN_DEMO_SIGNING_KEY"] = server.signing_key
                challenge = subprocess.run(
                    [
                        sys.executable,
                        coords_script,
                        "--base",
                        server.base,
                        "--run-id",
                        run_id,
                        "--start-path",
                        "/demo/challenge",
                        "--trace",
                        os.path.join(temp_dir, "trace.jsonl"),
                        "--screenshots",
                        os.path.join(temp_dir, "shots"),
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
            check(
                "挑战页以 needs-human 退出",
                challenge.returncode == 3,
                challenge.stderr[-1000:],
            )
        except Exception:
            check("挑战页场景可执行", False, traceback.format_exc())


def section_dashboard():
    print("\n[dashboard] 单命令控制页与运行生命周期")
    try:
        from demo_dashboard import ConfigError, validate_run_config
    except Exception as exc:
        check("可导入 Dashboard 配置校验", False, repr(exc))
        return

    normalized = validate_run_config({
        "open_in": 0.1,
        "inventory": {"vip": 0, "front": 1, "back": 2},
        "priority": ["vip", "front", "back"],
    })
    check(
        "Dashboard 接受结构化场景配置",
        normalized["open_in"] == 0.1
        and normalized["inventory"]["front"] == 1,
    )
    invalid_configs = (
        {
            "open_in": float("nan"),
            "inventory": {"vip": 1, "front": 1, "back": 1},
            "priority": ["vip"],
        },
        {
            "open_in": 1,
            "inventory": {"vip": "1; rm -rf /", "front": 1, "back": 1},
            "priority": ["vip"],
        },
        {
            "open_in": 1,
            "inventory": {"vip": 1, "front": 1, "back": 1},
            "priority": ["vip", "vip"],
        },
        {
            "open_in": 1,
            "inventory": {"vip": 1, "front": 1},
            "priority": ["vip"],
        },
    )
    check(
        "Dashboard 拒绝非有限、注入式或不完整配置",
        all(
            expect_error(ConfigError, validate_run_config, config)
            for config in invalid_configs
        ),
    )

    def process_exists(pid):
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    observed_pids = []
    observed_groups = []
    proxy_hits = []
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class PoisonProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            proxy_hits.append(self.path)
            self.send_response(502)
            self.end_headers()

        do_POST = do_GET
        do_CONNECT = do_GET

    poison_proxy = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        PoisonProxyHandler,
    )
    threading.Thread(
        target=poison_proxy.serve_forever,
        daemon=True,
    ).start()

    def group_exists(pgid):
        if not isinstance(pgid, int) or pgid <= 0:
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    with tempfile.TemporaryDirectory() as artifacts:
        try:
            proxy_url = (
                f"http://127.0.0.1:{poison_proxy.server_address[1]}"
            )
            with RunningDashboard(
                artifacts,
                env={
                    "HTTP_PROXY": proxy_url,
                    "http_proxy": proxy_url,
                    "NO_PROXY": "",
                    "no_proxy": "",
                },
            ) as dashboard:
                check(
                    "Dashboard 页面可打开且无外部资源",
                    "一键运行坐标演示" in dashboard.html
                    and "https://" not in dashboard.html
                    and "http://" not in dashboard.html,
                )
                unauthenticated = urllib.request.build_opener()
                unauth_status, _, _ = http_call(
                    unauthenticated,
                    dashboard.base + "/api/demo/runs/not-found",
                )
                check(
                    "Dashboard 只读 API 要求本地 session",
                    unauth_status == 401,
                )

                config = {
                    "open_in": 0.05,
                    "inventory": {"vip": 0, "front": 1, "back": 1},
                    "priority": ["vip", "front", "back"],
                }
                no_origin, _, _ = dashboard.mutate(
                    "/api/demo/runs",
                    config,
                    origin=False,
                )
                check("Dashboard 写接口拒绝缺失 Origin", no_origin == 403)
                no_csrf, _, _ = dashboard.mutate(
                    "/api/demo/runs",
                    config,
                    csrf=False,
                )
                check("Dashboard 写接口拒绝缺失 CSRF", no_csrf == 403)
                wrong_type, _, _ = dashboard.mutate(
                    "/api/demo/runs",
                    config,
                    content_type="text/plain",
                )
                check("Dashboard 写接口拒绝非 JSON", wrong_type == 415)
                invalid_status, _, _ = dashboard.mutate(
                    "/api/demo/runs",
                    {
                        "open_in": 1,
                        "inventory": {"vip": -1, "front": 1, "back": 1},
                        "priority": ["vip"],
                    },
                )
                check("Dashboard HTTP 层拒绝非法配置", invalid_status == 400)

                created_status, created_raw, _ = dashboard.mutate(
                    "/api/demo/runs",
                    config,
                )
                created = json.loads(created_raw)
                run_id = created.get("run_id", "")
                check(
                    "一键创建每轮独立 Mock 与 Agent",
                    created_status == 202
                    and re.fullmatch(r"[A-Za-z0-9_-]{43}", run_id)
                    and created.get("status") in {"created", "running"},
                )
                check(
                    "公开运行信息不泄露私密密钥",
                    "capability" not in created_raw.lower()
                    and "signing" not in created_raw.lower()
                    and '"token":' not in created_raw.lower(),
                )

                request = urllib.request.Request(
                    dashboard.base
                    + f"/api/demo/runs/{run_id}/events",
                    headers={
                        "Accept": "text/event-stream",
                        "X-Demo-Session": dashboard.session,
                    },
                )
                started = time.monotonic()
                with contextlib.closing(
                    dashboard.opener.open(request, timeout=5)
                ) as stream:
                    content_type = stream.headers.get("Content-Type", "")
                    event_payload = None
                    for _ in range(20):
                        line = stream.readline().decode("utf-8", "replace")
                        if line.startswith("data:"):
                            event_payload = json.loads(line[5:].strip())
                            break
                check(
                    "SSE 在 1 秒内推送本轮事件",
                    content_type.startswith("text/event-stream")
                    and event_payload
                    and event_payload.get("run_id") == run_id
                    and time.monotonic() - started < 1,
                )

                deadline = time.monotonic() + 20
                public = {}
                while time.monotonic() < deadline:
                    status, raw, _ = dashboard.get(
                        f"/api/demo/runs/{run_id}"
                    )
                    public = json.loads(raw)
                    if public.get("status") in {"finished", "failed"}:
                        break
                    time.sleep(0.05)
                check(
                    "Dashboard 完成坐标 Agent 成功场景",
                    status == 200
                    and public.get("status") == "finished"
                    and public.get("outcome") == "success"
                    and public.get("tier") == "front",
                    repr(public),
                )
                check(
                    "finished 只在 Agent 进程组退出后发布",
                    not process_exists(public.get("agent_pid"))
                    and not group_exists(public.get("agent_pgid")),
                )
                check(
                    "毒化宿主代理环境未收到本地密钥请求",
                    not proxy_hits,
                    repr(proxy_hits),
                )
                observed_pids.extend(
                    pid for pid in (
                        public.get("mock_pid"),
                        public.get("agent_pid"),
                    )
                    if isinstance(pid, int)
                )
                first_groups = [
                    public.get("mock_pgid"),
                    public.get("agent_pgid"),
                ]
                check(
                    "Dashboard 保存两个独立进程组 ID",
                    all(isinstance(pgid, int) for pgid in first_groups),
                )
                observed_groups.extend(
                    pgid for pgid in first_groups
                    if isinstance(pgid, int)
                )

                other_opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(
                        http.cookiejar.CookieJar()
                    )
                )
                _, other_html, _ = http_call(
                    other_opener,
                    dashboard.base + "/demo/dashboard",
                )
                other_session = re.search(
                    r'<meta name="demo-session" content="([^"]+)"',
                    other_html,
                ).group(1)
                other_csrf = re.search(
                    r'<meta name="demo-csrf" content="([^"]+)"',
                    other_html,
                ).group(1)
                other_status, _, _ = http_call(
                    other_opener,
                    dashboard.base + f"/api/demo/runs/{run_id}",
                    headers={"X-Demo-Session": other_session},
                )
                check(
                    "运行记录绑定创建它的控制 session",
                    other_status == 403,
                )
                owner_conflict, _, _ = http_call(
                    other_opener,
                    dashboard.base + "/api/demo/runs",
                    method="POST",
                    body={
                        "open_in": 1,
                        "inventory": {"vip": 1, "front": 1, "back": 1},
                        "priority": ["vip", "front", "back"],
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Origin": dashboard.base,
                        "X-Demo-CSRF": other_csrf,
                        "X-Demo-Session": other_session,
                    },
                )
                check(
                    "其他控制 session 不能替换当前运行",
                    owner_conflict == 409,
                )
                screenshots = public.get("screenshots", [])
                check("Dashboard 汇总四张关键截图", len(screenshots) >= 4)
                if screenshots:
                    artifact_status, artifact_raw, artifact_headers = (
                        http_call_bytes(
                            dashboard.opener,
                            dashboard.base + screenshots[-1]["url"],
                            headers={
                                "X-Demo-Session": dashboard.session,
                            },
                        )
                    )
                    check(
                        "Dashboard 校验摘要后提供截图",
                        artifact_status == 200
                        and artifact_headers.get(
                            "Content-Type", ""
                        ).startswith("image/png")
                        and hashlib.sha256(
                            artifact_raw
                        ).hexdigest()
                        == screenshots[-1]["sha256"],
                    )
                try:
                    from playwright.sync_api import sync_playwright

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context()
                        context.add_init_script(
                            script=(
                                "try{sessionStorage.setItem("
                                f"'demo-session',{json.dumps(dashboard.session)});"
                                "sessionStorage.setItem("
                                f"'demo-csrf',{json.dumps(dashboard.csrf)});"
                                "}catch(e){}"
                            )
                        )
                        page = context.new_page()
                        page_errors = []
                        page.on(
                            "pageerror",
                            lambda error: page_errors.append(str(error)),
                        )
                        page.goto(
                            dashboard.base
                            + f"/demo/dashboard?run={run_id}",
                            wait_until="domcontentloaded",
                        )
                        page.wait_for_function(
                            """() => {
                              const images = [...document.querySelectorAll(
                                '.shots img'
                              )];
                              return images.length >= 4
                                && images.every(image => image.naturalWidth > 0);
                            }""",
                            timeout=8_000,
                        )
                        browser.close()
                    check(
                        "真实浏览器通过带 session 的 Blob 显示四图",
                        not page_errors,
                        repr(page_errors),
                    )
                except Exception:
                    check(
                        "真实浏览器通过带 session 的 Blob 显示四图",
                        False,
                        traceback.format_exc(),
                    )

                second_status, second_raw, _ = dashboard.mutate(
                    "/api/demo/runs",
                    {
                        "open_in": 5,
                        "inventory": {"vip": 1, "front": 1, "back": 1},
                        "priority": ["vip", "front", "back"],
                    },
                )
                second = json.loads(second_raw)
                check("新建 run 使用新随机 ID", second_status == 202
                      and second["run_id"] != run_id)
                _, first_after_raw, _ = dashboard.get(
                    f"/api/demo/runs/{run_id}"
                )
                first_after = json.loads(first_after_raw)
                check(
                    "新建 run 回收旧 Mock 但保留成功终态",
                    first_after.get("outcome") == "success"
                    and first_after.get("status") == "finished",
                )
                observed_pids.extend(
                    pid for pid in (
                        second.get("mock_pid"),
                        second.get("agent_pid"),
                    )
                    if isinstance(pid, int)
                )
                second_groups = [
                    second.get("mock_pgid"),
                    second.get("agent_pgid"),
                ]
                observed_groups.extend(
                    pgid for pgid in second_groups
                    if isinstance(pgid, int)
                )
                cancel_status, cancel_raw, _ = dashboard.mutate(
                    f"/api/demo/runs/{second['run_id']}",
                    method="DELETE",
                )
                cancelled = json.loads(cancel_raw)
                check(
                    "DELETE 取消并回收当前运行",
                    cancel_status == 200
                    and cancelled.get("outcome") == "cancelled",
                )
                time.sleep(0.2)
                check(
                    "取消后 Mock、Agent 及其进程组均退出",
                    all(not process_exists(pid) for pid in observed_pids)
                    and all(
                        not group_exists(pgid)
                        for pgid in observed_groups
                    ),
                )
                try:
                    from playwright.sync_api import sync_playwright

                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(headless=True)
                        context = browser.new_context()
                        context.add_init_script(
                            script=(
                                "try{sessionStorage.setItem("
                                "'demo-session','expired-session');"
                                "sessionStorage.setItem("
                                "'demo-csrf','expired-csrf');}catch(e){}"
                            )
                        )
                        page = context.new_page()
                        post_statuses = []

                        def capture_response(response):
                            if (
                                response.request.method == "POST"
                                and response.url.endswith("/api/demo/runs")
                            ):
                                post_statuses.append(response.status)

                        page.on("response", capture_response)
                        page.goto(
                            dashboard.base + "/demo/dashboard",
                            wait_until="domcontentloaded",
                        )
                        page.fill("#open", "5")
                        page.click("#run")
                        page.wait_for_function(
                            "() => document.querySelector('#origin')"
                            ".textContent !== '—'",
                            timeout=8_000,
                        )
                        page.click("#cancel")
                        page.wait_for_function(
                            "() => document.querySelector('#status')"
                            ".textContent.includes('cancelled')",
                            timeout=8_000,
                        )
                        browser.close()
                    check(
                        "过期 session 的首次 POST 可在 401 后自动重试",
                        post_statuses[:2] == [401, 202],
                        repr(post_statuses),
                    )
                except Exception:
                    check(
                        "过期 session 的首次 POST 可在 401 后自动重试",
                        False,
                        traceback.format_exc(),
                    )
        except Exception:
            check("Dashboard 端到端场景可执行", False, traceback.format_exc())

    with tempfile.TemporaryDirectory() as expiring_artifacts:
        try:
            with RunningDashboard(
                expiring_artifacts,
                session_ttl=0.2,
            ) as expiring_dashboard:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    page = browser.new_page()
                    statuses = []
                    page.on(
                        "response",
                        lambda response: statuses.append(
                            (response.request.method, response.url, response.status)
                        ),
                    )
                    page.goto(expiring_dashboard.base + "/demo/dashboard")
                    page.wait_for_timeout(300)
                    page.fill("#open", "5")
                    page.click("#run")
                    page.wait_for_function(
                        "() => document.querySelector('#origin')"
                        ".textContent !== '—'",
                        timeout=8_000,
                    )
                    page.click("#cancel")
                    page.wait_for_function(
                        "() => document.querySelector('#status')"
                        ".textContent.includes('cancelled')",
                        timeout=8_000,
                    )
                    browser.close()
                run_statuses = [
                    status for method, url, status in statuses
                    if method == "POST" and url.endswith("/api/demo/runs")
                ]
                refresh_statuses = [
                    status for method, url, status in statuses
                    if method == "POST" and url.endswith("/api/demo/session")
                ]
                check(
                    "真实过期 control session 可刷新并继续同次操作",
                    run_statuses[:2] == [401, 202]
                    and 200 in refresh_statuses,
                    repr(statuses),
                )
                old_session = expiring_dashboard.session
                time.sleep(0.25)
                refresh_results = []
                barrier = threading.Barrier(3)

                def refresh_once():
                    barrier.wait()
                    status, raw, _ = http_call(
                        urllib.request.build_opener(),
                        expiring_dashboard.base + "/api/demo/session",
                        method="POST",
                        body={},
                        headers={
                            "Content-Type": "application/json",
                            "Origin": expiring_dashboard.base,
                            "X-Demo-Session": old_session,
                        },
                    )
                    refresh_results.append((status, json.loads(raw)))

                refresh_threads = [
                    threading.Thread(target=refresh_once)
                    for _ in range(2)
                ]
                for thread in refresh_threads:
                    thread.start()
                barrier.wait()
                for thread in refresh_threads:
                    thread.join(timeout=3)
                check(
                    "同一过期 session 的并发刷新返回同一凭据",
                    len(refresh_results) == 2
                    and all(item[0] == 200 for item in refresh_results)
                    and len({
                        item[1]["session"] for item in refresh_results
                    }) == 1
                    and len({
                        item[1]["csrf"] for item in refresh_results
                    }) == 1,
                    repr(refresh_results),
                )
        except Exception:
            check(
                "真实过期 control session 可刷新并继续同次操作",
                False,
                traceback.format_exc(),
            )

    time.sleep(0.1)
    poison_proxy.shutdown()
    poison_proxy.server_close()
    check(
        "Dashboard 退出后不遗留子进程",
        all(not process_exists(pid) for pid in observed_pids)
        and all(not group_exists(pgid) for pgid in observed_groups),
    )


def section_e2e():
    print("\n[e2e] 可视化一键运行完整演示")
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        check("E2E 可导入 Playwright", False, repr(exc))
        return

    with tempfile.TemporaryDirectory() as temp_dir:
        artifacts = os.path.join(temp_dir, "artifacts")
        dashboard_shot = os.path.join(temp_dir, "dashboard.png")
        try:
            with RunningDashboard(artifacts) as dashboard:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    requests = []
                    page_errors = []
                    page.on("request", lambda request: requests.append(request.url))
                    page.on(
                        "pageerror",
                        lambda error: page_errors.append(str(error)),
                    )
                    page.goto(
                        dashboard.base + "/demo/dashboard",
                        wait_until="domcontentloaded",
                    )
                    page.fill("#open", "0.1")
                    page.fill("#vip", "0")
                    page.fill("#front", "1")
                    page.fill("#back", "1")
                    page.click("#run")
                    page.wait_for_function(
                        """() => {
                          const status = document.querySelector('#status')
                            .textContent;
                          const images = [...document.querySelectorAll(
                            '.shots img'
                          )];
                          return status.includes('finished / success')
                            && images.length >= 4
                            && images.every(image => image.naturalWidth > 0);
                        }""",
                        timeout=20_000,
                    )
                    status_text = page.locator("#status").inner_text()
                    timeline_text = page.locator("#timeline").inner_text()
                    mock_origin = page.locator("#origin").inner_text()
                    image_count = page.locator(".shots img").count()
                    page.screenshot(path=dashboard_shot, full_page=True)
                    page.click("#cancel")
                    browser.close()
                check(
                    "UI 一次点击完成本地自动坐标流程",
                    status_text == "finished / success"
                    and "RESULT_SUCCESS" in timeline_text
                    and '"event":"click"' in timeline_text,
                )
                check(
                    "UI 展示本轮 Mock 与四张可验证截图",
                    mock_origin.startswith("http://127.0.0.1:")
                    and image_count >= 4
                    and os.path.getsize(dashboard_shot) > 10_000,
                )
                check(
                    "Dashboard 浏览器零外部请求",
                    requests
                    and all(
                        url.startswith(dashboard.base)
                        or url.startswith("blob:")
                        for url in requests
                    ),
                    repr(requests),
                )
                check("Dashboard E2E 无页面异常", not page_errors, repr(page_errors))
        except Exception:
            check("一键可视化 E2E 可执行", False, traceback.format_exc())


SECTIONS = {
    "profile": section_profile,
    "flow": section_flow,
    "http": section_http,
    "agent": section_agent,
    "dashboard": section_dashboard,
    "e2e": section_e2e,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--section", choices=[
        "profile", "flow", "http", "agent", "dashboard", "e2e",
    ])
    args = parser.parse_args()
    names = [args.section] if args.section else list(SECTIONS)
    for name in names:
        fn = SECTIONS.get(name)
        if fn is None:
            check(f"section {name} 已实现", False, "尚未实现")
            continue
        try:
            fn()
        except Exception:
            check(f"section {name} 未抛异常", False, traceback.format_exc())

    print(f"\n===== {len(PASSED)} passed, {len(FAILED)} failed =====")
    if FAILED:
        print("失败项: " + ", ".join(FAILED))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
