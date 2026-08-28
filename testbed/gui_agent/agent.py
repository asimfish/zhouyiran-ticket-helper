#!/usr/bin/env python3
"""GUI agent —— 在本地 mock 抢购靶场上跑「感知→决策→点击」闭环，用于量化能力。

只打本地靶场（默认 127.0.0.1:8899），不连任何真实平台。

三种模式，动作路径完全相同（都用 page.mouse 点像素坐标），只有**感知层**不同，
这样测出来的差值就是感知开销本身：
  vision —— 截图 → PIL/numpy 像素识别 → 定位按钮中心 → 点击（真正的 GUI agent 回路）
  dom    —— 直接查 DOM 拿坐标（延迟下界，用作理论上限参照）
  human  —— vision 回路 + 人类反应时间惩罚 + 较慢拖拽（准备充分的真人基线）

票档优先级回退：按 --tiers 顺序尝试，某档售罄/失败就退回列表试下一档。

用法：
  python3 agent.py --mode vision --tiers vip,front,back
  python3 agent.py --mode human --reaction-ms 250 --json
"""

import argparse
import base64
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
TESTBED = os.path.dirname(HERE)
if TESTBED not in sys.path:
    sys.path.insert(0, TESTBED)

from gui_agent.coords import BrowserGuard  # noqa: E402
from mock_ticketing.demo_profile import validate_mock_origin  # noqa: E402

TIER_COLORS = {"vip": "#dc2626", "front": "#2563eb", "back": "#16a34a"}
DISABLED_COLOR = "#9ca3af"     # 未开售 / 已售罄
HANDLE_COLOR = "#334155"       # 滑块把手（未解锁）
CONFIRM_READY = "#7c3aed"      # 「确认下单」激活后
SLIDER_DRAG_PX = 360           # 拖满（服务端要求 >=340，上限 352）
# 点选式验证码用的六种色块
PICK_COLORS = ["#f97316", "#06b6d4", "#ec4899", "#84cc16", "#eab308", "#14b8a6"]
SWATCH_BAND = (48, 104)        # 顶部「目标顺序」小色块所在的纵向区间
SQUARE_BAND = (108, 290)       # 下方大色块所在的纵向区间


def find_color_centroid_in(img, hex_color, band, tol=14, min_px=300):
    """只在指定纵向区间里找色块中心 —— 用来区分同色的「小样本」和「大色块」。"""
    y0, y1 = max(0, band[0]), min(img.shape[0], band[1])
    if y1 <= y0:
        return None
    sub = img[y0:y1]
    hit = find_color_centroid(sub, hex_color, tol=tol, min_px=min_px)
    return None if hit is None else (hit[0], hit[1] + y0)


def hex2rgb(h):
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.int16)


def find_color_centroid(img, hex_color, tol=14, min_px=300):
    """在 RGB 图里找某个纯色块的中心点。返回 (cx, cy) 或 None。"""
    target = hex2rgb(hex_color)
    mask = (np.abs(img.astype(np.int16) - target) <= tol).all(axis=2)
    n = int(mask.sum())
    if n < min_px:
        return None
    ys, xs = np.nonzero(mask)
    return float(xs.mean()), float(ys.mean())


def find_color_bands(img, hex_colors, tol=14, min_row_px=100):
    """找出若干候选颜色构成的横向色块带，按从上到下返回。

    标定阶段用：未开售时按钮是灰的，开售后是各档位色，所以要把两类颜色并起来找。
    """
    arr = img.astype(np.int16)
    mask = np.zeros(img.shape[:2], dtype=bool)
    for h in hex_colors:
        mask |= (np.abs(arr - hex2rgb(h)) <= tol).all(axis=2)
    rows = mask.sum(axis=1) >= min_row_px
    bands, y, H = [], 0, len(rows)
    while y < H:
        if not rows[y]:
            y += 1
            continue
        y0 = y
        while y < H and rows[y]:
            y += 1
        y1 = y - 1
        xs = np.nonzero(mask[y0:y1 + 1])[1]
        bands.append({"top": int(y0), "bottom": int(y1),
                      "cy": (y0 + y1) / 2.0, "cx": float(xs.mean()),
                      "left": int(xs.min())})
    return bands


