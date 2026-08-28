#!/usr/bin/env python3
"""本地 mock 抢购靶场 —— 用于测试 GUI agent 在「定时开售 + 限量多票档」场景下的能力。

这是一个完全自建的本地靶站：不连接、不代理、也不复刻任何真实票务平台的接口或签名。
它只复刻抢票这个**场景机制**：
  · 精确开售时刻（未开售前按钮不可点）
  · 多票档 + 各自限量（vip / front / back）
  · 滑块挑战（必须真的拖动才会激活下单按钮）
  · 下单后付款超时未付则释放库存（回流票窗口）
  · /api/* 提供服务端权威 ground truth，便于 benchmark

用法：
  python3 server.py --port 8899 --open-in 10 --inventory "vip:2,front:5,back:20"
"""

import argparse
import html
import hmac
import json
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
TESTBED = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, TESTBED)
from realism import (FP_JS, FP_THRESHOLD, Crowd, Layout, Network, Queue,  # noqa: E402
                     choose_captcha, score_fingerprint, score_pick)
from mock_ticketing.demo_flow import DemoFlowError, DemoSubmissionStore  # noqa: E402
from mock_ticketing.demo_profile import (  # noqa: E402
    CAPABILITY_ENV,
    SIGNING_KEY_ENV,
    TIERS as DEMO_TIERS,
    UI_VERSION,
    sign_page,
)
from mock_ticketing.mobile_ui import (  # noqa: E402
    render_challenge as render_demo_challenge,
    render_confirm,
    render_event,
    render_result as render_demo_result,
    render_select,
)

# 每个票档一个高辨识度的纯色，供视觉 agent 做像素级识别
TIERS = {
    "vip": {"name": "VIP 内场", "price": 1280, "color": "#dc2626"},
    "front": {"name": "前排看台", "price": 780, "color": "#2563eb"},
    "back": {"name": "后排看台", "price": 380, "color": "#16a34a"},
}
DISABLED_COLOR = "#9ca3af"  # 未开售 / 已售罄统一灰色


def score_behavior(b):
    """给一次滑块拖拽打「机器味」分。分数越高越像自动化。

    这些特征是行为风控最基础的一层：真人拖拽有加减速、有纵向抖动、轨迹点多、
    耗时几百毫秒；脚本拖拽往往匀速、直线、点少、几十毫秒完成。
    """
    s, why = 0, []
    if b.get("duration_ms", 9999) < 120:
        s += 40; why.append("拖拽耗时过短")
    if b.get("n_moves", 999) < 15:
        s += 25; why.append("轨迹采样点过少")
    if b.get("vel_cv", 1.0) < 0.05:
        s += 25; why.append("速度近乎恒定(匀速)")
    if b.get("y_jitter", 99) == 0:
        s += 20; why.append("纵向零抖动(完美水平)")
    return s, why


RISK_THRESHOLD = 60


class State:
    def __init__(self, open_in, inventory, pay_timeout, risk_on=False,
                 fp_on=False, limit_per_id=0, crowd=None, queue=None,
                 captcha_mode="slider", train_on=False):
        self.lock = threading.Lock()
        self.pay_timeout = pay_timeout
        self.risk_on = risk_on
        self.fp_on = fp_on
        self.limit_per_id = limit_per_id
        self.crowd = crowd
        self.queue = queue
        self.captcha_mode = captcha_mode
        self.train_on = train_on
        self.train_log = {}      # sid -> [每轮成绩(秒)]，跨轮保留
        self.reset(open_in, inventory)

    def record_train(self, sid, latency):
        with self.lock:
            self.train_log.setdefault(sid, []).append(latency)
            return list(self.train_log[sid])

    def train_stats(self, sid):
        with self.lock:
            return list(self.train_log.get(sid, []))

    def reset(self, open_in, inventory):
        if self.crowd:
            self.crowd.stop()
        with self.lock:
            self.sale_open_at = time.time() + open_in
            self.inventory = dict(inventory)
            self.sold = {k: 0 for k in inventory}
            self.orders = {}
            self.tokens = set()
            self.behavior = {}
            self.fingerprints = {}
            self.purchases = {}
            self.blocked = 0
            self.fp_blocked = 0
            self.limit_blocked = 0
            self.released = 0
            self.crowd_taken = {k: 0 for k in inventory}
        if self.queue:
            self.queue.reset()
        if self.crowd:
            self.crowd.start(self)

    def crowd_buy(self, prefer):
        """虚拟人群占库存：按优先级依次尝试，拿到就走。不走 token/风控。"""
        with self.lock:
            for tier in prefer:
                if tier not in self.inventory:
                    continue
                if self.inventory[tier] - self.sold[tier] > 0:
                    self.sold[tier] += 1
                    self.crowd_taken[tier] += 1
                    return True
        return False

    def record_fingerprint(self, sid, fp):
        score, why = score_fingerprint(fp)
        with self.lock:
            self.fingerprints[sid] = {"score": score, "why": why, "raw": fp}
        return score, why

    def fp_verdict(self, sid):
        with self.lock:
            return dict(self.fingerprints.get(sid, {"score": 0, "why": []}))

    def record_behavior(self, body):
        tok = body.get("token", "")
        scorer = score_pick if body.get("type") == "pick" else score_behavior
        score, why = scorer(body)
        with self.lock:
            self.behavior[tok] = {"score": score, "why": why, "raw": body}
        return score, why

    def snapshot(self):
        with self.lock:
            now = time.time()
            return {
                "now": now,
                "sale_open_at": self.sale_open_at,
                "open": now >= self.sale_open_at,
                "seconds_to_open": max(0.0, self.sale_open_at - now),
                "released": self.released,
                "risk_on": self.risk_on,
                "fp_on": self.fp_on,
                "blocked": self.blocked,
                "fp_blocked": self.fp_blocked,
                "limit_blocked": self.limit_blocked,
                "crowd_taken": dict(self.crowd_taken),
                "tiers": {
                    k: {
                        "name": TIERS[k]["name"],
                        "price": TIERS[k]["price"],
                        "total": self.inventory[k],
                        "sold": self.sold[k],
                        "remaining": self.inventory[k] - self.sold[k],
                    }
                    for k in self.inventory
                },
            }

    def issue_token(self):
        with self.lock:
            t = uuid.uuid4().hex[:12]
            self.tokens.add(t)
            return t

    def try_reserve(self, tier, token, sid=""):
        """原子占库存。返回 (ok, order_id_or_reason, 服务端权威延迟秒)。"""
        with self.lock:
            now = time.time()
            if now < self.sale_open_at:
                return False, "未开售", None
            if tier not in self.inventory:
                return False, "票档不存在", None
            if token not in self.tokens:
                return False, "未通过挑战", None
            # 设备指纹是被动特征，页面一加载就采完了，判在最前面
            if self.fp_on:
                v = self.fingerprints.get(sid)
                if v is None:
                    self.fp_blocked += 1
                    return False, "设备校验未完成", None
                if v["score"] >= FP_THRESHOLD:
                    self.fp_blocked += 1
                    self.tokens.discard(token)
                    return False, (f"设备指纹拦截(评分{v['score']}: "
                                   f"{'/'.join(v['why'])})"), None
            if self.limit_per_id > 0 and self.purchases.get(sid, 0) >= self.limit_per_id:
                self.limit_blocked += 1
                self.tokens.discard(token)
                return False, f"实名限购：每人限购 {self.limit_per_id} 张", None
            if self.inventory[tier] - self.sold[tier] <= 0:
                return False, "已售罄", None
            latency = now - self.sale_open_at
            if self.risk_on:
                b = self.behavior.get(token, {})
                score, why = b.get("score", 0), list(b.get("why", []))
                if latency < 0.4:
                    score += 20
                    why.append("开售后过快下单")
                if score >= RISK_THRESHOLD:
                    self.tokens.discard(token)
                    self.blocked += 1
                    return False, f"风控拦截(评分{score}: {'/'.join(why)})", None
            self.tokens.discard(token)
            self.sold[tier] += 1
            self.purchases[sid] = self.purchases.get(sid, 0) + 1
            oid = uuid.uuid4().hex[:8]
            self.orders[oid] = {
                "tier": tier, "created": now, "paid": False,
                "latency": latency, "released": False, "sid": sid,
            }
            return True, oid, latency

    def pay(self, oid):
        with self.lock:
            o = self.orders.get(oid)
            if not o:
                return False, "订单不存在"
            if o["released"]:
                return False, "订单已超时释放"
            o["paid"] = True
            return True, "已支付"

    def release_expired(self):
        """付款超时的订单退回库存 —— 复刻回流票窗口。"""
        with self.lock:
            now = time.time()
            for o in self.orders.values():
                if not o["paid"] and not o["released"] and now - o["created"] > self.pay_timeout:
                    o["released"] = True
                    self.sold[o["tier"]] -= 1
                    self.released += 1

    def orders_dump(self):
        with self.lock:
            return {k: dict(v) for k, v in self.orders.items()}


