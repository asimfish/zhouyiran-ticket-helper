"""High-fidelity mobile pages for the localhost-only ticket demo."""

import html
import json

from mock_ticketing.demo_profile import ATTENDEES, EVENT, TIERS, UI_VERSION


BASE_CSS = """
*{box-sizing:border-box}
html,body{margin:0;width:100%;height:100%;background:#e9e9ed;color:#191919;
font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif}
body{display:flex;justify-content:center;overflow:hidden}
#demo-root{position:relative;width:390px;height:844px;overflow:hidden;background:#f6f6f8}
.status{height:30px;padding:10px 17px 0;background:#fff;display:flex;
justify-content:space-between;font-size:11px;font-weight:700}
.topbar{height:52px;padding:0 16px;background:#fff;display:flex;align-items:center;
justify-content:space-between;border-bottom:1px solid #f1f1f1}
.topbar b{font-size:16px}.back{font-size:30px;font-weight:300}.dots{letter-spacing:3px}
.watermark{position:absolute;z-index:30;right:-35px;top:90px;width:145px;padding:5px 0;
transform:rotate(35deg);text-align:center;background:rgba(24,24,24,.82);color:#fff;
font-size:9px;font-weight:800;letter-spacing:1px;pointer-events:none}
.card{margin:10px 12px;padding:14px;background:#fff;border-radius:12px}
.row{display:flex;align-items:center;justify-content:space-between;gap:10px}
.muted{color:#8c8c8c;font-size:11px}.pink{color:#ff1268}
.pill{display:inline-block;padding:3px 7px;border:1px solid #ddd;border-radius:5px;
font-size:9px}.notice{padding:10px;border-radius:8px;background:#fff6df;color:#9c5b08;
font-size:10px}.primary{border:0;border-radius:24px;background:linear-gradient(90deg,#ff1268,#ff4d8b);
color:#fff;font-weight:800;font-size:14px;box-shadow:0 5px 14px rgba(255,18,104,.24)}
.primary:disabled{background:#d6d6da;color:#fff;box-shadow:none}
.demo-note{position:absolute;z-index:25;left:10px;top:88px;padding:5px 8px;
border-radius:12px;background:#fff0f6;color:#a4134d;font-size:9px;font-weight:800}
.guard-warning{display:none;position:absolute;z-index:50;left:12px;right:12px;top:112px;
padding:9px 12px;border-radius:8px;background:rgba(20,20,25,.9);color:#fff;
text-align:center;line-height:1.5;font-size:10px;pointer-events:none}
"""


def _safe(value):
    return html.escape(str(value), quote=True)


def _page(title, meta, content, script=""):
    attrs = {
        "data-demo-signature": meta["signature"],
        "data-demo-run-id": meta["run_id"],
        "data-demo-session": meta["session_id"],
        "data-demo-path": meta["path"],
        "data-ui-version": UI_VERSION,
        "data-page-kind": meta["page_kind"],
    }
    attr_text = " ".join(f'{key}="{_safe(value)}"' for key, value in attrs.items())
    viewport_check = """
<script>
const root=document.getElementById('demo-root');
const mismatch=window.innerWidth!==390||window.innerHeight!==844||
  Math.abs(window.devicePixelRatio-1)>0.01;
if(mismatch){document.getElementById('guard-warning').style.display='block';}
</script>
"""
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>{_safe(title)}</title><style>{BASE_CSS}</style></head>
<body><main id="demo-root" {attr_text}>
<div class="watermark">LOCAL DEMO</div>
<div class="demo-note">本地教学仿真</div>
<div id="guard-warning" class="guard-warning">当前视口与 390×844 / DPR 1 演示基准不同；
可人工预览，但坐标 Agent 会拒绝执行。</div>
<div class="status"><span>09:41</span><span>5G　▰▰▰　86%</span></div>
{content}</main>{viewport_check}{script}</body></html>"""


def render_event(snapshot, meta):
    is_open = bool(snapshot["open"])
    disabled = "" if is_open else " disabled"
    button_text = "立即购买" if is_open else "即将开售"
    content = f"""