def click_and_navigate(page, x, y, timeout=10000):
    """点击一个会跳转的元素，并等导航真正完成。

    必须用 expect_navigation 包住点击：否则点击后紧接着 evaluate 会和导航赛跑，
    报 "Execution context was destroyed"。感知越快越容易撞上（dom 模式必现）。
    """
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
            page.mouse.click(x, y)
        return True
    except Exception:
        return False


def safe_eval(page, expr, default=None, arg=None):
    """容忍导航期间的 evaluate 失败，重试一次。"""
    for _ in range(2):
        try:
            return page.evaluate(expr, arg) if arg is not None else page.evaluate(expr)
        except Exception:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=3000)
            except Exception:
                pass
    return default


class Perception:
    """感知层。分别累计「截图 IPC 开销」和「图像处理 CPU 开销」，便于定位瓶颈。"""

    def __init__(self, page, mode):
        self.page = page
        self.mode = mode
        self.shot_ms = 0.0
        self.cpu_ms = 0.0
        self.frames = 0
        self.layout = None   # 标定结果：{tier: {'cx','cy'}}
        self.probe = None    # 探测窄条 clip
        self.cast = None     # CDP screencast 会话
        self._latest = None  # 最近一帧（screencast 推来的）
        self._cast_frames = 0
        self._last_frame_t = 0.0
        self._stale_fallbacks = 0

    @property
    def cost_ms(self):
        return self.shot_ms + self.cpu_ms

    def _grab(self, clip=None):
        t0 = time.perf_counter()
        raw = self.page.screenshot(clip=clip) if clip else self.page.screenshot()
        t1 = time.perf_counter()
        img = np.array(Image.open(io.BytesIO(raw)).convert("RGB"))
        t2 = time.perf_counter()
        self.shot_ms += (t1 - t0) * 1000
        self.cpu_ms += (t2 - t1) * 1000
        self.frames += 1
        return img

    def calibrate(self):
        """开售前做一次全屏标定，记住按钮**位置**，之后只探测窄条。

        这是把 19.78ms/帧 压下来的关键：整屏 PNG 编解码 + 全图三色匹配的开销，
        绝大部分是重复劳动 —— 按钮位置在一次页面停留内不会动。

        注意标定的是「有几个按钮、分别在哪」，**不贴票档标签**。
        早先版本按「从上到下 = vip/front/back」贴标签，靶场一开 UI 随机化
        （纵向顺序被打乱）就会认错档位、买到不想要的票。档位身份只能等按钮
        亮起来之后按**颜色**判定。
        """
        img = self._grab()
        bands = find_color_bands(img, [DISABLED_COLOR] + list(TIER_COLORS.values()))
        if len(bands) < len(TIER_COLORS):
            return False
        bands = sorted(bands, key=lambda b: b["cy"])[:len(TIER_COLORS)]
        # cx/cy = 点击目标（质心）；sx = 取样点，必须避开按钮中央的居中标签文字，
        # 否则取到的是白色字形像素而不是按钮底色，会漏检开售。
        self.layout = [{"cx": b["cx"], "cy": b["cy"], "sx": b["left"] + 10}
                       for b in bands]
        y0 = int(min(b["top"] for b in bands)) - 1
        y1 = int(max(b["bottom"] for b in bands)) + 1
        sx = int(min(b["left"] for b in bands)) + 10
        self.probe = {"x": sx - 4, "y": y0, "width": 8, "height": y1 - y0}
        return True

    @staticmethod
    def _match_tier(px, tol):
        for k, c in TIER_COLORS.items():
            if bool((np.abs(px - hex2rgb(c)) <= tol).all()):
                return k
        return None

    def _tiers_dom(self):
        """靠**计算出来的背景色**认按钮，而不是靠 id / data 属性。

        靶场开了 UI 随机化后 id、class、属性名每次加载都变，写死选择器必然失效。
        改成扫所有 <a> 读 computed background —— 仍然是纯 DOM（不截图），
        但对选择器混淆免疫。
        """
        t0 = time.perf_counter()
        out = self.page.evaluate("""(colors) => {
            const toHex = (s) => {
                const m = (s||'').match(/\\d+/g);
                if (!m || m.length < 3) return '';
                return '#' + m.slice(0,3).map(x =>
                    (+x).toString(16).padStart(2,'0')).join('');
            };
            const out = {};
            for (const a of document.querySelectorAll('a')) {
                const bg = toHex(getComputedStyle(a).backgroundColor);
                for (const k in colors) {
                    if (bg === colors[k].toLowerCase()) {
                        const r = a.getBoundingClientRect();
                        if (r.width < 40 || r.height < 20) continue;
                        out[k] = {buyable: true,
                                  x: r.x + r.width/2, y: r.y + r.height/2};
                    }
                }
            }
            return out;
        }""", TIER_COLORS)
        self.cpu_ms += (time.perf_counter() - t0) * 1000
        self.frames += 1
        return {k: out.get(k, {"buyable": False}) for k in TIER_COLORS}

    def _tiers_full(self):
        """朴素实现：整屏截图 + 全图逐色匹配。留作优化前的对照。"""
        img = self._grab()
        out = {}
        for k, c in TIER_COLORS.items():
            hit = find_color_centroid(img, c, min_px=2000)
            out[k] = ({"buyable": True, "x": hit[0], "y": hit[1]} if hit
                      else {"buyable": False})
        return out

    def _tiers_probe(self):
        """优化实现：只截一条覆盖三个按钮的窄条，按标定好的行号取色判定。"""
        if self.layout is None and not self.calibrate():
            return {}
        img = self._grab(self.probe)
        h = img.shape[0]
        out = {k: {"buyable": False} for k in TIER_COLORS}
        for pos in self.layout:
            row = int(round(pos["cy"] - self.probe["y"]))
            row = max(0, min(h - 1, row))
            px = img[row, img.shape[1] // 2].astype(np.int16)
            k = self._match_tier(px, 14)
            if k:
                out[k] = {"buyable": True, "x": pos["cx"], "y": pos["cy"]}
        return out

    def start_screencast(self, width=900, height=460):
        """改用 CDP screencast：浏览器在画面变化时主动推帧，取消每帧的请求-响应往返。

        瓶颈实测不在像素量而在 IPC 往返（截图 17ms / 图像处理 0.8ms），
        所以继续压像素没用，必须换掉「每帧问一次」这个模式。
        """
        self.cast = self.page.context.new_cdp_session(self.page)
        self._latest = None
        self._cast_frames = 0

        def on_frame(params):
            t0 = time.perf_counter()
            try:
                img = np.array(Image.open(
                    io.BytesIO(base64.b64decode(params["data"]))).convert("RGB"))
                self._latest = img
                self._cast_frames += 1
                self._last_frame_t = time.time()
                self.cpu_ms += (time.perf_counter() - t0) * 1000
            except Exception:
                pass
            try:
                self.cast.send("Page.screencastFrameAck",
                               {"sessionId": params["sessionId"]})
            except Exception:
                pass

        self.cast.on("Page.screencastFrame", on_frame)
        self.cast.send("Page.startScreencast", {
            "format": "jpeg", "quality": 60, "everyNthFrame": 1,
            "maxWidth": width, "maxHeight": height})

    def frame(self):
        """拿一整帧（用于判断验证码类型、解点选题）。

        screencast 模式优先用推来的帧，但只要帧陈旧就退回直接截图 ——
        导航之后旧帧还在，用它会点到上一页的坐标上。
        """
        if self.mode == "screencast":
            self.page.wait_for_timeout(1)
            if (self._latest is not None
                    and (time.time() - self._last_frame_t) <= 0.25):
                self.frames += 1
                return self._latest
        t0 = time.perf_counter()
        img = self._grab()
        self.shot_ms += (time.perf_counter() - t0) * 1000
        self.frames += 1
        return img

    def invalidate(self):
        """丢弃标定结果。靶场开了 UI 随机化后，每次回到列表页坐标都变了。"""
        self.layout = None
        self.probe = None

    def on_navigate(self):
        """导航后必须清掉缓存帧并重启推流。

        否则 screencast 在跨文档导航后会停推，_latest 停留在上一页的旧帧，
        agent 就会在旧画面里找元素、点到错误坐标 —— 「陈旧感知」类 bug。
        """
        if self.mode != "screencast" or self.cast is None:
            return
        self._latest = None
        try:
            self.cast.send("Page.startScreencast", {
                "format": "jpeg", "quality": 60, "everyNthFrame": 1,
                "maxWidth": 900, "maxHeight": 460})
        except Exception:
            pass

    def _classify(self, img):
        h = img.shape[0]
        out = {k: {"buyable": False} for k in TIER_COLORS}
        for pos in self.layout:
            row = max(0, min(h - 1, int(round(pos["cy"]))))
            col = max(0, min(img.shape[1] - 1, int(round(pos["sx"]))))
            px = img[row, col].astype(np.int16)
            # 定点取样（非质心），且已避开标签文字，容差可略放宽以吸收 JPEG 损失
            k = self._match_tier(px, 30)
            if k:
                out[k] = {"buyable": True, "x": pos["cx"], "y": pos["cy"]}
        return out

    def _tiers_screencast(self):
        if self.layout is None and not self.calibrate():
            return {}
        # 让 playwright 的事件循环有机会把推来的帧派发进来
        t0 = time.perf_counter()
        self.page.wait_for_timeout(1)
        self.shot_ms += (time.perf_counter() - t0) * 1000
        self.frames += 1
        # 看门狗：screencast 只在画面变化时推帧，且每帧必须 ack，
        # 一旦 ack 掉了 Chrome 会永久停推，_latest 就冻在旧画面上。
        # 帧陈旧就当场回退到直接截图，用一点延迟换取正确性下限。
        if self._latest is None or (time.time() - self._last_frame_t) > 0.25:
            self._stale_fallbacks += 1
            return self._tiers_probe()
        return self._classify(self._latest)

    def tiers(self):
        """返回 {tier: {'buyable':bool,'x':float,'y':float}}"""
        if self.mode == "dom":
            return self._tiers_dom()
        if self.mode == "vision-naive":
            return self._tiers_full()
        if self.mode == "screencast":
            return self._tiers_screencast()
        return self._tiers_probe()

    def locate(self, hex_color, dom_selector, min_px=300):
        """定位单个元素中心。返回 (x, y) 或 None。"""
        if self.mode == "dom":
            t0 = time.perf_counter()
            r = self.page.evaluate("""(sel) => {
                const el = document.querySelector(sel);
                if (!el) return null;
                const b = el.getBoundingClientRect();
                return {x: b.x + b.width/2, y: b.y + b.height/2};
            }""", dom_selector)
            self.cpu_ms += (time.perf_counter() - t0) * 1000
            self.frames += 1
            return (r["x"], r["y"]) if r else None
        if self.mode == "screencast":
            t0 = time.perf_counter()
            self.page.wait_for_timeout(1)
            self.shot_ms += (time.perf_counter() - t0) * 1000
            self.frames += 1
            if self._latest is None:
                return None
            # 容差必须收紧：质心法下放宽容差会把页面上其他同色调像素纳入，
            # 把质心拉到目标元素之外（实测 tol=40 时偏出滑块 33px，点击落空）。
            return find_color_centroid(self._latest, hex_color, tol=14, min_px=min_px)
        img = self._grab()
        return find_color_centroid(img, hex_color, min_px=min_px)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "legacy local agent 禁止重定向",
            headers,
            fp,
        )


