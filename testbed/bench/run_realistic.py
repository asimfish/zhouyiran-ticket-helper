#!/usr/bin/env python3
"""仿真环境下的对照实验 —— 回答「哪一层才真正决定成败」。

原来的 run_bench.py 跑的是干净靶场（0ms 网络、不缺货、UI 固定、无指纹无排队），
那种条件下所有模式都 100% 成功，延迟差根本没被检验。这个脚本逐层加上现实约束，
测每一层各自吃掉多少成功率。

全部在本地 127.0.0.1 靶场产生，不接触任何真实平台。
"""

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "mock_ticketing", "server.py")
AGENT = os.path.join(ROOT, "gui_agent", "agent.py")

# 单层消融：每一行都是「干净靶场 + 这一层」，彼此独立。
#
# 早先用的是累加式（每行在前一行基础上再叠一层），有个致命缺陷：
# 只要某一层把成功率打到 0（比如人群把票抢光），后面所有层就永远触发不到，
# 那几行全都变成无意义的「已售罄」，看不出它们各自的效果。
LAYERS = [
    ("网络60ms±25", ["--net-delay", "60", "--net-jitter", "25", "--net-surge", "120"]),
    ("UI随机化+选择器混淆", ["--randomize-ui"]),
    ("随机验证码", ["--captcha", "random"]),
    ("排队20/s", ["--queue", "--queue-rate", "20"]),
    ("虚拟人群3000", ["--crowd", "3000", "--crowd-seed", "11"]),
    ("实名限购1张", ["--limit-per-id", "1"]),
    ("行为风控", ["--risk-control"]),
    ("设备指纹", ["--fingerprint"]),
]


def boot(port, extra, inventory, open_in=9999):
    cmd = [sys.executable, SERVER, "--port", str(port), "--open-in", str(open_in),
           "--inventory", inventory, "--pay-timeout", "30"] + extra
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/api/state", timeout=2).read()
            return p, base
        except Exception:
            time.sleep(0.1)
    p.kill()
    raise RuntimeError(f"靶场 {port} 起不来")


def kill(p):
    p.terminate()
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.kill()


def reset(base, open_in, inventory):
    url = f"{base}/api/reset?open_in={open_in}&inventory={inventory}"
    urllib.request.urlopen(url, timeout=10).read()


def state(base):
    return json.loads(urllib.request.urlopen(base + "/api/state", timeout=10).read())