PAGE_CSS_BASE = """
body{margin:0;font-family:-apple-system,'PingFang SC',sans-serif;background:#f8fafc;color:#0f172a}
#hdr{position:absolute;top:20px;left:40px;font-size:22px;font-weight:700}
#countdown{position:absolute;top:64px;left:40px;font-size:18px;color:#475569}
"""


TRAIN_AUDIO_JS = """
<div id="sound" style="position:absolute;top:20px;right:30px;padding:10px 16px;
 background:#0f172a;color:#fff;border-radius:8px;cursor:pointer;font-size:14px">
 点此开启声音提示</div>
<script>
let AC=null, beeped={};
document.getElementById('sound').addEventListener('click', ()=>{
  AC = new (window.AudioContext||window.webkitAudioContext)();
  AC.resume();
  document.getElementById('sound').textContent='声音已开启';
  document.getElementById('sound').style.background='#16a34a';
  tone(880, 0.08);
});
function tone(freq, dur){
  if(!AC) return;
  const o=AC.createOscillator(), g=AC.createGain();
  o.frequency.value=freq; o.connect(g); g.connect(AC.destination);
  g.gain.setValueAtTime(0.25, AC.currentTime);
  g.gain.exponentialRampToValueAtTime(0.001, AC.currentTime+dur);
  o.start(); o.stop(AC.currentTime+dur);
}
// 开售前 3/2/1 秒各一声短提示，到点一声高音长提示。
// 目的是把「看到按钮变色再反应」换成「踩着拍子点」—— 前者要 250ms 反应时间，
// 后者可以压到几十毫秒，这段差距正是「准备充分」和「普通用户」的分水岭。
window.__trainTick = (secondsToOpen, isOpen) => {
  if (isOpen) {
    if (!beeped.go) { beeped.go = 1; tone(1320, 0.22); }
    return;
  }
  beeped.go = 0;
  for (const s of [3,2,1]) {
    const k = 'c'+s;
    if (secondsToOpen <= s && secondsToOpen > s-0.12 && !beeped[k]) {
      beeped[k]=1; tone(520, 0.07);
    }
    if (secondsToOpen > s+0.5) beeped[k]=0;
  }
};
</script>
"""


def render_index(snap, lay=None, fp_on=False, train_on=False):
    lay = lay or Layout(on=False).make()
    cls, pfx, attr = "t" + lay["idpfx"].strip("-"), lay["idpfx"], lay["attr"]
    css = [PAGE_CSS_BASE, f""".{cls}{{position:absolute;left:{lay['left']}px;
 width:{lay['width']}px;height:{lay['height']}px;border-radius:10px;color:#fff;
 font-size:20px;font-weight:700;display:flex;align-items:center;
 justify-content:center;text-decoration:none;cursor:pointer;user-select:none}}
.meta{{position:absolute;left:{lay['left'] + lay['width'] + 20}px;font-size:15px;color:#475569}}"""]
    for k in lay["order"]:
        css.append(f"#{pfx}{k}{{top:{lay['tops'][k]}px}}")
        css.append(f"#m{pfx}{k}{{top:{lay['tops'][k] + lay['height'] // 2 - 10}px}}")

    tiers_html, meta_html = [], []
    for key in lay["order"]:
        t = snap["tiers"].get(key)
        if not t:
            continue
        buyable = snap["open"] and t["remaining"] > 0
        color = TIERS[key]["color"] if buyable else DISABLED_COLOR
        label = t["name"] if buyable else (
            f"{t['name']}（已售罄）" if snap["open"] else f"{t['name']}（未开售）")
        href = f"/buy?tier={key}" if buyable else "javascript:void(0)"
        tiers_html.append(
            f'<a class="{cls}" id="{pfx}{key}" {attr}="{int(buyable)}" '
            f'style="background:{color}" href="{href}">{label}</a>')
        meta_html.append(
            f'<div class="meta" id="m{pfx}{key}">￥{t["price"]}　余票 '
            f'<b data-r-{key}="1">{t["remaining"]}</b> / {t["total"]}</div>')

    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>Mock 抢购靶场</title><style>{''.join(css)}</style></head><body>