<div class="topbar"><span class="back">‹</span><b>演出详情</b><span class="dots">•••</span></div>
<section style="height:220px;padding:25px 20px;display:flex;gap:17px;color:#fff;
background:linear-gradient(120deg,#361229,#8b3567 58%,#271b48)">
  <div style="width:112px;height:158px;border-radius:8px;flex:0 0 112px;
  display:flex;flex-direction:column;align-items:center;justify-content:center;
  background:linear-gradient(155deg,#ff9ac5,#b22167 48%,#29173f);
  box-shadow:0 9px 24px rgba(0,0,0,.34);text-align:center">
    <strong style="font-size:18px;line-height:1.5">周翊然<br>生日会</strong>
    <span style="font-size:9px;margin-top:8px;opacity:.82">2026 · LOCAL DEMO</span>
  </div>
  <div><h2 style="font-size:17px;line-height:1.55;margin:5px 0 13px">{_safe(EVENT["title"])}</h2>
  <p style="font-size:11px;opacity:.8">艺人生日会 · 沉浸互动</p>
  <span class="pill">条件退</span> <span class="pill">实名制</span></div>
</section>
<section class="card"><div class="row"><b>{_safe(EVENT["date"])}</b><span>›</span></div>
<p class="muted">{_safe(EVENT["city"])} · {_safe(EVENT["venue"])}</p></section>
<section class="card"><div class="row"><b>开售时间</b><b class="pink">{_safe(EVENT["sale_label"])}</b></div>
<div class="notice" style="margin-top:12px">已预约 38.6 万人 · 开售前将发送提醒</div></section>
<section class="card"><b>购票须知</b><p class="muted">每笔订单限购 1 张 · 一票一证 · 入场须携带有效身份证件</p></section>
<div style="position:absolute;left:0;right:0;bottom:0;height:78px;padding:16px;
display:flex;gap:12px;align-items:center;background:#fff;border-top:1px solid #eee">
  <div style="width:70px;text-align:center;color:#777;font-size:10px">♡<br>想看</div>
  <button id="buy" class="primary" style="position:absolute;left:192px;top:16px;
  width:182px;height:46px"{disabled}>{button_text}</button>
</div>"""
    script = """
<script>
const buy=document.getElementById('buy');
async function refreshSale(){
  try{
    const response=await fetch('/api/state',{cache:'no-store',credentials:'same-origin'});
    const state=await response.json();
    buy.disabled=!state.open;
    buy.textContent=state.open?'立即购买':'即将开售';
  }catch(_error){buy.disabled=true;}
}
buy.addEventListener('click',()=>{if(!buy.disabled)location.href='/demo/select';});
refreshSale();setInterval(refreshSale,100);
</script>"""
    return _page("演出详情", meta, content, script)


def render_select(snapshot, meta):
    tier_cards = []
    positions = {
        "vip": (16, 203),
        "front": (205, 203),
        "back": (16, 276),
    }
    for key in ("vip", "front", "back"):
        remaining = snapshot["tiers"].get(key, {}).get("remaining", 0)
        sold = remaining <= 0
        left, top = positions[key]
        status = "售罄" if sold else ("余票紧张" if remaining <= 2 else "可购买")
        tier_cards.append(f"""
<button class="tier" data-tier="{key}" data-sold="{'1' if sold else '0'}"
 style="position:absolute;left:{left}px;top:{top}px;width:169px;height:60px;
 border:1px solid {'#e3e3e3' if sold else '#d9d9d9'};border-radius:8px;
 background:{'#f5f5f5' if sold else '#fff'};text-align:left;padding:8px;
 color:{'#aaa' if sold else '#222'}" {'disabled' if sold else ''}>
 <b>¥{TIERS[key]["price"]} {TIERS[key]["name"]}</b><br>
 <span style="font-size:9px">{status}</span></button>""")
    content = f"""
<div class="topbar"><span class="back">‹</span><b>选择场次票档</b><span class="dots">•••</span></div>
<div style="position:absolute;left:0;right:0;top:82px;bottom:0;background:#fff;
border-radius:20px 20px 0 0;padding:22px 16px">
  <b>选择场次</b>
  <button id="date" style="position:absolute;left:16px;top:106px;width:234px;height:44px;
  border:1px solid #ff1268;border-radius:7px;background:#fff2f7;color:#ff1268">
  {_safe(EVENT["date"])}</button>
  <b style="position:absolute;left:16px;top:178px">选择票档</b>
  {''.join(tier_cards)}
  <div class="notice" style="position:absolute;left:16px;right:16px;top:438px">
  首选售罄时，坐标 Agent 将按配置切换下一票档。</div>
  <div class="row" style="position:absolute;left:16px;right:16px;top:522px">
  <span><b>数量</b><br><span class="muted">每单限购 1 张</span></span><b>−　1　＋</b></div>
  <button id="confirm" class="primary" disabled style="position:absolute;left:16px;
  bottom:16px;width:358px;height:46px">确定</button>
</div>"""
    script = """
<script>
let selected='';
const confirmButton=document.getElementById('confirm');
document.querySelectorAll('.tier').forEach(button=>{
  button.addEventListener('click',()=>{
    if(button.dataset.sold==='1')return;
    document.querySelectorAll('.tier').forEach(item=>{
      item.style.borderColor='#d9d9d9';item.style.background='#fff';
    });
    button.style.borderColor='#ff1268';button.style.background='#fff2f7';
    selected=button.dataset.tier;confirmButton.disabled=false;
  });
});
confirmButton.addEventListener('click',()=>{
  if(selected)location.href='/demo/confirm?tier='+encodeURIComponent(selected);
});
</script>"""
    return _page("选择场次票档", meta, content, script)


def render_confirm(snapshot, meta, tier):
    attendee = ATTENDEES["demo-attendee-001"]
    tier_info = TIERS[tier]
    tier_json = json.dumps(tier, ensure_ascii=False)
    content = f"""
<div class="topbar"><span class="back">‹</span><b>确认订单</b><span class="dots">•••</span></div>
<section class="card" style="margin-top:18px;background:linear-gradient(135deg,#fff2f7,#fff)">
  <b>{_safe(EVENT["title"])}</b><p class="muted">{_safe(EVENT["date"])} · {_safe(EVENT["venue"])}</p>
  <div class="row"><b>¥{tier_info["price"]} {tier_info["name"]}</b><b>× 1</b></div>
</section>
<section style="position:absolute;left:16px;right:16px;top:225px"><div class="row">
  <b>选择观演人</b><span class="muted pink">限选 1 人</span></div>
  <button id="attendee" style="position:absolute;left:0;top:27px;width:358px;height:83px;
  padding:12px;border:1px solid #ddd;border-radius:9px;background:#fff;text-align:left">
  <b>{_safe(attendee["name"])}</b><br><span class="muted">身份证 {_safe(attendee["masked_id"])}</span>
  <span id="attendee-check" style="float:right;font-size:20px;color:#bbb">○</span></button>
</section>
<section class="card" style="position:absolute;left:0;right:0;top:370px">
  <div class="row"><b>配送方式</b><span class="muted">电子票 ›</span></div>
  <div class="row" style="margin-top:20px"><b>票款</b><span>¥{tier_info["price"]}.00</span></div>
</section>
<button id="terms" style="position:absolute;left:16px;top:695px;width:358px;height:40px;
border:0;background:transparent;text-align:left;color:#777;font-size:10px">
<span id="terms-check" style="font-size:18px;color:#bbb">○</span>
我已阅读并同意《本地仿真订票条款》</button>
<div style="position:absolute;left:0;right:0;bottom:0;height:78px;background:#fff;
border-top:1px solid #eee;padding:16px">
  <span class="muted">合计</span> <b class="pink" style="font-size:20px">¥{tier_info["price"]}</b>
  <button id="submit" class="primary" disabled style="position:absolute;left:224px;
  top:16px;width:150px;height:46px">提交订单</button>
</div>"""
    script = f"""
<script>
const RUN_ID=document.getElementById('demo-root').dataset.demoRunId,TIER={tier_json};
let attendee=false,terms=false,busy=false,pendingSubmission=null;
const submitButton=document.getElementById('submit');
function update(){{submitButton.disabled=!(attendee&&terms)||busy;}}
document.getElementById('attendee').addEventListener('click',()=>{{
 attendee=!attendee;document.getElementById('attendee-check').textContent=attendee?'●':'○';
 document.getElementById('attendee-check').style.color=attendee?'#ff1268':'#bbb';update();
}});
document.getElementById('terms').addEventListener('click',()=>{{
 terms=!terms;document.getElementById('terms-check').textContent=terms?'●':'○';
 document.getElementById('terms-check').style.color=terms?'#ff1268':'#bbb';update();
}});
submitButton.addEventListener('click',async()=>{{
 if(submitButton.disabled)return;busy=true;update();submitButton.textContent='提交中…';
 try{{
  const headers={{'Content-Type':'application/json'}};
  if(!pendingSubmission){{
   const preparedResponse=await fetch('/api/demo/prepare',{{
    method:'POST',headers,credentials:'same-origin',
    body:JSON.stringify({{run_id:RUN_ID,tier:TIER,attendee_id:'demo-attendee-001',
     quantity:1,terms_accepted:true}})
   }});
   const prepared=await preparedResponse.json();
   if(!preparedResponse.ok)throw new Error(prepared.error||'prepare failed');
   pendingSubmission=prepared;
  }}else{{
   const knownResponse=await fetch('/api/demo/submissions/'+
    encodeURIComponent(pendingSubmission.submission_id),{{
     credentials:'same-origin',cache:'no-store'
    }});
   if(knownResponse.ok){{
    const known=await knownResponse.json();
    if(['succeeded','failed','expired'].includes(known.state)){{
     location.href='/demo/result?submission_id='+
      encodeURIComponent(pendingSubmission.submission_id);return;
    }}
   }}
  }}
  const submittedResponse=await fetch('/api/demo/submit',{{
   method:'POST',headers,credentials:'same-origin',
   body:JSON.stringify({{run_id:RUN_ID,
    submission_id:pendingSubmission.submission_id,
    token:pendingSubmission.token}})
  }});
  const submitted=await submittedResponse.json();
  if(!submittedResponse.ok&&submitted.state!=='failed')
   throw new Error(submitted.error||'submit failed');
  location.href='/demo/result?submission_id='+
   encodeURIComponent(pendingSubmission.submission_id);
 }}catch(error){{busy=false;update();submitButton.textContent='重试提交';
  document.getElementById('submit-error').textContent=error.message;}}
}});
</script><div id="submit-error" style="display:none"></div>"""
    return _page("确认订单", meta, content, script)


def render_result(record, meta):
    succeeded = record and record.get("state") == "succeeded"
    title = "本地库存已预占" if succeeded else "本地提交未成功"
    detail = (
        f"Mock 订单号：{_safe(record.get('order_id'))}"
        if succeeded
        else _safe((record or {}).get("reason") or "未找到提交结果")
    )
    content = f"""
<div class="topbar"><span class="back">‹</span><b>提交结果</b><span class="dots">•••</span></div>
<section class="card" style="margin-top:170px;padding:32px;text-align:center">
  <div style="width:64px;height:64px;margin:0 auto 18px;border-radius:50%;
  display:grid;place-items:center;background:{'#e7fff2' if succeeded else '#fff1f1'};
  color:{'#13a05f' if succeeded else '#d63b3b'};font-size:32px">{'✓' if succeeded else '!'}</div>
  <h2>{title}</h2><p class="muted">{detail}</p>
  <div class="notice" style="margin-top:22px">这是本地 Mock 结果，不代表真实购票或付款。</div>
</section>"""
    return _page("提交结果", meta, content)


def render_challenge(meta):
    content = """
<div class="topbar"><span class="back">‹</span><b>人工验证</b><span class="dots">•••</span></div>
<section class="card" style="margin-top:210px;text-align:center;padding:30px">
<h2>需要人工完成验证</h2><p class="muted">坐标演示 Agent 不处理任何挑战或验证码。</p>
</section>"""
    return _page("人工验证", meta, content)
