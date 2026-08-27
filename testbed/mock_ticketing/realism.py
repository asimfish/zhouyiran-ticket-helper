#!/usr/bin/env python3
"""仿真层 —— 把「干净的本地靶场」补成接近真实抢购环境的样子。

原靶场跑在 localhost、0ms 延迟、4 个 agent 抢 13 张票、UI 坐标固定、只有一层
轨迹风控。这些偏差会系统性地高估 agent 的能力，本模块补上七层现实约束：

  1. 网络仿真   —— RTT + 抖动 + 丢包
  2. 虚拟人群   —— 上千个按到达分布消耗库存的竞争者（把「延迟」变成「成功率」）
  3. 设备指纹   —— webdriver / UA / WebGL / 插件等被动特征
  4. 排队       —— 令牌 + 限速放行，绝对延迟变相对排名
  5. UI 随机化  —— 位置随机 + 选择器混淆，破坏一次性标定
  6. 实名限购   —— 一人一证一票
  7. 多种验证码 —— 滑块 / 点选，动作序列不能写死

每一层都可单独开关，便于测出「哪一层才是真正的决定项」。
"""

import math
import random
import threading
import time
import uuid

# ---------------------------------------------------------------- 1. 网络仿真


class Network:
    """给每个响应加上 RTT、抖动和丢包。

    真实抢票时你和服务器之间有几十到上百毫秒的 RTT，且开售瞬间因为拥塞
    抖动会显著放大。localhost 的 0ms 会让 agent 的延迟优势被严重高估。
    """

    def __init__(self, delay_ms=0.0, jitter_ms=0.0, loss=0.0, surge_ms=0.0,
                 surge_window=3.0):
        self.delay_ms = delay_ms
        self.jitter_ms = jitter_ms
        self.loss = loss
        self.surge_ms = surge_ms          # 开售后一段时间内的额外拥塞延迟
        self.surge_window = surge_window

    @property
    def on(self):
        return self.delay_ms > 0 or self.jitter_ms > 0 or self.loss > 0

    def sleep(self, seconds_since_open=None):
        """返回本次实际注入的延迟毫秒数；若判定丢包返回 None。"""
        if not self.on:
            return 0.0
        if self.loss > 0 and random.random() < self.loss:
            return None
        d = self.delay_ms
        if (self.surge_ms > 0 and seconds_since_open is not None
                and 0 <= seconds_since_open <= self.surge_window):
            # 开售瞬间拥塞：越靠近开售时刻额外延迟越大
            k = 1.0 - (seconds_since_open / self.surge_window)
            d += self.surge_ms * k
        if self.jitter_ms > 0:
            d += random.gauss(0, self.jitter_ms)
        d = max(0.0, d)
        time.sleep(d / 1000.0)
        return d


# ---------------------------------------------------------------- 2. 虚拟人群