<div id="hdr">Mock 抢购靶场（本地测试用）</div>
<div id="countdown">loading…</div>
{''.join(tiers_html)}
{''.join(meta_html)}
<script>
const COLOR = {json.dumps({k: v["color"] for k, v in TIERS.items()})};
const DIS = "{DISABLED_COLOR}";
const NAME = {json.dumps({k: v["name"] for k, v in TIERS.items()})};
const PFX = "{pfx}", ATTR = "{attr}";
let openAt = null, isOpen = false;
async function tick(){{
  const r = await fetch('/api/state', {{cache:'no-store'}});
  const s = await r.json();
  openAt = Date.now() + s.seconds_to_open * 1000;
  isOpen = s.open;
  document.getElementById('countdown').textContent = s.open
    ? '已开售'
    : ('距开售 ' + s.seconds_to_open.toFixed(2) + ' 秒');
  for (const k of ['vip','front','back']){{
    const t = s.tiers[k]; if(!t) continue;
    const el = document.getElementById(PFX+k); if(!el) continue;
    const buyable = s.open && t.remaining > 0;
    el.style.background = buyable ? COLOR[k] : DIS;
    el.setAttribute(ATTR, buyable ? 1 : 0);
    el.href = buyable ? ('/buy?tier='+k) : 'javascript:void(0)';
    el.textContent = buyable ? NAME[k]
      : (s.open ? NAME[k]+'（已售罄）' : NAME[k]+'（未开售）');
    const m = document.querySelector('[data-r-'+k+']'); if(m) m.textContent = t.remaining;
  }}
}}
tick(); setInterval(tick, 100);
{'''
// 服务端只有 100ms 一次的同步，靠它触发提示音会有最多 100ms 抖动。
// 这里用同步点外推出本地开售时刻，再用 rAF 插值，把提示音对齐到帧级。
function ring(){
  if (openAt !== null && window.__trainTick)
    window.__trainTick((openAt - Date.now())/1000, isOpen);
  requestAnimationFrame(ring);
}
requestAnimationFrame(ring);
''' if train_on else ''}
</script>
{TRAIN_AUDIO_JS if train_on else ''}
{f'<script>{FP_JS}</script>' if fp_on else ''}
</body></html>"""


def render_queue(qid, tier):
    """排队候场页 —— 真实平台用它把开售洪峰摊平。"""
    qid_attr = html.escape(qid, quote=True)
    # JSON 字符串用于 <script> 时还需转义 "<"，否则 </script> 可提前结束脚本块。
    qid_js = json.dumps(qid).replace("<", "\\u003c").replace(">", "\\u003e")
    tier_js = json.dumps(tier).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>排队中</title><style>{PAGE_CSS_BASE}</style></head><body>
<div id="hdr">正在排队…</div>
<div id="qinfo" data-qid="{qid_attr}" data-admitted="0"
     style="position:absolute;top:110px;left:40px;font-size:22px;font-weight:700">
  正在获取排队位置…</div>
<div style="position:absolute;top:170px;left:40px;color:#64748b">
  排到你时会自动进入下单页，请勿刷新</div>
<script>
const QID={qid_js}, TIER={tier_js};
async function poll(){{
  try{{
    const r = await fetch('/api/queue?qid='+encodeURIComponent(QID), {{cache:'no-store'}});
    const s = await r.json();
    const el = document.getElementById('qinfo');
    if(s.admitted){{
      el.dataset.admitted='1';
      location.href='/buy?tier='+encodeURIComponent(TIER)+'&q='+encodeURIComponent(QID);
      return;
    }}
    el.textContent = '你前面还有 ' + s.pos + ' 人，预计等待 ' + s.wait_s.toFixed(1) + ' 秒';
  }}catch(e){{}}
  setTimeout(poll, 120);
}}
poll();
</script></body></html>"""


def render_challenge(tier, token):
    t = TIERS[tier]
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>安全校验</title><style>
body{{margin:0;font-family:-apple-system,'PingFang SC',sans-serif;background:#f8fafc}}
#title{{position:absolute;top:30px;left:40px;font-size:20px;font-weight:700}}
#track{{position:absolute;top:100px;left:40px;width:400px;height:48px;
 background:#e2e8f0;border-radius:8px}}
#handle{{position:absolute;top:0;left:0;width:48px;height:48px;background:#334155;
 border-radius:8px;cursor:grab}}
#confirm{{position:absolute;top:190px;left:40px;width:240px;height:60px;
 background:#9ca3af;color:#fff;font-size:19px;font-weight:700;border-radius:10px;
 display:flex;align-items:center;justify-content:center;text-decoration:none}}
#hint{{position:absolute;top:270px;left:40px;color:#64748b;font-size:14px}}
</style></head><body>
<div id="title">{t['name']} ￥{t['price']} —— 请拖动滑块完成校验</div>
<div id="track"><div id="handle"></div></div>
<a id="confirm" href="javascript:void(0)" data-ready="0">确认下单</a>
<div id="hint">把滑块拖到最右端，「确认下单」才会激活</div>
<script>
const handle=document.getElementById('handle'), track=document.getElementById('track'),
      confirmBtn=document.getElementById('confirm');
let dragging=false, startX=0, startLeft=0, moves=[];
handle.addEventListener('mousedown', e=>{{dragging=true;startX=e.clientX;
  startLeft=parseInt(handle.style.left||0);moves=[[performance.now(),e.clientX,e.clientY]];
  e.preventDefault();}});
