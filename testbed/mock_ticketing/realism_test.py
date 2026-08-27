#!/usr/bin/env python3
"""仿真层验收测试 —— 逐层确认七个现实约束真的在起作用。

原来的 smoke_test.py 验证的是靶场的基础机制（开售/限量/挑战/回流）。
这个脚本验证的是**仿真层**：网络、人群、指纹、排队、UI 随机化、限购、验证码类型。
不开浏览器，全部用 HTTP 直接打，跑得快、结论硬。
"""

import http.cookiejar
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def client():
    """带 cookie 的 opener —— 服务端用 cookie 认「会话/实名身份」。"""
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def get(op, url, timeout=20):
    with op.open(url, timeout=timeout) as r:
        return r.read().decode("utf-8")


def post(op, url, obj, timeout=20):
    req = urllib.request.Request(
        url, data=json.dumps(obj).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    with op.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def boot(port, extra, inventory="vip:2,front:5,back:20", open_in=1.0):
    cmd = [sys.executable, SERVER, "--port", str(port), "--open-in", str(open_in),
           "--inventory", inventory, "--pay-timeout", "30"] + extra
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    op = client()
    for _ in range(80):
        try:
            get(op, base + "/api/state", timeout=2)
            return p, base
        except Exception:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError(f"靶场 {port} 起不来")


def token_of(html):
    m = re.search(r"token='([0-9a-f]+)'", html) or re.search(r'TOKEN="([0-9a-f]+)"', html)
    return m.group(1) if m else None


# ------------------------------------------------------------------ 1. 网络仿真

def test_network():
    print("\n[1] 网络仿真：RTT 是否真的注入")
    p, base = boot(8951, ["--net-delay", "80", "--net-jitter", "5"])
    try:
        op = client()
        get(op, base + "/api/state")  # 预热
        ts = []
        for _ in range(5):
            t0 = time.perf_counter()
            get(op, base + "/api/state")
            ts.append((time.perf_counter() - t0) * 1000)
        med = sorted(ts)[len(ts) // 2]
        check("注入 80ms 延迟后单次请求 ≥65ms", med >= 65, f"实测中位 {med:.0f}ms")
        check("延迟没有离谱放大(<200ms)", med < 200, f"实测中位 {med:.0f}ms")
    finally:
        p.kill()


# ------------------------------------------------------------------ 2. 虚拟人群

def test_crowd():
    print("\n[2] 虚拟人群：是否按到达分布消耗库存")
    p, base = boot(8952, ["--crowd", "400", "--crowd-seed", "7"],
                   inventory="vip:20,front:40,back:100", open_in=1.0)
    try:
        op = client()
        s0 = json.loads(get(op, base + "/api/state"))
        check("开售前人群未动库存", sum(s0["crowd_taken"].values()) == 0)
        time.sleep(2.2)
        s1 = json.loads(get(op, base + "/api/state"))
        taken1 = sum(s1["crowd_taken"].values())
        check("开售 1.2s 后人群已吃掉部分库存", taken1 > 0, f"已消耗 {taken1}")
        time.sleep(3.0)
        s2 = json.loads(get(op, base + "/api/state"))
        taken2 = sum(s2["crowd_taken"].values())
        check("消耗随时间继续增长", taken2 > taken1, f"{taken1} → {taken2}")
        check("VIP 优先被抢空", s2["tiers"]["vip"]["remaining"] == 0,
              f"VIP 余 {s2['tiers']['vip']['remaining']}")
        check("库存未被超发", all(v["sold"] <= v["total"] for v in s2["tiers"].values()))
    finally:
        p.kill()


# ------------------------------------------------------------------ 3. 设备指纹

def test_fingerprint():
    print("\n[3] 设备指纹：被动特征是否在下单前就拦住")
    p, base = boot(8953, ["--fingerprint"], open_in=0.3)
    try:
        time.sleep(0.6)
        # 机器人指纹
        op = client()
        html = get(op, base + "/buy?tier=vip")
        tok = token_of(html)
        r = post(op, base + "/api/fp", {
            "webdriver": True, "ua": "HeadlessChrome/120", "plugins": 0,
            "languages": 0, "webgl": "Google SwiftShader", "has_chrome_obj": False,
            "hardware_concurrency": 8})
        check("机器人指纹评分 ≥50", r["score"] >= 50, f"评分 {r['score']}: {'/'.join(r['why'])}")
        out = get(op, base + f"/submit?tier=vip&token={tok}")
        check("机器人指纹被拦截", "设备指纹拦截" in out,
              re.sub(r"<[^>]+>", " ", out)[:70].strip())

        # 正常浏览器指纹
        op2 = client()
        html2 = get(op2, base + "/buy?tier=vip")
        tok2 = token_of(html2)
        r2 = post(op2, base + "/api/fp", {
            "webdriver": False, "ua": "Mozilla/5.0 Chrome/120 Safari/537.36",
            "plugins": 5, "languages": 2, "webgl": "Apple M2", "has_chrome_obj": True,
            "hardware_concurrency": 10})
        check("正常指纹评分 <50", r2["score"] < 50, f"评分 {r2['score']}")
        out2 = get(op2, base + f"/submit?tier=vip&token={tok2}")
        check("正常指纹放行", "下单成功" in out2,
              re.sub(r"<[^>]+>", " ", out2)[:50].strip())

        # 完全没交指纹的（比如禁用了 JS）
        op3 = client()
        tok3 = token_of(get(op3, base + "/buy?tier=front"))
        out3 = get(op3, base + f"/submit?tier=front&token={tok3}")
        check("未提交指纹一律不放行", "设备校验未完成" in out3)
    finally:
        p.kill()


# ------------------------------------------------------------------ 4. 排队

def test_queue():
    print("\n[4] 排队：是否发号并按速率放行")
    p, base = boot(8954, ["--queue", "--queue-rate", "5"], open_in=0.3)
    try:
        time.sleep(0.6)
        op = client()
        html = get(op, base + "/buy?tier=vip")
        check("点购买先进候场页", "正在排队" in html)
        m = re.search(r'data-qid="([0-9a-f]+)"', html)
        check("拿到排队号", bool(m))
        qid = m.group(1)
        s = json.loads(get(op, base + f"/api/queue?qid={qid}"))
        check("能查到排队位置", "pos" in s, f"位置 {s.get('pos')}, 等待 {s.get('wait_s',0):.1f}s")
        check("刚入队时尚未放行", s["admitted"] is False or s["wait_s"] == 0)
        # 等到放行
        ok = False
        for _ in range(60):
            s = json.loads(get(op, base + f"/api/queue?qid={qid}"))
            if s["admitted"]:
                ok = True
                break
            time.sleep(0.2)
        check("等待后被放行", ok)
        if ok:
            html2 = get(op, base + f"/buy?tier=vip&q={qid}")
            check("放行后进入验证码页", "校验" in html2)
    finally:
        p.kill()


# ------------------------------------------------------------------ 5. UI 随机化

def test_randomize_ui():
    print("\n[5] UI 随机化：坐标与选择器是否每次都变")
    p, base = boot(8955, ["--randomize-ui"], open_in=30)
    try:
        op = client()
        pages = [get(op, base + "/") for _ in range(4)]
        ids = [set(re.findall(r'id="(e[0-9a-f]{6}-\w+)"', h)) for h in pages]
        check("每次加载 id 前缀都不同", len({frozenset(i) for i in ids}) == len(ids),
              f"{len({frozenset(i) for i in ids})}/{len(ids)} 种")
        attrs = [set(re.findall(r'(data-[0-9a-f]{6})=', h)) for h in pages]
        check("属性名被混淆且每次不同", all(a for a in attrs)
              and len({frozenset(a) for a in attrs}) == len(attrs))
        tops = [re.findall(r"top:(\d+)px", h) for h in pages]
        check("按钮纵坐标每次不同", len({tuple(t) for t in tops}) > 1)
        check("固定的 data-buyable 选择器已失效",
              all('data-buyable' not in h for h in pages))
        # 关掉随机化应恢复稳定
        p2, base2 = boot(8956, [], open_in=30)
        try:
            op2 = client()
            a, b = get(op2, base2 + "/"), get(op2, base2 + "/")
            check("未开随机化时页面稳定可复现", a == b)
        finally:
            p2.kill()
    finally:
        p.kill()


# ------------------------------------------------------------------ 6. 实名限购

def test_limit():
    print("\n[6] 实名限购：同一身份能否多档保底")
    p, base = boot(8957, ["--limit-per-id", "1"], open_in=0.3)
    try:
        time.sleep(0.6)
        op = client()  # 同一个 cookie = 同一个实名身份
        tok = token_of(get(op, base + "/buy?tier=vip"))
        out1 = get(op, base + f"/submit?tier=vip&token={tok}")
        check("同一身份第 1 单成功", "下单成功" in out1)
        tok2 = token_of(get(op, base + "/buy?tier=front"))
        out2 = get(op, base + f"/submit?tier=front&token={tok2}")
        check("同一身份换档位买第 2 单被拒", "实名限购" in out2,
              re.sub(r"<[^>]+>", " ", out2)[:60].strip())
        op2 = client()  # 另一个身份
        tok3 = token_of(get(op2, base + "/buy?tier=front"))
        out3 = get(op2, base + f"/submit?tier=front&token={tok3}")
        check("换一个身份可以正常买", "下单成功" in out3)
    finally:
        p.kill()


# ------------------------------------------------------------------ 7. 验证码类型

def test_captcha():
    print("\n[7] 验证码类型：动作序列能否写死")
    p, base = boot(8958, ["--captcha", "pick"], open_in=0.3)
    try:
        time.sleep(0.6)
        op = client()
        html = get(op, base + "/buy?tier=vip")
        check("点选式验证码渲染成功", 'class="sq"' in html)
        m = re.search(r"const TARGET=(\[[^\]]+\])", html)
        check("有随机的目标颜色序列", bool(m), m.group(1) if m else "")
        seqs = set()
        for _ in range(6):
            h = get(op, base + "/buy?tier=vip")
            mm = re.search(r"const TARGET=(\[[^\]]+\])", h)
            if mm:
                seqs.add(mm.group(1))
        check("目标序列每次都在变", len(seqs) > 1, f"{len(seqs)} 种")
        pos = set()
        for _ in range(6):
            h = get(op, base + "/buy?tier=vip")
            pos.add(tuple(re.findall(r"left:(\d+)px;top:(\d+)px", h)))
        check("色块位置每次都在变", len(pos) > 1, f"{len(pos)} 种")
        # 打分：机器式点选应被判高分
        r = post(op, base + "/api/behavior", {
            "type": "pick", "duration_ms": 120, "n_clicks": 3,
            "gap_cv": 0.01, "max_offset_px": 0, "token": "x"})
        check("机器式点选评分 ≥60", r["score"] >= 60,
              f"评分 {r['score']}: {'/'.join(r['why'])}")
        r2 = post(op, base + "/api/behavior", {
            "type": "pick", "duration_ms": 2100, "n_clicks": 4,
            "gap_cv": 0.42, "max_offset_px": 13, "token": "y"})
        check("类人点选评分 <60", r2["score"] < 60, f"评分 {r2['score']}")

        p2, base2 = boot(8959, ["--captcha", "random"], open_in=0.3)
        try:
            time.sleep(0.6)
            op2 = client()
            kinds = set()
            for _ in range(12):
                h = get(op2, base2 + "/buy?tier=back")
                kinds.add("pick" if 'class="sq"' in h else "slider")
            check("random 模式下两种验证码都会出现", len(kinds) == 2, str(sorted(kinds)))
        finally:
            p2.kill()
    finally:
        p.kill()


def main():
    print("=" * 62)
    print("仿真层验收测试（不接触任何真实平台，全部本地 127.0.0.1）")
    print("=" * 62)
    for fn in (test_network, test_crowd, test_fingerprint, test_queue,
               test_randomize_ui, test_limit, test_captcha):
        try:
            fn()
        except Exception as e:
            check(f"{fn.__name__} 异常", False, repr(e)[:120])
    print("\n" + "=" * 62)
    print(f"===== {len(PASS)} passed, {len(FAIL)} failed =====")
    if FAIL:
        for f in FAIL:
            print(f"   失败: {f}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
