#!/usr/bin/env python3
"""靶场机制自检：开售门禁 / 挑战 token / 原子库存 / 售罄 / 付款超时回流 / 付款。

自己起一个独立端口的 server 子进程，跑完断言后关掉。
  python3 testbed/mock_ticketing/smoke_test.py
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

PORT = 8901
BASE = f"http://127.0.0.1:{PORT}"
HERE = os.path.dirname(os.path.abspath(__file__))
PAY_TIMEOUT = 2.0

passed, failed = 0, 0


def check(label, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS  {label}")
    else:
        failed += 1
        print(f"  FAIL  {label}  {detail}")


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=5) as r:
        return r.read().decode("utf-8")


def jget(path):
    return json.loads(get(path))


def result_of(html):
    """从结果页提取 (status, 文案)。"""
    status = re.search(r'data-status="(\w+)"', html)
    text = re.search(r'font-weight:700">([^<]*)</div>', html)
    return (status.group(1) if status else "?",
            text.group(1).strip() if text else "")


def main():
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py"),
         "--port", str(PORT), "--open-in", "2",
         "--inventory", "vip:1,front:2,back:3",
         "--pay-timeout", str(PAY_TIMEOUT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):  # 等服务起来
            try:
                jget("/api/state")
                break
            except Exception:
                time.sleep(0.1)
        else:
            print("服务未启动"); return 1

        print("\n[1] 未开售阶段")
        s = jget("/api/state")
        check("state.open == False", s["open"] is False, s)
        st, msg = result_of(get("/buy?tier=vip"))
        check("未开售时 /buy 被拒", st == "fail" and "未开售" in msg, msg)
        st, msg = result_of(get("/submit?tier=vip&token=fake"))
        check("伪造 token 的 /submit 被拒", st == "fail", msg)

        print("\n[2] 等待开售")
        while not jget("/api/state")["open"]:
            time.sleep(0.05)
        check("已进入开售状态", jget("/api/state")["open"] is True)

        print("\n[3] 正常下单（vip 库存 1）")
        html = get("/buy?tier=vip")
        tok = re.search(r"token=(\w+)", html)
        check("挑战页发放了 token", tok is not None)
        html = get(f"/submit?tier=vip&token={tok.group(1)}")
        st, msg = result_of(html)
        oid = re.search(r'data-order="(\w*)"', html).group(1)
        check("下单成功", st == "success", msg)
        check("拿到订单号", bool(oid), oid)
        check("vip 余票归零", jget("/api/state")["tiers"]["vip"]["remaining"] == 0)

        print("\n[4] 售罄拦截")
        st, msg = result_of(get("/buy?tier=vip"))
        check("售罄后 /buy 被拒", st == "fail" and "售罄" in msg, msg)

        print("\n[5] token 单次使用")
        html2 = get("/buy?tier=front")
        tok2 = re.search(r"token=(\w+)", html2).group(1)
        get(f"/submit?tier=front&token={tok2}")
        st, msg = result_of(get(f"/submit?tier=front&token={tok2}"))
        check("同一 token 二次提交被拒", st == "fail" and "挑战" in msg, msg)

        print(f"\n[6] 付款超时回流（等 {PAY_TIMEOUT}s+）")
        time.sleep(PAY_TIMEOUT + 1.0)
        s = jget("/api/state")
        check("vip 库存已回流", s["tiers"]["vip"]["remaining"] == 1, s["tiers"]["vip"])
        check("released 计数 > 0", s["released"] > 0, s["released"])

        print("\n[7] 回流后可再买 + 付款")
        tok3 = re.search(r"token=(\w+)", get("/buy?tier=vip")).group(1)
        html = get(f"/submit?tier=vip&token={tok3}")
        oid3 = re.search(r'data-order="(\w*)"', html).group(1)
        check("回流票下单成功", result_of(html)[0] == "success")
        st, msg = result_of(get(f"/pay?order={oid3}"))
        check("付款成功", st == "success" and "购票成功" in msg, msg)

        print(f"\n===== {passed} passed, {failed} failed =====")
        return 0 if failed == 0 else 1
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
