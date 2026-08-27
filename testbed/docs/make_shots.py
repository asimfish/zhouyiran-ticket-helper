#!/usr/bin/env python3
"""生成 README 里的训练器截图。改动训练器 UI 后重跑一次即可。

    python3 testbed/docs/make_shots.py
"""
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

PORT = 8973
BASE = f"http://127.0.0.1:{PORT}"
OUT = pathlib.Path(__file__).resolve().parent
SERVER = OUT.parent / "mock_ticketing" / "server.py"
# 库存给足：截图要的是成绩卡，不是被三千人抢空的售罄页
INV = "vip:2,front:5,back:4000"


def wait_up():
    for _ in range(80):
        try:
            urllib.request.urlopen(f"{BASE}/api/state", timeout=5)
            return True
        except Exception:
            time.sleep(0.1)
    return False


def token_of(html):
    m = (re.search(r"token='([0-9a-f]+)'", html)
         or re.search(r'TOKEN="([0-9a-f]+)"', html))
    return m.group(1) if m else None


def main():
    srv = subprocess.Popen(
        [sys.executable, str(SERVER), "--port", str(PORT), "--open-in", "4",
         "--train", "--train-interval", "60", "--crowd", "3000",
         "--inventory", INV, "--pay-timeout", "120"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        if not wait_up():
            raise SystemExit("靶场没起来")
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1100, "height": 560})
            pg.goto(BASE)
            time.sleep(1.0)
            pg.screenshot(path=str(OUT / "trainer_countdown.png"))

            for _ in range(240):
                if pg.evaluate(
                        "document.getElementById('countdown').textContent") == "已开售":
                    break
                time.sleep(0.05)

            # 造三轮成绩，手速故意不一样，趋势图才有看头
            for i, delay in enumerate((0.35, 0.7, 0.5)):
                time.sleep(delay)
                pg.click("a[href^='/buy?tier=back']")
                tok = token_of(pg.content())
                pg.goto(f"{BASE}/submit?tier=back&token={tok}")
                if i < 2:
                    urllib.request.urlopen(
                        f"{BASE}/api/reset?open_in=0.3&inventory={INV}").read()
                    time.sleep(0.4)
                    pg.goto(BASE)
                    time.sleep(0.15)
            card = pg.query_selector("#scorecard")
            if card is None:
                raise RuntimeError("找不到 #scorecard，请检查成绩卡页面结构")
            card.screenshot(path=str(OUT / "trainer_scorecard.png"))
            b.close()
        print(f"已写入 {OUT}/trainer_countdown.png 和 trainer_scorecard.png")
    finally:
        srv.terminate()
        srv.wait(timeout=5)


if __name__ == "__main__":
    main()
