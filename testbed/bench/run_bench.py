#!/usr/bin/env python3
"""Benchmark：在本地靶场上量化 GUI agent 的能力。

两组实验：
  A. 模式对照 —— dom / vision / human 各跑 N 轮，比成功率与端到端延迟
     （动作路径相同，只有感知层不同，所以差值就是感知开销）
  B. 竞争回退 —— K 个 agent 同时抢，VIP 只有 1 张，看优先级回退是否真的兜住

自己起靶场、自己关，跑完打印汇总表。
  python3 testbed/bench/run_bench.py --trials 5
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "mock_ticketing", "server.py")
AGENT = os.path.join(ROOT, "gui_agent", "agent.py")


def wait_up(base, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/state", timeout=2).read()
            return True
        except Exception:
            time.sleep(0.1)
    return False


def reset(base, open_in, inventory):
    url = f"{base}/api/reset?open_in={open_in}&inventory={inventory}"
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read().decode())


def run_agent(base, mode, tiers="vip,front,back", reaction=250):
    cmd = [sys.executable, AGENT, "--base", base, "--mode", mode,
           "--tiers", tiers, "--reaction-ms", str(reaction), "--json"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    line = (p.stdout or "").strip().splitlines()
    if not line:
        return {"outcome": "error", "reason": (p.stderr or "")[-300:]}
    try:
        return json.loads(line[-1])
    except json.JSONDecodeError:
        return {"outcome": "error", "reason": line[-1][:300]}


def pct(vals, q):
    return float(np.percentile(vals, q)) if vals else float("nan")


def fmt(v, nd=1):
    return "n/a" if v is None or (isinstance(v, float) and np.isnan(v)) else f"{v:.{nd}f}"


def experiment_modes(base, modes, trials, inventory, open_in):
    print(f"\n===== 实验A：模式对照（每模式 {trials} 轮，库存 {inventory}）=====")
    rows = []
    for mode in modes:
        recs = []
        for i in range(trials):
            reset(base, open_in, inventory)
            rec = run_agent(base, mode)
            recs.append(rec)
            ok = rec.get("outcome")
            print(f"  [{mode}] 第{i+1}/{trials}轮: {ok}"
                  f"{' ' + str(rec.get('tier')) if ok == 'success' else ''}"
                  f"  服务端延迟={fmt(rec.get('server_latency_ms'))}ms")
        succ = [r for r in recs if r.get("outcome") == "success"]
        lat = [r["server_latency_ms"] for r in succ if r.get("server_latency_ms")]
        det = [r["detect_after_open_ms"] for r in recs if r.get("detect_after_open_ms")]
        frame = [r["perception"]["per_frame_ms"] for r in recs if r.get("perception")]
        rows.append({
            "mode": mode,
            "success": f"{len(succ)}/{trials}",
            "detect_p50": pct(det, 50),
            "lat_p50": pct(lat, 50),
            "lat_p99": pct(lat, 99),
            "frame": pct(frame, 50),
        })

    print("\n  模式      成功率   发现开售(p50)  端到端延迟p50  端到端延迟p99  单帧感知")
    print("  " + "-" * 74)
    for r in rows:
        print(f"  {r['mode']:<9} {r['success']:<8} {fmt(r['detect_p50']):>10} ms"
              f" {fmt(r['lat_p50']):>13} ms {fmt(r['lat_p99']):>13} ms"
              f" {fmt(r['frame'],2):>9} ms")
    return rows


def experiment_contention(base, k, mode, open_in):
    """VIP 只 1 张，K 个 agent 同抢，检验优先级回退是否兜住。"""
    inventory = "vip:1,front:2,back:10"
    print(f"\n===== 实验B：竞争回退（{k} 个 {mode} agent 同抢，库存 {inventory}）=====")
    reset(base, open_in, inventory)
    with ThreadPoolExecutor(max_workers=k) as ex:
        recs = list(ex.map(lambda _: run_agent(base, mode), range(k)))

    got = {}
    for i, r in enumerate(recs, 1):
        tier = r.get("tier") if r.get("outcome") == "success" else None
        got[tier] = got.get(tier, 0) + 1
        print(f"  agent{i}: {r.get('outcome')}"
              f"  票档={tier}  延迟={fmt(r.get('server_latency_ms'))}ms"
              f"  尝试={[a.get('tier') for a in r.get('attempts', [])]}")
    n_succ = sum(1 for r in recs if r.get("outcome") == "success")
    print(f"\n  拿到票 {n_succ}/{k}；分布 {got}")
    vip_n = got.get("vip", 0)
    print(f"  VIP 超发检查: {'OK（未超发）' if vip_n <= 1 else f'异常！发出 {vip_n} 张'}")
    fell_back = sum(1 for r in recs
                    if r.get("outcome") == "success" and r.get("tier") != "vip")
    print(f"  回退生效: {fell_back} 个 agent 在 VIP 抢不到后成功拿到了低档位")
    return recs


def experiment_risk(base, modes, trials):
    """同一批 agent，打开行为风控层后还能不能过。"""
    print(f"\n===== 实验C：行为风控对照（每模式 {trials} 轮，风控层已开启）=====")
    rows = []
    for mode in modes:
        blocked, ok, scores = 0, 0, []
        for i in range(trials):
            reset(base, 4.5, "vip:9,front:9,back:9")
            rec = run_agent(base, mode)
            first = (rec.get("attempts") or [{}])[0].get("result", "")
            if rec.get("outcome") == "success":
                ok += 1
            if "风控拦截" in first:
                blocked += 1
                m = re.search(r"评分(\d+)", first)
                if m:
                    scores.append(int(m.group(1)))
            print(f"  [{mode}] 第{i+1}/{trials}轮: {rec.get('outcome')}  {first[:70]}")
        rows.append({"mode": mode, "ok": ok, "blocked": blocked, "trials": trials,
                     "score": (sum(scores) / len(scores)) if scores else None})

    print("\n  模式         通过    被风控拦截   平均风控评分")
    print("  " + "-" * 50)
    for r in rows:
        sc = "-" if r["score"] is None else f"{r['score']:.0f}"
        print(f"  {r['mode']:<12} {r['ok']}/{r['trials']}     {r['blocked']}/{r['trials']}"
              f"          {sc:>5}")
    print("\n  注：越快的 agent 越容易被拦。性能优化在有风控的环境里是负收益。")
    return rows


def boot(port, inventory, risk=False):
    cmd = [sys.executable, SERVER, "--port", str(port), "--open-in", "9999",
           "--inventory", inventory, "--pay-timeout", "30"]
    if risk:
        cmd.append("--risk-control")
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8902)
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--modes", default="dom,screencast,vision,vision-naive,human")
    ap.add_argument("--inventory", default="vip:2,front:5,back:20")
    ap.add_argument("--open-in", type=float, default=4.5)
    ap.add_argument("--contend", type=int, default=3, help="实验B 的并发 agent 数，0=跳过")
    ap.add_argument("--risk-trials", type=int, default=2,
                    help="实验C 每模式轮数，0=跳过风控实验")
    args = ap.parse_args()

    base = f"http://127.0.0.1:{args.port}"
    srv = boot(args.port, args.inventory)
    risk_port = args.port + 1
    risk_srv = None
    try:
        if not wait_up(base):
            print("靶场启动失败"); return 1
        print(f"靶场已启动 {base}")
        modes = [m.strip() for m in args.modes.split(",") if m.strip()]
        experiment_modes(base, modes, args.trials, args.inventory, args.open_in)
        if args.contend > 0:
            experiment_contention(base, args.contend, "vision", args.open_in + 1.5)
        if args.risk_trials > 0:
            risk_srv = boot(risk_port, "vip:9,front:9,back:9", risk=True)
            risk_base = f"http://127.0.0.1:{risk_port}"
            if wait_up(risk_base):
                experiment_risk(risk_base, modes, args.risk_trials)
        print("\n完成。以上全部在本地靶场产生，未接触任何真实平台。")
        return 0
    finally:
        for p in (srv, risk_srv):
            if p is None:
                continue
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    sys.exit(main())