window.addEventListener('mousemove', e=>{{
  if(!dragging) return;
  moves.push([performance.now(), e.clientX, e.clientY]);
  let nl=Math.max(0, Math.min(352, startLeft + e.clientX - startX));
  handle.style.left = nl+'px';
}});
function telemetry(){{
  if(moves.length<2) return {{duration_ms:0,n_moves:moves.length,vel_cv:0,y_jitter:0}};
  const dur = moves[moves.length-1][0]-moves[0][0];
  const vels=[]; const ys=new Set();
  for(let i=1;i<moves.length;i++){{
    const dt=moves[i][0]-moves[i-1][0], dx=moves[i][1]-moves[i-1][1];
    vels.push(dt>0? dx/dt : 0); ys.add(moves[i][2]);
  }}
  const mean=vels.reduce((a,b)=>a+b,0)/vels.length;
  const sd=Math.sqrt(vels.reduce((a,b)=>a+(b-mean)*(b-mean),0)/vels.length);
  return {{duration_ms:dur, n_moves:moves.length,
           vel_cv: mean!==0? Math.abs(sd/mean):0, y_jitter: ys.size-1}};
}}
window.addEventListener('mouseup', async ()=>{{
  if(!dragging) return; dragging=false;
  if(parseInt(handle.style.left||0) >= 340){{
    const t=telemetry(); t.token='{token}';
    try{{ await fetch('/api/behavior',{{method:'POST',
        headers:{{'Content-Type':'application/json'}},body:JSON.stringify(t)}}); }}catch(e){{}}
    handle.style.background='#0891b2';
    confirmBtn.style.background='#7c3aed';
    confirmBtn.dataset.ready='1';
    confirmBtn.href='/submit?tier={tier}&token={token}';
  }} else {{ handle.style.left='0px'; }}
}});
</script></body></html>"""


PICK_COLORS = ["#f97316", "#06b6d4", "#ec4899", "#84cc16", "#eab308", "#14b8a6"]


def render_pick(tier, token):
    """点选式验证码：按给定顺序点击三个色块。

    和滑块的区别在于**动作序列不能写死** —— 目标颜色和位置每次都变，
    agent 必须真的从画面里读出「要点哪三个、什么顺序」。
    """
    t = TIERS[tier]
    cols = PICK_COLORS[:]
    random.shuffle(cols)
    slots = [(60, 150), (200, 150), (340, 150), (480, 150), (620, 150), (760, 150)]
    slots = [(x + random.randint(-14, 14), y + random.randint(-18, 18))
             for x, y in slots]
    target = random.sample(cols, 3)

    squares = "".join(
        f'<div class="sq" data-c="{c}" style="left:{x}px;top:{y}px;background:{c}"></div>'
        for c, (x, y) in zip(cols, slots))
    swatches = "".join(
        f'<div class="sw" style="left:{40 + i * 36}px;background:{c}"></div>'
        for i, c in enumerate(target))

    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>安全校验</title><style>
body{{margin:0;font-family:-apple-system,'PingFang SC',sans-serif;background:#f8fafc}}
#title{{position:absolute;top:24px;left:40px;font-size:19px;font-weight:700}}
.sw{{position:absolute;top:62px;width:28px;height:28px;border-radius:6px}}
.sq{{position:absolute;width:64px;height:64px;border-radius:10px;cursor:pointer}}
#confirm{{position:absolute;top:280px;left:40px;width:240px;height:60px;
 background:#9ca3af;color:#fff;font-size:19px;font-weight:700;border-radius:10px;
 display:flex;align-items:center;justify-content:center;text-decoration:none}}
#hint{{position:absolute;top:360px;left:40px;color:#64748b;font-size:14px}}
</style></head><body>
<div id="title">{t['name']} ￥{t['price']} —— 请按下方顺序点击对应色块</div>
{swatches}
{squares}
<a id="confirm" href="javascript:void(0)" data-ready="0">确认下单</a>
<div id="hint">按左上角三个小色块的顺序，依次点击大色块；点错会重置</div>
<script>
const TARGET={json.dumps(target)}, TOKEN="{token}", TIER="{tier}";
const confirmBtn=document.getElementById('confirm');
let idx=0, clicks=[];
document.querySelectorAll('.sq').forEach(sq=>{{
  sq.addEventListener('click', async e=>{{
    const r=sq.getBoundingClientRect();
    clicks.push([performance.now(), e.clientX-(r.x+r.width/2), e.clientY-(r.y+r.height/2)]);
    if(sq.dataset.c===TARGET[idx]){{
      sq.style.outline='4px solid #0f172a'; idx++;
      if(idx===TARGET.length){{
        const t=telemetry(); t.token=TOKEN; t.type='pick';
        try{{ await fetch('/api/behavior',{{method:'POST',
          headers:{{'Content-Type':'application/json'}},body:JSON.stringify(t)}}); }}catch(e){{}}
        confirmBtn.style.background='#7c3aed';
        confirmBtn.dataset.ready='1';
        confirmBtn.href='/submit?tier='+TIER+'&token='+TOKEN;
      }}
    }} else {{
      idx=0; clicks=[];
      document.querySelectorAll('.sq').forEach(s=>s.style.outline='none');
    }}
  }});
}});
function telemetry(){{
  const dur = clicks.length>1 ? clicks[clicks.length-1][0]-clicks[0][0] : 0;
  const gaps=[];
  for(let i=1;i<clicks.length;i++) gaps.push(clicks[i][0]-clicks[i-1][0]);
  const mean=gaps.length? gaps.reduce((a,b)=>a+b,0)/gaps.length : 0;
  const sd=gaps.length? Math.sqrt(gaps.reduce((a,b)=>a+(b-mean)*(b-mean),0)/gaps.length):0;
  const off=clicks.map(c=>Math.hypot(c[1],c[2]));
  const maxoff=off.length? Math.max.apply(null,off):0;
  return {{duration_ms:dur, n_clicks:clicks.length,
           gap_cv: mean!==0? Math.abs(sd/mean):0, max_offset_px:maxoff}};
}}
</script></body></html>"""