class Crowd:
    """按到达时间分布消耗库存的虚拟竞争者。

    这是原靶场最大的失真：4 个 agent 抢 13 张票，人人成功，延迟差根本没被检验。
    真实场景是上万人抢几百张，票在几秒内清零 —— 只有这样，「快 1 秒」才会
    转化成成败差异。

    到达分布用两段对数正态混合：
      · 少数「准备充分」的人（免密开好、停在下单页、卡秒）—— 中位数几百毫秒
      · 多数普通用户 —— 中位数几秒，长尾
    """

    def __init__(self, size, prepared_frac=0.15,
                 prepared_median_ms=600, prepared_sigma=0.45,
                 normal_median_ms=2800, normal_sigma=0.8,
                 prefer=("vip", "front", "back"), seed=None):
        self.size = size
        self.prefer = list(prefer)
        rng = random.Random(seed)
        self.arrivals = []
        for _ in range(size):
            if rng.random() < prepared_frac:
                mu, sg = math.log(prepared_median_ms), prepared_sigma
            else:
                mu, sg = math.log(normal_median_ms), normal_sigma
            self.arrivals.append(rng.lognormvariate(mu, sg) / 1000.0)
        self.arrivals.sort()
        self._thread = None
        self._stop = threading.Event()
        self.consumed = 0

    def describe(self):
        a = self.arrivals
        if not a:
            return "（无）"
        def pct(p):
            return a[min(len(a) - 1, int(len(a) * p))]
        return (f"{self.size} 人；到达时刻 p10={pct(.1)*1000:.0f}ms "
                f"p50={pct(.5)*1000:.0f}ms p90={pct(.9)*1000:.0f}ms")

    def arrivals_before(self, seconds):
        """开售后 t 秒内累计到达人数 —— 用于解析地估算排名。"""
        lo, hi = 0, len(self.arrivals)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.arrivals[mid] < seconds:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def start(self, state):
        """开一个线程，按到达时刻依次替虚拟用户占库存。"""
        self._stop.clear()
        self.consumed = 0

        def loop():
            open_at = state.sale_open_at
            for t in self.arrivals:
                if self._stop.is_set():
                    return
                wait = open_at + t - time.time()
                if wait > 0:
                    if self._stop.wait(wait):
                        return
                if state.crowd_buy(self.prefer):
                    self.consumed += 1

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        # 必须 join：否则 reset 时旧线程还活着，_stop 一被清空它会继续跑，
        # 变成两拨人群同时消耗库存。
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        self._thread = None


# ---------------------------------------------------------------- 3. 设备指纹

def score_pick(b):
    """给一次「点选式验证码」打机器味分。

    真人点色块：间隔不匀、不会点在正中心、总耗时上千毫秒。
    脚本：间隔均匀、每次都精确命中质心、几百毫秒完成。
    """
    s, why = 0, []
    if b.get("duration_ms", 9999) < 400:
        s += 40; why.append("点选总耗时过短")
    if b.get("gap_cv", 1.0) < 0.08:
        s += 25; why.append("点击间隔近乎恒定")
    if b.get("max_offset_px", 99) <= 2:
        s += 25; why.append("每次都精确命中色块中心")
    if b.get("n_clicks", 99) <= 3:
        s += 10; why.append("零试错(一次点对)")
    return s, why


FP_THRESHOLD = 50


def score_fingerprint(fp):
    """给设备指纹打「自动化工具」分。

    这些都是**被动**特征：不需要用户做任何动作，页面一加载就能采到。
    也就是说，它在 agent 还没来得及「表现得像人」之前就已经判完了。
    """
    s, why = 0, []
    if fp.get("webdriver") is True:
        s += 50; why.append("navigator.webdriver=true")
    ua = (fp.get("ua") or "")
    if "Headless" in ua:
        s += 40; why.append("UA 含 HeadlessChrome")
    if fp.get("plugins", 1) == 0:
        s += 20; why.append("插件列表为空")
    gl = (fp.get("webgl") or "")
    if any(k in gl for k in ("SwiftShader", "llvmpipe", "Mesa OffScreen")):
        s += 25; why.append(f"WebGL 渲染器={gl[:28]}(软件渲染)")
    if fp.get("languages", 1) == 0:
        s += 15; why.append("navigator.languages 为空")
    if not fp.get("has_chrome_obj", True):
        s += 15; why.append("缺少 window.chrome")
    if fp.get("hardware_concurrency", 8) in (0, 1):
        s += 10; why.append("CPU 核心数异常")
    if fp.get("touch_support") is False and "Mobile" in ua:
        s += 10; why.append("移动端 UA 但无触摸支持")
    return s, why