def _direct_opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )


def sync_clock(base):
    """跟靶场服务端对表，拿 offset = 服务端 - 本地（秒）。"""
    offs = []
    opener = _direct_opener()
    for _ in range(5):
        t0 = time.time()
        with opener.open(base + "/api/time", timeout=5) as r:
            t1 = time.time()
            srv = json.loads(r.read().decode())["t"] / 1000.0
        offs.append(srv - (t0 + (t1 - t0) / 2))
    offs.sort()
    return offs[len(offs) // 2]


def server_state(base):
    with _direct_opener().open(base + "/api/state", timeout=5) as r:
        return json.loads(r.read().decode())


def page_kind(per, page, timeout_s=8.0):
    """判断当前落在哪种页面：slider / pick / result / queue。

    靶场开了排队后，点「购买」会先进候场页，等排到了才自动跳到验证码页；
    验证码类型也是随机的。所以动作序列不能写死，必须先看清楚现在在哪儿。
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if safe_eval(page, "() => !!document.querySelector('#result')", False):
            return "result"
        if per.mode == "dom":
            k = safe_eval(page, """() => document.querySelector('#handle') ? 'slider'
                : (document.querySelector('.sq') ? 'pick'
                : (document.querySelector('#qinfo') ? 'queue' : ''))""", "")
            if k in ("slider", "pick"):
                return k
        else:
            img = per.frame()
            if find_color_centroid(img, HANDLE_COLOR, min_px=800):
                return "slider"
            if sum(1 for c in PICK_COLORS
                   if find_color_centroid_in(img, c, SQUARE_BAND, min_px=2000)) >= 3:
                return "pick"
        page.wait_for_timeout(40)
    return None


def wait_for(fn, timeout_s=6.0, gap_ms=0):
    """按**墙钟**等一个条件成立。

    早先这些重试循环是按次数计的（固定 80 次）。这在感知速度差 20 倍的模式之间
    会变成完全不同的真实超时：dom 模式 80 次只有 ~64ms，靶场一加 60ms 网络延迟
    就等不到按钮激活，直接判失败。超时必须按时间算，不能按次数算。
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = fn()
        if r:
            return r
        if gap_ms:
            time.sleep(gap_ms / 1000.0)
    return None


def solve_slider(per, page, slow):
    handle = wait_for(lambda: per.locate(HANDLE_COLOR, "#handle", min_px=800))
    if not handle:
        return False

    hx, hy = handle
    page.mouse.move(hx, hy)
    page.mouse.down()
    steps = 25 if slow else 10
    for i in range(1, steps + 1):
        # human 基线要有纵向抖动和不匀速——真人本来就这样。
        # 注意：这是在提高「人类基线」的保真度，不是给 agent 做隐身。
        jy = random.uniform(-2.0, 2.0) if slow else 0.0
        page.mouse.move(hx + SLIDER_DRAG_PX * i / steps, hy + jy)
        if slow:
            time.sleep(max(0.004, random.gauss(0.016, 0.007)))
    page.mouse.up()

    btn = wait_for(lambda: per.locate(CONFIRM_READY, '#confirm[data-ready="1"]',
                                      min_px=1000))
    return click_and_navigate(page, btn[0], btn[1]) if btn else False


def solve_pick(per, page, slow):
    """点选题：读顶部三个小色块定顺序，再按序点下方对应的大色块。"""
    def read_order():
        if per.mode == "dom":
            order = safe_eval(page, """() => {
                const toHex = (s) => {
                    const m=(s||'').match(/\\d+/g); if(!m||m.length<3) return '';
                    return '#'+m.slice(0,3).map(x=>(+x).toString(16)
                        .padStart(2,'0')).join('');
                };
                const sw=[...document.querySelectorAll('.sw')]
                    .sort((a,b)=>a.getBoundingClientRect().x-b.getBoundingClientRect().x);
                return sw.map(e=>toHex(getComputedStyle(e).backgroundColor));
            }""", None)
        else:
            img = per.frame()
            found = []
            for c in PICK_COLORS:
                hit = find_color_centroid_in(img, c, SWATCH_BAND, min_px=400)
                if hit:
                    found.append((hit[0], c))
            order = [c for _, c in sorted(found)] if len(found) == 3 else None
        return order if (order and len(order) == 3) else None

    order = wait_for(read_order, timeout_s=6.0, gap_ms=20)
    if not order:
        return False

    def locate_square(c):
        if per.mode == "dom":
            r = safe_eval(page, """(c) => {
                const el=[...document.querySelectorAll('.sq')]
                    .find(e=>e.dataset.c===c);
                if(!el) return null;
                const b=el.getBoundingClientRect();
                return {x:b.x+b.width/2, y:b.y+b.height/2};
            }""", None, c)
            return (r["x"], r["y"]) if r else None
        return find_color_centroid_in(per.frame(), c, SQUARE_BAND, min_px=2000)

    for c in order:
        pos = wait_for(lambda: locate_square(c), timeout_s=4.0, gap_ms=20)
        if not pos:
            return False
        dx = dy = 0.0
        if slow:
            dx, dy = random.uniform(-14, 14), random.uniform(-14, 14)
            time.sleep(max(0.05, random.gauss(0.42, 0.16)))  # 真人看图找色块要时间
        page.mouse.click(pos[0] + dx, pos[1] + dy)

    btn = wait_for(lambda: per.locate(CONFIRM_READY, '#confirm[data-ready="1"]',
                                      min_px=1000), gap_ms=10)
    return click_and_navigate(page, btn[0], btn[1]) if btn else False


def solve_challenge(per, page, slow):
    """先判断验证码类型再解。返回 (ok, 类型, 耗时ms)。"""
    t0 = time.perf_counter()
    per.on_navigate()
    kind = page_kind(per, page)
    if kind in (None, "result", "queue"):
        return False, kind or "unknown", (time.perf_counter() - t0) * 1000
    ok = solve_slider(per, page, slow) if kind == "slider" else solve_pick(per, page, slow)
    per.on_navigate()
    return ok, kind, (time.perf_counter() - t0) * 1000


def read_outcome(page):
    """读结果页（这是**测量**，不算感知层，所以直接读 DOM 取权威值）。"""
    try:
        page.wait_for_selector("#result", timeout=5000)
    except Exception:
        return {"status": "?", "text": "", "order": "", "server_latency_ms": None}
    info = page.evaluate("""() => {
        const r = document.querySelector('#result');
        const l = document.querySelector('#latency');
        return {status: r.dataset.status, text: r.textContent,
                order: r.dataset.order || '', latency: l ? l.textContent : ''};
    }""")
    m = re.search(r"([\d.]+)\s*ms", info.get("latency") or "")
    return {"status": info["status"], "text": info["text"], "order": info["order"],
            "server_latency_ms": float(m.group(1)) if m else None}


def run(args):
    base = validate_mock_origin(args.base.rstrip("/"))
    priority = [t.strip() for t in args.tiers.split(",") if t.strip()]
    slow = args.mode == "human"
    reaction = (args.reaction_ms / 1000.0) if args.mode == "human" else 0.0

    offset = sync_clock(base)
    st = server_state(base)
    open_at_local = st["sale_open_at"] - offset

    rec = {"mode": args.mode, "priority": priority, "stages_ms": {}}

    with BrowserGuard(base) as network_guard, sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not args.headed,
            args=[
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--proxy-bypass-list=<-loopback>",
                "--disable-background-networking",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ],
        )
        context = browser.new_context(
            viewport={"width": 900, "height": 460},
            device_scale_factor=1,
            proxy={"server": network_guard.proxy_url, "bypass": ""},
            service_workers="block",
            accept_downloads=False,
        )
        page = context.new_page()
        network_guard.install(context, page)
        page.goto(base + "/")
        network_guard.check()
        per = Perception(page, args.mode)

        # ── 开售前预热：先标定按钮位置，别把这笔开销算进检测延迟 ──────
        t_cal = time.perf_counter()
        calibrated = (per.calibrate()
                      if args.mode in ("vision", "human", "screencast") else True)
        if args.mode == "screencast" and calibrated:
            per.start_screencast()
        rec["stages_ms"]["calibrate"] = round((time.perf_counter() - t_cal) * 1000, 1)
        rec["calibrated"] = calibrated
        per.shot_ms = per.cpu_ms = 0.0
        per.frames = 0  # 预热不计入感知统计

        # ── 等开售：一直感知，直到目标档位变成可点 ──────────────────
        # 先粗等到 T-0.4s，再进入高频感知（避免几十秒的无用截图）
        while time.time() < open_at_local - 0.4:
            time.sleep(0.02)

        t_detect0 = time.perf_counter()
        seen = None
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            tiers = per.tiers()
            hit = next((k for k in priority if tiers.get(k, {}).get("buyable")), None)
            if hit:
                seen = (hit, tiers)
                break
        detect_ms = (time.perf_counter() - t_detect0) * 1000
        rec["stages_ms"]["detect"] = round(detect_ms, 1)
        rec["detect_after_open_ms"] = round((time.time() - open_at_local) * 1000, 1)

        if not seen:
            rec.update(outcome="fail", reason="未在超时内检测到可购买票档")
            network_guard.check()
            browser.close()
            return rec

        # ── 按优先级尝试，失败就回退下一档 ──────────────────────────
        attempts = []
        for tier in priority:
            tiers = per.tiers()
            info = tiers.get(tier, {})
            if not info.get("buyable"):
                attempts.append({"tier": tier, "result": "不可购买(未开售/售罄)"})
                continue

            if reaction:
                time.sleep(reaction)  # 人类反应时间
            t_click = time.perf_counter()
            navigated = click_and_navigate(page, info["x"], info["y"])
            per.on_navigate()
            rec["stages_ms"]["click_tier"] = round((time.perf_counter() - t_click) * 1000, 1)
            if not navigated:
                attempts.append({"tier": tier, "result": "点击未触发跳转"})
                page.goto(base + "/")
                per.on_navigate()
                continue

            # 可能直接被服务端拦下（售罄/未开售）
            if safe_eval(page, "() => !!document.querySelector('#result')", False):
                out = read_outcome(page)
                attempts.append({"tier": tier, "result": out["text"]})
                page.goto(base + "/")
                per.on_navigate()
                per.invalidate()
                continue

            if reaction:
                time.sleep(reaction)
            ok, kind, ch_ms = solve_challenge(per, page, slow)
            rec["stages_ms"]["challenge"] = round(ch_ms, 1)
            rec.setdefault("captchas", []).append(kind)
            if not ok:
                if kind == "result":
                    out = read_outcome(page)
                    attempts.append({"tier": tier, "result": out["text"]})
                else:
                    attempts.append({"tier": tier, "result": f"验证码({kind})未通过"})
                page.goto(base + "/")
                per.on_navigate()
                per.invalidate()
                continue

            page.wait_for_load_state("domcontentloaded")
            out = read_outcome(page)
            attempts.append({"tier": tier, "result": out["text"]})
            if out["status"] == "success":
                rec.update(outcome="success", tier=tier, order=out["order"],
                           server_latency_ms=out["server_latency_ms"])
                # 付款，完成整条链路
                pay = page.query_selector("#pay")
                if pay:
                    try:
                        with page.expect_navigation(wait_until="domcontentloaded",
                                                    timeout=10000):
                            pay.click()
                    except Exception:
                        pass
                    rec["paid"] = read_outcome(page)["status"] == "success"
                break
            page.goto(base + "/")
            per.on_navigate()
            per.invalidate()
        else:
            rec.update(outcome="fail", reason="所有票档均未拿到")

        # 靶场若开了设备指纹层，把服务端对本浏览器的判定读回来
        rec["fingerprint"] = safe_eval(page, """async () => {
            try {
                const r = await fetch('/api/fpcheck', {cache:'no-store'});
                return await r.json();
            } catch (e) { return null; }
        }""", None)

        rec["attempts"] = attempts
        n = max(1, per.frames)
        rec["perception"] = {
            "frames": per.frames,
            "total_ms": round(per.cost_ms, 1),
            "per_frame_ms": round(per.cost_ms / n, 2),
            "shot_per_frame_ms": round(per.shot_ms / n, 2),
            "cpu_per_frame_ms": round(per.cpu_ms / n, 2),
            "cast_frames": per._cast_frames,
            "stale_fallbacks": per._stale_fallbacks,
        }
        network_guard.check()
        browser.close()
    return rec