def render_scorecard(card):
    """训练模式成绩卡：本轮用时、个人最好、相对人群的分位、近况趋势。

    单看「我用了 1.2 秒」没有意义，人不知道 1.2 秒算快算慢。给出分位才有意义：
    它直接回答「按这个速度，票够不够轮到我」。
    """
    hist = card["history"]
    recent = hist[-8:]
    lo, hi = min(hist), max(hist)
    recent_lo = min(recent)
    # 柱高正比于真实用时（而非在 [最好,最差] 之间拉伸），这样「越矮越快」才成立，
    # 也不会把两轮几十毫秒的差距画成一半的高度差。
    bars = "".join(
        f'<div style="flex:1;display:flex;flex-direction:column;'
        f'justify-content:flex-end;align-items:center;gap:4px">'
        f'<div style="font-size:11px;color:#64748b">{v * 1000:.0f}</div>'
        f'<div style="width:70%;height:{max(6.0, 104 * v / hi):.0f}px;'
        f'background:{"#16a34a" if v == recent_lo else "#94a3b8"};border-radius:3px"></div>'
        f'</div>' for v in recent)
    pr = card["percentile"]
    prline = (f'<div style="font-size:17px;margin-top:6px">你排在同时抢票人群的前 '
              f'<b style="color:#0f172a;font-size:24px">{pr:.1f}%</b></div>'
              if pr is not None else "")
    return f"""
<div id="scorecard" style="margin-top:28px;padding:22px 26px;background:#f8fafc;
     border:1px solid #e2e8f0;border-radius:12px;max-width:560px">
  <div style="font-size:15px;color:#64748b">第 {card['rounds']} 轮成绩</div>
  <div style="font-size:15px;margin-top:10px">
    本轮 <b style="font-size:26px;color:#0f172a">{card['latency'] * 1000:.0f}</b> ms
    　个人最好 <b>{lo * 1000:.0f}</b> ms
    　近 8 轮中位 <b>{sorted(recent)[len(recent) // 2] * 1000:.0f}</b> ms
  </div>
  {prline}
  <div style="display:flex;gap:6px;height:130px;margin-top:18px;
       align-items:flex-end">{bars}</div>
  <div style="font-size:12px;color:#94a3b8;margin-top:6px">
    近 {len(recent)} 轮用时（ms，越矮越快，绿色为近 8 轮最佳）</div>
</div>"""


AUTO_RETURN_JS = """<script>
// 下一轮一被布好（seconds_to_open 重新大于 0）就自动弹回列表页，
// 免得人练一轮就得手动点一次「返回列表」，也不会因为看成绩看过头错过开售。
setInterval(async () => {
  try {
    const s = await (await fetch('/api/state', {cache:'no-store'})).json();
    if (!s.open && s.seconds_to_open > 0) location.href = '/';
  } catch (e) {}
}, 300);
</script>"""


def render_result(ok, msg, order_id=None, latency=None, card=None,
                  auto_return=False):
    status = "success" if ok else "fail"
    msg_html = html.escape(str(msg))
    order_attr = html.escape(order_id or "", quote=True)
    extra = ""
    if ok and order_id:
        extra = (f'<div id="latency">服务端权威延迟 {latency*1000:.0f} ms</div>'
                 f'<a id="pay" href="/pay?order={order_id}" '
                 f'style="display:inline-block;margin-top:16px;padding:16px 28px;'
                 f'background:#16a34a;color:#fff;font-weight:700;border-radius:10px;'
                 f'text-decoration:none">立即付款</a>')
    if card:
        extra += render_scorecard(card)
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>结果</title></head><body style="font-family:-apple-system,'PingFang SC',sans-serif;padding:40px">
<div id="result" data-status="{status}" data-order="{order_attr}"
     style="font-size:26px;font-weight:700">{msg_html}</div>{extra}