FP_JS = """
(async () => {
  let webgl = '';
  try {
    const c = document.createElement('canvas');
    const g = c.getContext('webgl') || c.getContext('experimental-webgl');
    const dbg = g && g.getExtension('WEBGL_debug_renderer_info');
    if (dbg) webgl = g.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || '';
  } catch (e) {}
  const fp = {
    webdriver: navigator.webdriver === true,
    ua: navigator.userAgent,
    plugins: (navigator.plugins && navigator.plugins.length) || 0,
    languages: (navigator.languages && navigator.languages.length) || 0,
    webgl: webgl,
    has_chrome_obj: !!window.chrome,
    hardware_concurrency: navigator.hardwareConcurrency || 0,
    touch_support: ('ontouchstart' in window) || navigator.maxTouchPoints > 0,
    screen: [screen.width, screen.height],
  };
  try {
    await fetch('/api/fp', {method:'POST',
      headers:{'Content-Type':'application/json'}, body: JSON.stringify(fp)});
  } catch (e) {}
})();
"""


# ---------------------------------------------------------------- 4. 排队


class Queue:
    """排队（候场）—— 真实平台在开售瞬间用它把洪峰摊平。

    关键效果：你的**绝对**延迟不再直接决定成败，决定成败的是你在队列里的
    **相对排名**，而队列按批次放行时，同一批内部的顺序是被打散的。
    """

    def __init__(self, rate=20.0, batch_ms=0.0):
        self.rate = rate              # 每秒放行多少人
        self.batch_ms = batch_ms      # >0 时，同一批到达者内部顺序随机打散
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            self.tickets = {}     # qid -> {"pos":int, "admit_at":float}
            self.counter = 0

    def enqueue(self, qid, now, open_at, ahead=0):
        """ahead: 虚拟人群造成的「前面已经有多少人」。"""
        with self.lock:
            self.counter += 1
            base = ahead + self.counter
            if self.batch_ms > 0:
                # 同批次内部打散：把批内位置替换成批区间里的随机位置
                elapsed_ms = max(0.0, (now - open_at)) * 1000.0
                batch = int(elapsed_ms // self.batch_ms)
                per_batch = max(1, int(self.rate * self.batch_ms / 1000.0))
                base = batch * per_batch + random.randint(1, per_batch)
            admit_at = open_at + base / self.rate
            self.tickets[qid] = {"pos": base, "admit_at": admit_at}
            return self.tickets[qid]

    def status(self, qid, now):
        with self.lock:
            t = self.tickets.get(qid)
            if not t:
                return None
            return {"pos": t["pos"], "admitted": now >= t["admit_at"],
                    "wait_s": max(0.0, t["admit_at"] - now)}


# ---------------------------------------------------------------- 5. UI 随机化


class Layout:
    """每次加载都换一套坐标和选择器名 —— 破坏「标定一次、之后复用」的假设。

    真实平台会做元素混淆、位置微调、A/B 分桶。agent 如果把坐标缓存下来，
    页面一刷新就点空。
    """

    def __init__(self, on=False, seed=None):
        self.on = on
        self._seed = seed

    def make(self):
        if not self.on:
            return {"order": ["vip", "front", "back"],
                    "tops": {"vip": 120, "front": 212, "back": 304},
                    "left": 40, "attr": "data-buyable", "idpfx": "tier-",
                    "width": 360, "height": 76}
        rng = random.Random(self._seed if self._seed is not None
                            else uuid.uuid4().int)
        order = ["vip", "front", "back"]
        rng.shuffle(order)
        left = rng.randint(24, 90)
        width = rng.randint(300, 380)
        height = rng.randint(64, 84)
        gap = rng.randint(12, 30)
        top0 = rng.randint(104, 132)
        tops, y = {}, top0
        for k in order:
            tops[k] = y
            y += height + gap
        # 选择器混淆：属性名和 id 前缀每次都变
        rand = uuid.uuid4().hex[:6]
        return {"order": order, "tops": tops, "left": left,
                "attr": f"data-{rand}", "idpfx": f"e{rand}-",
                "width": width, "height": height}


# ---------------------------------------------------------------- 6. 实名限购
# 由 State 直接维护 sid -> 已购数量，见 server.py


# ---------------------------------------------------------------- 7. 验证码类型

CAPTCHA_TYPES = ("slider", "pick")


def choose_captcha(mode):
    if mode == "random":
        return random.choice(CAPTCHA_TYPES)
    return mode if mode in CAPTCHA_TYPES else "slider"