def run_agent(base, mode, timeout=40):
    r = subprocess.run(
        [sys.executable, AGENT, "--base", base, "--mode", mode, "--json",
         "--timeout", "25"],
        capture_output=True, text=True, timeout=timeout)
    for line in reversed(r.stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except Exception:
            continue
    return {"outcome": "error", "reason": (r.stderr or "")[-160:]}


def first_reason(rec):
    for a in rec.get("attempts", []) or []:
        t = a.get("result", "")
        if "成功" not in t:
            return t
    return rec.get("reason", "")


def summarize(recs):
    ok = [r for r in recs if r.get("outcome") == "success"]
    lat = [r["server_latency_ms"] for r in ok if r.get("server_latency_ms")]
    return {
        "n": len(recs), "ok": len(ok),
        "p50": statistics.median(lat) if lat else None,
        "tiers": [r.get("tier") for r in ok],
        "reason": next((first_reason(r) for r in recs
                        if r.get("outcome") != "success"), ""),
    }


# ------------------------------------------------------------------ 实验 A

def exp_ablation(port, mode, trials, inventory):
    print(f"\n===== 实验A：单层消融（mode={mode}，每层 {trials} 轮，库存给足）=====")
    print("  每行 = 干净靶场 + 这一层，彼此独立，所以能看出每层各自吃掉多少\n")
    rows = []
    for label, flags in [("干净靶场（基线）", [])] + LAYERS + [
            ("全部叠加", [f for _, fl in LAYERS for f in fl])]:
        p, base = boot(port, flags, inventory)
        try:
            recs = []
            for i in range(trials):
                reset(base, 4.0, inventory)
                time.sleep(0.2)
                recs.append(run_agent(base, mode))
            s = summarize(recs)
            rows.append((label, s))
            bar = "█" * s["ok"] + "·" * (s["n"] - s["ok"])
            lat = f"{s['p50']:.0f}ms" if s["p50"] else "—"
            got = {}
            for t in s["tiers"]:
                got[t] = got.get(t, 0) + 1
            desc = ",".join(f"{k}×{v}" for k, v in got.items())
            print(f"  {label:<20} {bar} {s['ok']}/{s['n']}  延迟{lat:>8}"
                  f"  {desc:<10} {s['reason'][:44]}")
        finally:
            kill(p)
    return rows


# ------------------------------------------------------------------ 实验 B

def scaled_inventory(n, frac=0.15):
    """库存按人群规模缩放，让问题始终是「能不能挤进前 15%」。

    固定库存会让实验失去区分度：库存 27 张对 3000 人时谁都抢不到，
    「agent 太慢」和「根本没货」就分不开了。
    """
    total = max(6, int(n * frac))
    return f"vip:{max(2, total // 5)},front:{max(2, total * 3 // 10)},back:{max(2, total // 2)}"


def rank_of(base, latency_ms):
    r = json.loads(urllib.request.urlopen(
        f"{base}/api/rank?ms={latency_ms}", timeout=10).read())
    return r["rank"], r["percentile"]


def exp_crowd(port, trials, modes):
    print(f"\n===== 实验B：agent 到底能排到人群的第几分位 =====")
    print("  库存给足（不会售罄），只测速度本身 —— 这样「快」的价值就不受")
    print("  某个任意库存阈值影响。分位 = 开售到下单这段时间里有多少人跑在你前面。\n")
    print("  人群规模   模式          端到端延迟    身前人数    分位    需要库存>此比例才拿得到")
    print("  " + "-" * 84)
    for n in (500, 2000, 6000):
        inv = f"vip:{n * 2},front:{n * 2},back:{n * 2}"   # 给足，保证不因缺货而失败
        flags = ["--net-delay", "60", "--net-jitter", "25",
                 "--crowd", str(n), "--crowd-seed", "11"]
        p, base = boot(port, flags, inv)
        try:
            for mode in modes:
                recs = []
                for _ in range(trials):
                    reset(base, 4.0, inv)
                    time.sleep(0.2)
                    recs.append(run_agent(base, mode))
                s = summarize(recs)
                if not s["p50"]:
                    print(f"  {n:<10} {mode:<12}  失败 {s['reason'][:40]}")
                    continue
                rank, pct = rank_of(base, s["p50"])
                print(f"  {n:<10} {mode:<12} {s['p50']:>8.0f}ms {rank:>10}"
                      f" {pct:>9.1%} {pct:>18.1%}")
        finally:
            kill(p)
    print("\n  读法：分位越小越好。库存占比若低于该分位，这个速度就拿不到票。")


# ------------------------------------------------------------------ 实验 C

def exp_full(port, trials, modes):
    print(f"\n===== 实验C：全仿真环境（每模式 {trials} 轮）=====")
    inv = "vip:400,front:600,back:1500"
    # 分两档跑：先不带人群，隔离出「检测层」的效果；再带人群，看真实合力。
    # 否则人群把票抢光后，指纹/风控根本不会被触发，统计全是 0，什么都测不出。
    variants = [
        ("检测层（网络+UI随机+随机验证码+行为风控+设备指纹+限购，无人群无排队）",
         ["--net-delay", "60", "--net-jitter", "25", "--randomize-ui",
          "--captcha", "random", "--risk-control", "--fingerprint",
          "--limit-per-id", "1"]),
        ("全开（再加人群3000+排队20/s）",
         ["--realistic", "--crowd-seed", "11"]),
    ]
    for title, flags in variants:
        print(f"\n  ── {title}")
        p, base = boot(port, flags, inv)
        try:
            for mode in modes:
                recs = []
                for _ in range(trials):
                    reset(base, 4.0, inv)
                    time.sleep(0.3)
                    recs.append(run_agent(base, mode))
                s = summarize(recs)
                fp = next((r.get("fingerprint") for r in recs
                           if r.get("fingerprint")), None)
                fps = f"指纹评分{fp['score']}" if fp else "指纹未采集"
                print(f"     {mode:<12} {s['ok']}/{s['n']}  {fps}")
                print(f"                  拦截原因: {s['reason'][:84]}")
            snap = state(base)
            print(f"     服务端: 指纹拦截 {snap['fp_blocked']} 次，"
                  f"行为风控拦截 {snap['blocked']} 次，限购拦截 {snap['limit_blocked']} 次")
        finally:
            kill(p)
        port += 1


def exp_deploy(port, trials):
    """直接检验一个具体部署方案：2 台主机，A 抢 2 张 VIP，B 抢 2 张普通票。

    每张票需要一个独立的实名身份（靶场用 cookie 会话代表身份），所以是 4 个
    并发 agent。分三档环境跑，好把「被风控拦」和「根本没货」这两种失败分开。
    """
    from concurrent.futures import ThreadPoolExecutor
    print(f"\n===== 实验D：2 台主机 × 每台 2 张票，到底能拿到几张 =====")
    print("  机器A: 2 个 agent 只抢 VIP    机器B: 2 个 agent 抢前排/后排")
    print("  每个 agent = 一个独立浏览器会话 = 一个实名身份\n")

    scarce = "vip:20,front:30,back:50"      # 100 张对 3000 人 ≈ 3.3%，接近生日会实况
    plenty = "vip:400,front:600,back:1500"  # 2500 张对 3000 人 ≈ 83%，不缺货

    base_flags = ["--net-delay", "60", "--net-jitter", "25", "--randomize-ui",
                  "--captcha", "random", "--limit-per-id", "1",
                  "--crowd", "3000", "--crowd-seed", "11"]
    variants = [
        ("① 全仿真 + 稀缺库存（最接近生日会实况）",
         base_flags + ["--risk-control", "--fingerprint", "--queue",
                       "--queue-rate", "200"], scarce),
        ("② 全仿真 + 库存充足（把「没货」这个原因排除掉）",
         base_flags + ["--risk-control", "--fingerprint", "--queue",
                       "--queue-rate", "200"], plenty),
        ("③ 假设平台没有指纹层也没有行为风控 + 稀缺库存",
         base_flags + ["--queue", "--queue-rate", "200"], scarce),
    ]

    jobs = [("A", "vip"), ("A", "vip"), ("B", "front,back"), ("B", "front,back")]
    for title, flags, inv in variants:
        print(f"  ── {title}")
        p, base = boot(port, flags, inv)
        try:
            got_total, runs = 0, 0
            for _ in range(trials):
                reset(base, 5.0, inv)
                time.sleep(0.3)
                with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
                    futs = [ex.submit(run_agent_tiers, base, "screencast", t)
                            for _, t in jobs]
                    recs = [f.result() for f in futs]
                ok = sum(1 for r in recs if r.get("outcome") == "success")
                got_total += ok
                runs += 1
                detail = []
                for (m, _), r in zip(jobs, recs):
                    if r.get("outcome") == "success":
                        detail.append(f"{m}:{r.get('tier')}✓")
                    else:
                        detail.append(f"{m}:✗")
                reason = next((first_reason(r) for r in recs
                               if r.get("outcome") != "success"), "")
                print(f"     第{runs}轮  拿到 {ok}/4 张  [{' '.join(detail)}]"
                      f"  {reason[:52]}")
            print(f"     >>> 合计 {got_total}/{4 * runs} 张"
                  f"（目标 4 张/轮）\n")
        finally:
            kill(p)
        port += 1


def run_agent_tiers(base, mode, tiers, timeout=60):
    r = subprocess.run(
        [sys.executable, AGENT, "--base", base, "--mode", mode, "--json",
         "--tiers", tiers, "--timeout", "30"],
        capture_output=True, text=True, timeout=timeout)
    for line in reversed(r.stdout.strip().splitlines()):
        try:
            return json.loads(line)
        except Exception:
            continue
    return {"outcome": "error", "reason": (r.stderr or "")[-160:]}


def main():
    ap = argparse.ArgumentParser(description="仿真环境对照实验（只打本地靶场）")
    ap.add_argument("--port", type=int, default=8990)
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--mode", default="screencast", help="实验A 用哪个模式")
    ap.add_argument("--modes", default="screencast,human")
    ap.add_argument("--inventory", default="vip:400,front:600,back:1500",
                    help="实验A 的库存。必须给足：库存一旦被人群清零，后面几层"
                         "（限购/风控/指纹）就永远触发不到，那几行会变成无意义的「已售罄」")
    ap.add_argument("--skip", default="", help="跳过哪些实验，如 a,b")
    args = ap.parse_args()

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    skip = {s.strip().lower() for s in args.skip.split(",")}

    print("=" * 74)
    print("仿真环境对照实验　—　全部本地 127.0.0.1，不接触任何真实平台")
    print("=" * 74)
    if "a" not in skip:
        exp_ablation(args.port, args.mode, args.trials, args.inventory)
    if "b" not in skip:
        exp_crowd(args.port + 1, args.trials, modes)
    if "c" not in skip:
        exp_full(args.port + 2, args.trials, modes)
    if "d" not in skip:
        exp_deploy(args.port + 5, args.trials)
    print("\n完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