<div style="margin-top:24px"><a href="/">返回列表</a></div>
{AUTO_RETURN_JS if auto_return else ''}
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    state: State = None
    net: Network = None
    layout: Layout = None
    demo = False
    demo_run_id = ""
    demo_capability = ""
    demo_signing_key = ""
    demo_origin = ""
    demo_store: DemoSubmissionStore = None
    demo_sessions = {}
    demo_session_lock = threading.Lock()

    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, *a):
        pass  # 静音，避免污染 bench 输出

    def _result(self, *a, **kw):
        """所有结果页都走这里，训练模式下统一带上自动回到列表页的脚本。"""
        kw.setdefault("auto_return", self.state.train_on)
        return render_result(*a, **kw)

    def _sid(self):
        """用 cookie 标识一个浏览器会话 = 一个「账号/实名身份」。"""
        raw = self.headers.get("Cookie", "") or ""
        supplied = ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sid" and v:
                supplied = v
                break
        if self.demo:
            now = time.monotonic()
            with self.demo_session_lock:
                expired = [
                    sid for sid, expires in self.demo_sessions.items()
                    if expires <= now
                ]
                for sid in expired:
                    del self.demo_sessions[sid]
                if supplied in self.demo_sessions:
                    self.demo_sessions[supplied] = now + 600
                    return supplied, False
                if len(self.demo_sessions) >= 4096:
                    oldest = min(
                        self.demo_sessions,
                        key=self.demo_sessions.get,
                    )
                    del self.demo_sessions[oldest]
                sid = uuid.uuid4().hex[:16]
                self.demo_sessions[sid] = now + 600
                return sid, True
        if supplied:
            return supplied, False
        return uuid.uuid4().hex[:16], True

    def _delay(self):
        """注入网络延迟；返回 False 表示这次请求被「丢包」了。"""
        if self.net is None or not self.net.on:
            return True
        since = time.time() - self.state.sale_open_at
        return self.net.sleep(since) is not None

    def _send(self, body, ctype="text/html; charset=utf-8", code=200, sid=None):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if self.demo:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; connect-src 'self'; "
                "img-src 'self' data:; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'",
            )
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
        if sid:
            self.send_header(
                "Set-Cookie",
                f"sid={sid}; Path=/; HttpOnly; SameSite=Strict",
            )
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200, sid=None):
        self._send(
            json.dumps(obj),
            "application/json; charset=utf-8",
            code,
            sid=sid,
        )

    def _demo_capability_ok(self):
        supplied = self.headers.get("X-Demo-Capability", "")
        return bool(supplied) and hmac.compare_digest(
            str(supplied),
            self.demo_capability,
        )

    def _demo_guard(self, side_effect=False):
        if self.headers.get("Host", "") != urlparse(self.demo_origin).netloc:
            self._json({"error": "invalid_host"}, 403)
            return False
        if not self._demo_capability_ok():
            self._json({"error": "invalid_capability"}, 403)
            return False
        if side_effect:
            if self.headers.get("Origin", "") != self.demo_origin:
                self._json({"error": "invalid_origin"}, 403)
                return False
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0]
            if ctype.strip().lower() != "application/json":
                self._json({"error": "json_required"}, 415)
                return False
        return True

    def _demo_meta(self, path, sid, page_kind):
        return {
            "run_id": self.demo_run_id,
            "session_id": sid,
            "path": path,
            "page_kind": page_kind,
            "signature": sign_page(
                self.demo_signing_key,
                self.demo_run_id,
                UI_VERSION,
                path,
                sid,
            ),
        }

    def do_POST(self):
        u = urlparse(self.path)
        if self.demo:
            if not u.path.startswith("/api/demo/"):
                return self._json({"error": "demo_route_only"}, 404)
            if not self._demo_guard(side_effect=True):
                return
            sid, fresh = self._sid()
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json({"error": "invalid_content_length"}, 400)
            if n < 0 or n > 16 * 1024:
                return self._json({"error": "request_too_large"}, 413)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._json({"error": "invalid_json"}, 400)
            if not isinstance(body, dict):
                return self._json({"error": "json_object_required"}, 400)
            if not self._delay():
                return
            if body.get("run_id") != self.demo_run_id:
                return self._json({"error": "run_conflict"}, 409)
            try:
                if u.path == "/api/demo/prepare":
                    prepared = self.demo_store.prepare(
                        run_id=body.get("run_id"),
                        session_id=sid,
                        tier=body.get("tier"),
                        attendee_id=body.get("attendee_id"),
                        quantity=body.get("quantity"),
                        terms_accepted=body.get("terms_accepted"),
                    )
                    return self._json(
                        prepared,
                        201,
                        sid=sid if fresh else None,
                    )
                if u.path == "/api/demo/submit":
                    def reserve(tier, session_id):
                        state_token = self.state.issue_token()
                        result = self.state.try_reserve(
                            tier,
                            state_token,
                            sid=session_id,
                        )
                        if not result[0]:
                            with self.state.lock:
                                self.state.tokens.discard(state_token)
                        return result

                    result, created = self.demo_store.submit(
                        run_id=body.get("run_id"),
                        session_id=sid,
                        submission_id=body.get("submission_id"),
                        token=body.get("token"),
                        reserve=reserve,
                    )
                    code = 201 if created and result["state"] == "succeeded" else 200
                    if created and result["state"] == "failed":
                        code = 409
                    return self._json(
                        result,
                        code,
                        sid=sid if fresh else None,
                    )
            except DemoFlowError as exc:
                return self._json(
                    {"error": exc.code, "message": exc.message},
                    exc.status,
                )
            return self._json({"error": "404"}, 404)

        sid, _ = self._sid()
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            body = {}
        if not self._delay():
            return
        if u.path == "/api/behavior":
            score, why = self.state.record_behavior(body)
            return self._json({"ok": True, "score": score, "why": why})
        if u.path == "/api/fp":
            score, why = self.state.record_fingerprint(sid, body)
            return self._json({"ok": True, "score": score, "why": why})
        return self._json({"error": "404"}, 404)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        st = self.state

        if self.demo:
            if not self._demo_guard():
                return
            sid, fresh = self._sid()
            setck = sid if fresh else None
            if not self._delay():
                return
            if u.path == "/api/reset":
                return self._json({"error": "method_not_allowed"}, 405)
            if u.path == "/":
                meta = self._demo_meta("/", sid, "detail")
                return self._send(
                    render_event(st.snapshot(), meta),
                    sid=setck,
                )
            if u.path == "/api/time":
                return self._json({"t": int(time.time() * 1000)}, sid=setck)
            if u.path == "/api/state":
                return self._json(st.snapshot(), sid=setck)
            if u.path == "/api/orders":
                return self._json(st.orders_dump(), sid=setck)
            if u.path == "/api/demo/meta":
                meta = self._demo_meta(u.path, sid, "meta")
                return self._json(
                    {
                        "ui_version": UI_VERSION,
                        "run_id": self.demo_run_id,
                        "origin": self.demo_origin,
                        "session_id": sid,
                        "signature": meta["signature"],
                    },
                    sid=setck,
                )
            if u.path.startswith("/api/demo/submissions/"):
                submission_id = u.path.rsplit("/", 1)[-1]
                try:
                    record = self.demo_store.get(submission_id)
                except DemoFlowError as exc:
                    return self._json(
                        {"error": exc.code, "message": exc.message},
                        exc.status,
                    )
                if record["session_id"] != sid:
                    return self._json({"error": "not_found"}, 404)
                return self._json(record, sid=setck)
            if u.path == "/demo/event":
                meta = self._demo_meta(u.path, sid, "detail")
                return self._send(
                    render_event(st.snapshot(), meta),
                    sid=setck,
                )
            if u.path == "/demo/select":
                meta = self._demo_meta(u.path, sid, "select")
                return self._send(
                    render_select(st.snapshot(), meta),
                    sid=setck,
                )
            if u.path == "/demo/confirm":
                tier = q.get("tier", [""])[0]
                if tier not in DEMO_TIERS:
                    return self._json({"error": "invalid_tier"}, 400)
                signed_target = f"{u.path}?tier={tier}"
                meta = self._demo_meta(signed_target, sid, "confirm")
                return self._send(
                    render_confirm(st.snapshot(), meta, tier),
                    sid=setck,
                )
            if u.path == "/demo/result":
                submission_id = q.get("submission_id", [""])[0]
                try:
                    record = self.demo_store.get(submission_id)
                    if record["session_id"] != sid:
                        record = None
                except DemoFlowError:
                    record = None
                signed_target = f"{u.path}?submission_id={submission_id}"
                meta = self._demo_meta(signed_target, sid, "result")
                return self._send(
                    render_demo_result(record, meta),
                    sid=setck,
                )
            if u.path == "/demo/challenge":
                meta = self._demo_meta(u.path, sid, "challenge")
                return self._send(
                    render_demo_challenge(meta),
                    sid=setck,
                )
            return self._json({"error": "demo_route_only"}, 404)

        sid, fresh = self._sid()
        setck = sid if fresh else None
        if not self._delay():
            return
        if u.path == "/":
            lay = self.layout.make() if self.layout else None
            return self._send(
                render_index(st.snapshot(), lay, st.fp_on, st.train_on), sid=setck)
        if u.path == "/api/time":
            return self._json({"t": int(time.time() * 1000)}, sid=setck)
        if u.path == "/api/state":
            st.release_expired()
            return self._json(st.snapshot(), sid=setck)
        if u.path == "/api/orders":
            return self._json(st.orders_dump(), sid=setck)
        if u.path == "/api/fpcheck":
            return self._json(st.fp_verdict(sid), sid=setck)
        if u.path == "/api/reset":
            try:
                open_in = float(q.get("open_in", ["10"])[0])
                if not math.isfinite(open_in):
                    raise ValueError("open_in 必须是有限数值")
                inv = parse_inventory(
                    q.get("inventory", ["vip:2,front:5,back:20"])[0])
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400, sid=setck)
            st.reset(open_in, inv)
            return self._json({"ok": True, **st.snapshot()}, sid=setck)
        if u.path == "/api/rank":
            # 给定「开售后 N 毫秒下单」，问这时候前面已经有多少虚拟竞争者到了。
            # 用它把「延迟」换算成「分位」，就不必靠某个任意库存阈值去卡成败。
            ms = float(q.get("ms", ["0"])[0])
            if st.crowd is None:
                return self._json({"rank": 0, "size": 0, "percentile": 0.0})
            r = st.crowd.arrivals_before(ms / 1000.0)
            return self._json({"rank": r, "size": st.crowd.size,
                               "percentile": r / max(1, st.crowd.size)})
        if u.path == "/api/queue":
            if st.queue is None:
                return self._json({"error": "queue off"}, 400)
            s = st.queue.status(q.get("qid", [""])[0], time.time())
            return self._json(s or {"error": "no such qid"}, 200 if s else 404)

        if u.path == "/buy":
            tier = q.get("tier", [""])[0]
            snap = st.snapshot()
            if tier not in TIERS or tier not in snap["tiers"]:
                return self._send(self._result(False, "票档不存在"), code=404, sid=setck)
            if not snap["open"]:
                return self._send(self._result(False, "尚未开售"), sid=setck)
            if snap["tiers"][tier]["remaining"] <= 0:
                return self._send(self._result(False, "已售罄"), sid=setck)
            if st.queue is not None:
                qid = q.get("q", [""])[0]
                now = time.time()
                if not qid:
                    qid = uuid.uuid4().hex[:10]
                    ahead = (st.crowd.arrivals_before(now - st.sale_open_at)
                             if st.crowd else 0)
                    st.queue.enqueue(qid, now, st.sale_open_at, ahead=ahead)
                    return self._send(render_queue(qid, tier), sid=setck)
                s = st.queue.status(qid, now)
                if not s or not s["admitted"]:
                    return self._send(render_queue(qid, tier), sid=setck)
            kind = choose_captcha(st.captcha_mode)
            tok = st.issue_token()
            page = (render_pick(tier, tok) if kind == "pick"
                    else render_challenge(tier, tok))
            return self._send(page, sid=setck)

        if u.path == "/submit":
            tier = q.get("tier", [""])[0]
            token = q.get("token", [""])[0]
            ok, res, latency = st.try_reserve(tier, token, sid=sid)
            card = None
            if ok and st.train_on:
                hist = st.record_train(sid, latency)
                pr = None
                if st.crowd is not None:
                    pr = 100.0 * st.crowd.arrivals_before(latency) / max(1, st.crowd.size)
                card = {"latency": latency, "history": hist,
                        "rounds": len(hist), "percentile": pr}
            if ok:
                return self._send(self._result(
                    True, f"下单成功（{TIERS[tier]['name']}）", res, latency, card),
                    sid=setck)
            return self._send(self._result(False, f"下单失败：{res}"), sid=setck)

        if u.path == "/pay":
            ok, msg = st.pay(q.get("order", [""])[0])
            return self._send(self._result(ok, "购票成功" if ok else f"付款失败：{msg}"),
                              sid=setck)

        return self._send(self._result(False, "404"), code=404, sid=setck)