def main():
    ap = argparse.ArgumentParser(description="GUI agent（只打本地 mock 靶场）")
    ap.add_argument("--base", default="http://127.0.0.1:8899")
    ap.add_argument("--mode",
                    choices=["vision", "vision-naive", "screencast", "dom", "human"],
                    default="vision")
    ap.add_argument("--tiers", default="vip,front,back", help="票档优先级顺序")
    ap.add_argument("--reaction-ms", type=float, default=250,
                    help="human 模式的人类反应时间")
    ap.add_argument("--timeout", type=float, default=20)
    ap.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    ap.add_argument("--json", action="store_true", help="只输出一行 JSON")
    args = ap.parse_args()

    rec = run(args)
    if args.json:
        print(json.dumps(rec, ensure_ascii=False))
        return 0

    print(f"\n模式 {rec['mode']}  优先级 {'>'.join(rec['priority'])}")
    print(f"结果: {rec.get('outcome')}", end="")
    if rec.get("outcome") == "success":
        print(f"  拿到 {rec['tier']}  订单 {rec['order']}  已付款={rec.get('paid')}")
        print(f"服务端权威延迟: {rec.get('server_latency_ms')} ms")
    else:
        print(f"  原因: {rec.get('reason')}")
    print(f"检测到开售用时: {rec['stages_ms'].get('detect')} ms "
          f"(开售后 {rec.get('detect_after_open_ms')} ms 才发现)")
    print(f"各阶段(ms): {rec['stages_ms']}")
    if "perception" in rec:
        pc = rec["perception"]
        print(f"感知开销: {pc['frames']} 帧, 共 {pc['total_ms']} ms, "
              f"单帧 {pc['per_frame_ms']} ms "
              f"(截图IPC {pc['shot_per_frame_ms']} + 图像处理 {pc['cpu_per_frame_ms']})")
    print(f"尝试记录: {rec.get('attempts')}")
    return 0 if rec.get("outcome") == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
