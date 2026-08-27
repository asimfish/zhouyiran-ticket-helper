#!/usr/bin/env python3
"""验证训练模式：声音提示、成绩卡、跨轮累积、自动重开。

训练器是给人用的，没法自动点。这里绕过浏览器，直接用 HTTP 走完
「开售 -> 领 token -> 下单」，检查服务端确实产出了成绩卡该有的东西。
"""
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")  # 绝对路径：从任何 cwd 跑都要能起来

PORT = 8951
BASE = f"http://127.0.0.1:{PORT}"
passed = failed = 0


def check(name, cond, note=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {name}" + (f"  — {note}" if note else ""))
    else:
        failed += 1
        print(f"  FAIL  {name}" + (f"  — {note}" if note else ""))


def opener():
    """每个 opener 独立 cookie jar = 独立会话身份。"""
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def get(op, path):
    try:
        with op.open(BASE + path, timeout=10) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        return e.read().decode()  # 4xx 的页面正文同样是要检查的对象


def token_of(html):
    m = (re.search(r"token='([0-9a-f]+)'", html)
         or re.search(r'TOKEN="([0-9a-f]+)"', html))
    return m.group(1) if m else None


def buy(op, tier="back"):
    """走完一次完整下单，返回结果页 HTML。"""
    tok = token_of(get(op, f"/buy?tier={tier}"))
    if not tok:
        return "<no token>"
    return get(op, f"/submit?tier={tier}&token={tok}")


def wait_open(op, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if json.loads(get(op, "/api/state"))["open"]:
            return True
        time.sleep(0.05)
    return False


def main():
    srv = subprocess.Popen(
        [sys.executable, SERVER, "--port", str(PORT), "--open-in", "2",
         "--train", "--train-interval", "6", "--crowd", "500",
         "--inventory", "vip:2,front:5,back:50", "--pay-timeout", "60"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        op = opener()
        for _ in range(60):
            try:
                get(op, "/api/state")
                break
            except Exception:
                time.sleep(0.1)

        print("\n[1] 首页：倒计时声音提示是否装好")
        idx = get(op, "/")
        check("有开启声音的入口", "点此开启声音提示" in idx)
        check("有 3/2/1 踩点提示逻辑", "__trainTick" in idx)
        check("用 rAF 插值而不是只靠 100ms 轮询", "requestAnimationFrame" in idx)
        check("训练模式没顺手打开行为风控",
              '"risk_on": false' in get(op, "/api/state").lower())

        print("\n[2] 第一轮：成绩卡该有的字段")
        check("等到开售", wait_open(op))
        r1 = buy(op)
        check("下单成功", 'data-status="success"' in r1)
        check("成绩卡出现", "第 1 轮成绩" in r1, )
        check("给了本轮用时", "本轮" in r1 and " ms" in r1)
        check("给了个人最好", "个人最好" in r1)
        m = re.search(r'前 <b[^>]*>([\d.]+)%', r1)
        check("给了人群分位", m is not None, f"分位 {m.group(1)}%" if m else "缺失")
        check("分位在有效范围内", m and 0 <= float(m.group(1)) <= 100)
        check("下一轮布好后会自动弹回列表页", "location.href = '/'" in r1)
        # 失败结果页也要能自动弹回；用不存在的票档触发，避免真买掉一张影响轮次计数
        check("失败结果页也会自动弹回",
              "location.href = '/'" in get(op, "/buy?tier=nope"))

        print("\n[3] 第二轮：成绩跨轮累积，且能自动重开")
        check("下一轮自动开售了", wait_open(op, timeout=20))
        r2 = buy(op)
        check("第二轮也能下单", 'data-status="success"' in r2)
        check("轮次累加到 2", "第 2 轮成绩" in r2)
        bars = r2.count("border-radius:3px")
        check("趋势图画了 2 根柱子", bars == 2, f"{bars} 根")

        print("\n[4] 不同人各记各的账")
        op2 = opener()
        check("新会话等到开售", wait_open(op2, timeout=20))
        r3 = buy(op2)
        check("新会话从第 1 轮算起", "第 1 轮成绩" in r3)

        print("\n[5] 非训练模式不该有这些东西")
        p2 = PORT + 1
        srv2 = subprocess.Popen(
            [sys.executable, SERVER, "--port", str(p2), "--open-in", "0.5",
             "--inventory", "back:5", "--pay-timeout", "60"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            op3 = opener()
            for _ in range(60):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{p2}/api/state", timeout=5)
                    break
                except Exception:
                    time.sleep(0.1)
            g = lambda p: urllib.request.urlopen(  # noqa: E731
                f"http://127.0.0.1:{p2}{p}", timeout=10).read().decode()
            check("首页没有声音控件", "点此开启声音提示" not in g("/"))
            time.sleep(1.0)
            tok = token_of(g("/buy?tier=back"))
            res = g(f"/submit?tier=back&token={tok}")
            check("下单成功但不出成绩卡",
                  'data-status="success"' in res and "轮成绩" not in res)
            check("结果页不会自作主张跳走", "location.href = '/'" not in res)
        finally:
            srv2.terminate()
            srv2.wait(timeout=5)
    finally:
        srv.terminate()
        srv.wait(timeout=5)

    print("\n" + "=" * 62)
    print(f"===== {passed} passed, {failed} failed =====")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