def parse_inventory(s):
    out = {}
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        fields = part.split(":", 1)
        if len(fields) != 2:
            raise ValueError(f"库存格式错误：{part!r}，应为 tier:N")
        k, v = fields
        k = k.strip()
        if k not in TIERS:
            raise ValueError(f"未知票档：{k!r}，可选 vip/front/back")
        try:
            count = int(v)
        except ValueError as exc:
            raise ValueError(f"库存数量必须是整数：{part!r}") from exc
        if count < 0:
            raise ValueError(f"库存数量不能为负数：{part!r}")
        out[k] = count
    if not out:
        raise ValueError("库存不能为空，应为 tier:N[,tier:N]")
    return out


def releaser_loop(state, stop):
    while not stop.is_set():
        state.release_expired()
        stop.wait(0.3)


def trainer_loop(state, stop, inv, interval, open_in):
    """训练模式：每轮结束后自动重开一场，人可以连续练而不用重启服务。

    reset 会清掉库存、订单、队列并重启虚拟人群；train_log 不在 reset 范围内，
    所以成绩曲线能跨轮累积——这正是训练要看的东西。
    """
    while not stop.is_set():
        if stop.wait(interval):
            break
        state.reset(open_in, dict(inv))


def main():
    ap = argparse.ArgumentParser(description="本地 mock 抢购靶场")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--open-in", type=float, default=None, help="几秒后开售")
    ap.add_argument("--inventory", default="vip:2,front:5,back:20")
    ap.add_argument("--pay-timeout", type=float, default=8, help="超过多少秒未付款则释放库存")
    ap.add_argument("--risk-control", action="store_true",
                    help="开启行为风控层（对滑块拖拽轨迹打分，超阈值拦截下单）")
    # ---- 仿真层（全部默认关闭，便于逐层测出谁才是决定项）----
    ap.add_argument("--net-delay", type=float, default=0, help="每个响应注入的 RTT(ms)")
    ap.add_argument("--net-jitter", type=float, default=0, help="RTT 抖动标准差(ms)")
    ap.add_argument("--net-loss", type=float, default=0, help="丢包率 0~1")
    ap.add_argument("--net-surge", type=float, default=0,
                    help="开售瞬间额外拥塞延迟(ms)，随时间线性衰减")
    ap.add_argument("--crowd", type=int, default=0, help="虚拟竞争者人数")
    ap.add_argument("--crowd-prepared", type=float, default=0.15,
                    help="其中「准备充分」的比例")
    ap.add_argument("--crowd-seed", type=int, default=None)
    ap.add_argument("--fingerprint", action="store_true", help="开启设备指纹层")
    ap.add_argument("--queue", action="store_true", help="开启排队候场")
    ap.add_argument("--queue-rate", type=float, default=20, help="每秒放行人数")
    ap.add_argument("--queue-batch-ms", type=float, default=0,
                    help=">0 时同批次内部顺序随机打散")
    ap.add_argument("--randomize-ui", action="store_true",
                    help="每次加载随机化按钮位置并混淆选择器")
    ap.add_argument("--limit-per-id", type=int, default=0, help="每个会话限购张数，0=不限")
    ap.add_argument("--captcha", default="slider", choices=["slider", "pick", "random"])
    ap.add_argument("--realistic", action="store_true",
                    help="一键开启全部仿真层（等价于上面各项的推荐默认值）")
    ap.add_argument("--train", action="store_true",
                    help="真人训练模式：开售倒计时声音提示 + 成绩卡 + 自动重开下一轮")
    ap.add_argument("--train-interval", type=float, default=15,
                    help="训练模式下每轮间隔秒数")
    ap.add_argument("--demo", action="store_true",
                    help="启用 localhost-only 高保真作业演示")
    ap.add_argument("--demo-run-id", default="",
                    help="Dashboard 为本轮生成的公开 run id")
    ap.add_argument("--ready-fd", type=int, default=-1,
                    help=argparse.SUPPRESS)
    args = ap.parse_args()

    demo_capability = os.environ.get(CAPABILITY_ENV, "")
    demo_signing_key = os.environ.get(SIGNING_KEY_ENV, "")
    if args.demo:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", args.demo_run_id):
            ap.error("--demo-run-id 必须是 8-128 位安全字符")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", demo_capability):
            ap.error(
                f"{CAPABILITY_ENV} 必须是 43-128 位高熵安全字符"
            )
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", demo_signing_key):
            ap.error(
                f"{SIGNING_KEY_ENV} 必须是 43-128 位高熵安全字符"
            )
        if hmac.compare_digest(demo_capability, demo_signing_key):
            ap.error("请求 capability 与页面 signing key 必须不同")
        incompatible = (
            args.realistic
            or args.risk_control
            or args.fingerprint
            or args.queue
            or args.randomize_ui
            or args.crowd > 0
            or args.train
        )
        if incompatible:
            ap.error("--demo 不能与 realistic/risk/queue/crowd/train 组合")
        args.risk_control = False
        args.fingerprint = False
        args.queue = False
        args.crowd = 0
        args.randomize_ui = False

    if args.realistic:
        args.risk_control = True
        args.fingerprint = True
        args.randomize_ui = True
        args.queue = True
        args.captcha = "random"
        if args.net_delay == 0:
            args.net_delay, args.net_jitter, args.net_surge = 60, 25, 120
        if args.crowd == 0:
            args.crowd = 3000
        if args.limit_per_id == 0:
            args.limit_per_id = 1

    if args.open_in is None:
        args.open_in = 8 if args.train else 10
    if not math.isfinite(args.open_in):
        ap.error("open_in 必须是有限数值")

    if args.train:
        # 训练记录需要完整到达结果页；虚拟人群仍用于计算分位。
        args.risk_control = False
        args.fingerprint = False
        if args.crowd == 0:
            args.crowd = 3000

    try:
        inventory = parse_inventory(args.inventory)
    except ValueError as exc:
        ap.error(str(exc))

    crowd = Crowd(args.crowd, prepared_frac=args.crowd_prepared,
                  seed=args.crowd_seed) if args.crowd > 0 else None
    queue = Queue(args.queue_rate, args.queue_batch_ms) if args.queue else None

    state = State(args.open_in, inventory, args.pay_timeout,
                  risk_on=args.risk_control, fp_on=args.fingerprint,
                  limit_per_id=args.limit_per_id, crowd=crowd, queue=queue,
                  captcha_mode=args.captcha, train_on=args.train)
    Handler.state = state
    Handler.net = Network(args.net_delay, args.net_jitter, args.net_loss, args.net_surge)
    Handler.layout = Layout(on=args.randomize_ui)
    Handler.demo = args.demo
    Handler.demo_run_id = args.demo_run_id
    Handler.demo_capability = demo_capability
    Handler.demo_signing_key = demo_signing_key
    Handler.demo_store = DemoSubmissionStore(ttl_seconds=120)
    Handler.demo_sessions = {}
    Handler.demo_session_lock = threading.Lock()
    stop = threading.Event()
    if not args.demo:
        threading.Thread(
            target=releaser_loop,
            args=(state, stop),
            daemon=True,
        ).start()
    if args.train:
        threading.Thread(
            target=trainer_loop, daemon=True,
            args=(state, stop, inventory,
                  args.train_interval, args.open_in)).start()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    actual_port = srv.server_address[1]
    Handler.demo_origin = f"http://127.0.0.1:{actual_port}"
    if args.ready_fd >= 0:
        try:
            os.write(
                args.ready_fd,
                json.dumps({"origin": Handler.demo_origin}).encode("utf-8"),
            )
        finally:
            os.close(args.ready_fd)
    snap = state.snapshot()
    print(f"靶场已启动: http://127.0.0.1:{actual_port}")
    print(f"库存: {ateach(snap)}  |  {args.open_in}s 后开售  |  付款超时 {args.pay_timeout}s")
    print(f"行为风控: {'开' if args.risk_control else '关'}   "
          f"设备指纹: {'开' if args.fingerprint else '关'}   "
          f"UI随机化: {'开' if args.randomize_ui else '关'}   "
          f"验证码: {args.captcha}   限购: {args.limit_per_id or '不限'}")
    print(f"网络: 延迟{args.net_delay:.0f}ms 抖动{args.net_jitter:.0f}ms "
          f"拥塞+{args.net_surge:.0f}ms 丢包{args.net_loss:.1%}")
    print(f"排队: {'开(%.0f人/秒)' % args.queue_rate if queue else '关'}   "
          f"虚拟人群: {crowd.describe() if crowd else '无'}")
    if args.train:
        print(f"\n[训练模式] 每 {args.train_interval:.0f}s 自动重开一轮，"
              f"开售前 {args.open_in:.0f}s 倒计时")
        print("  1) 浏览器打开上面地址  2) 先点右上角「点此开启声音提示」")
        print("  3) 听 3/2/1 三声短音踩点，高音响起立刻点票档")
        print("  4) 下单后看成绩卡上的分位，Ctrl+C 结束")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()


def ateach(snap):
    return ", ".join(f"{v['name']}×{v['total']}" for v in snap["tiers"].values())


if __name__ == "__main__":
    main()
