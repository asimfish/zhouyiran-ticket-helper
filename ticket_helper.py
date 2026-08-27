#!/usr/bin/env python3
"""票务开售准备工具（zero-dependency）

命令：
  1. time      —— 用网络时间校准本地时钟，算出「本地钟差」，抢票不靠不准的本地表
  2. countdown —— 校准后的毫秒级倒计时，到点用最醒目的方式提醒你「现在点」
  3. monitor   —— 温和地(默认 5 分钟一次)看官方搜索页里有没有出现「周翊然 生日会」，
                  命中就用系统通知提醒你去看，属于「开票提醒」性质
  4. checklist —— 打印一份实操备战清单
  5. plan      —— 开售 T-0 决策卡：票档优先级点击顺序 + 多执行位并行分工
  6. selfcheck —— 开票前账号自检，逐项 y/n，指出还缺什么以及怎么补
  7. watchlist —— 官方信息监控清单 + 按时间线的监控节奏

实现范围：
  - 使用网络时间源、公开搜索页、终端输出、系统通知和声音提示
  - 不包含浏览器控制、页面选择器、登录状态管理或交易接口
"""

import argparse
import email.utils
import json
import platform
import random
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))  # 中国标准时间，无夏令时，固定 UTC+8
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")

def _get_json(url, timeout=6):
    """GET 一个 JSON 接口，返回 (dict, rtt秒)。失败返回 None。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            t1 = time.time()
            body = resp.read().decode("utf-8", "ignore")
        return json.loads(body), (t1 - t0)
    except Exception:
        return None


def _fetch_taobao_time(timeout=6):
    """阿里毫秒时间戳（大麦同生态、抢购专用、不缓存）。返回 (epoch秒, rtt)。"""
    r = _get_json("https://api.m.taobao.com/rest/api3.do?api=mtop.common.getTimestamp", timeout)
    if not r:
        return None
    try:
        return int(r[0]["data"]["t"]) / 1000.0, r[1]
    except Exception:
        return None


def _fetch_suning_time(timeout=6):
    """苏宁毫秒时间戳（抢购常用，不缓存）。返回 (epoch秒, rtt)。"""
    r = _get_json("https://f.m.suning.com/api/ct.do", timeout)
    if not r:
        return None
    try:
        return int(r[0]["currentTime"]) / 1000.0, r[1]
    except Exception:
        return None


def _fetch_worldtime(timeout=6):
    """worldtimeapi（NTP 精度，毫秒）。返回 (epoch秒, rtt)。"""
    r = _get_json("https://worldtimeapi.org/api/timezone/Asia/Shanghai", timeout)
    if not r:
        return None
    try:
        return float(r[0]["unixtime"]), r[1]
    except Exception:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # 不跟随跳转，避免落到被 CDN 缓存的静态页读到过期 Date


_no_redirect_opener = urllib.request.build_opener(_NoRedirect)


def _fetch_server_date(url, timeout=6):
    """读边缘节点的 Date 头（不跟随跳转，类似 curl -I，避免缓存页的过期时间）。
    仅精确到「秒」，作为最后兜底。返回 (epoch秒, rtt)。"""
    req = urllib.request.Request(url, method="HEAD", headers={
        "User-Agent": UA, "Cache-Control": "no-cache"})
    t0 = time.time()
    date_hdr = None
    try:
        with _no_redirect_opener.open(req, timeout=timeout) as resp:
            t1 = time.time()
            date_hdr = resp.headers.get("Date")
    except urllib.error.HTTPError as e:  # 3xx 被拦下时仍可读到新鲜 Date
        t1 = time.time()
        date_hdr = e.headers.get("Date")
    except Exception:
        return None
    if not date_hdr:
        return None
    try:
        server_dt = email.utils.parsedate_to_datetime(date_hdr)
    except Exception:
        return None
    if server_dt.tzinfo is None:
        server_dt = server_dt.replace(tzinfo=timezone.utc)
    return server_dt.timestamp(), (t1 - t0)


def measure_offset(url, samples=5):
    """按可靠性顺序尝试多个时间源，返回 (offset秒, 源名称)。
    offset = 服务器时间 - 本地时间。全失败返回 (None, None)。"""
    def collect(fetcher):
        vals = []
        for _ in range(samples):
            local_before = time.time()
            r = fetcher()
            if r is None:
                continue
            server_ts, rtt = r
            local_mid = local_before + rtt / 2.0
            vals.append(server_ts - local_mid)
            time.sleep(0.2)
        return vals

    sources = [
        (_fetch_taobao_time, "阿里毫秒接口"),
        (_fetch_suning_time, "苏宁毫秒接口"),
        (_fetch_worldtime, "worldtimeapi"),
        (lambda: _fetch_server_date(url), f"{url} 的Date头(仅秒级)"),
    ]
    for fetcher, name in sources:
        offsets = collect(fetcher)
        if len(offsets) >= 2:
            offsets.sort()
            return offsets[len(offsets) // 2], name
    return None, None


def now_corrected(offset):
    return datetime.fromtimestamp(time.time() + offset, CST)


def cmd_time(args):
    print("正在校准网络时间 …")
    offset, source = measure_offset(args.url, args.samples)
    if offset is None:
        print("校准失败：网络不通或接口被限。检查网络后重试。")
        return 1
    print(f"时间源：{source}")
    local = datetime.now(CST)
    server = now_corrected(offset)
    print(f"本地时间   : {local:%Y-%m-%d %H:%M:%S.%f}"[:-3])
    print(f"网络时间   : {server:%Y-%m-%d %H:%M:%S.%f}"[:-3])
    sign = "快" if offset < 0 else "慢"
    print(f"本地钟差   : 本地比网络{sign} {abs(offset)*1000:.0f} 毫秒")
    print("提示：开票以平台服务器时间为准。抢票时以「网络时间」这一行为准，别看电脑右上角。")
    return 0


def _notify(title, message):
    """尽量用系统通知；失败就退回终端响铃+打印。"""
    try:
        if platform.system() == "Darwin":
            script = (
                "on run argv\n"
                "display notification (item 2 of argv) "
                "with title (item 1 of argv) sound name \"Ping\"\n"
                "end run"
            )
            subprocess.run(
                ["osascript", "-e", script, str(title), str(message)],
                check=False,
            )
    except Exception:
        pass
    sys.stdout.write("\a")  # 终端响铃
    sys.stdout.flush()


def cmd_countdown(args):
    try:
        target = datetime.strptime(args.at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
    except ValueError:
        print('时间格式错误。示例： --at "2026-11-10 20:00:00"（按北京时间）')
        return 1

    print("校准中 …")
    offset, source = measure_offset(args.url, args.samples)
    if offset is None:
        print("校准失败，改用未校准的本地时钟（精度会差）。检查网络后重试。")
        offset = 0.0
    else:
        sign = "快" if offset < 0 else "慢"
        print(f"校准完成（{source}）：本地比网络{sign} {abs(offset)*1000:.0f} 毫秒，已计入倒计时。")

    print(f"目标开售：{target:%Y-%m-%d %H:%M:%S}（北京时间）")
    print("倒计时开始，Ctrl+C 退出。到 0 秒时会强提醒——请手动点『立即购买』。\n")

    fired = set()
    milestones = {60: "还剩 60 秒：确认已选好场次/票档/观演人，停在下单页！",
                  30: "还剩 30 秒：手指放在『立即购买』上。",
                  10: "还剩 10 秒！",
                  5: "5 秒！", 4: "4 秒", 3: "3 秒", 2: "2 秒", 1: "1 秒"}
    try:
        while True:
            remaining = (target - now_corrected(offset)).total_seconds()
            if remaining <= 0:
                break
            for sec, msg in milestones.items():
                if remaining <= sec and sec not in fired:
                    fired.add(sec)
                    print("\n>>> " + msg)
                    if sec in (60, 10):
                        _notify("票务开售倒计时", msg)
            h = int(remaining // 3600)
            m = int((remaining % 3600) // 60)
            s = remaining % 60
            sys.stdout.write(f"\r距开售 {h:02d}:{m:02d}:{s:06.3f}  ")
            sys.stdout.flush()
            time.sleep(0.05)
    except KeyboardInterrupt:
        print("\n已退出倒计时。")
        return 0

    print("\n\n========== 开售！现在点『立即购买』！ ==========")
    for _ in range(3):
        _notify("票务开售", "开售了！立即点『立即购买』！")
        time.sleep(0.4)
    return 0


def cmd_monitor(args):
    """温和轮询官方移动端搜索页，命中关键词就通知。best-effort：
    平台是 JS 单页应用，纯 HTML 里未必含关键词；请把大麦 App 的『想看/开票提醒』作为主渠道，
    本命令只作补充。默认间隔 300s，带随机抖动，避免频繁请求。"""
    keyword = args.keyword
    search_url = "https://search.damai.cn/search.html?keyword=" + urllib.parse.quote(keyword)
    print(f"开始监控：关键词「{keyword}」，约每 {args.interval}s 看一次。Ctrl+C 停止。")
    print(f"（主渠道请用大麦 App 搜索『周翊然』并点『开票提醒/想看』）\n")
    hit_once = False
    try:
        while True:
            stamp = datetime.now(CST).strftime("%H:%M:%S")
            found = False
            try:
                req = urllib.request.Request(search_url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    html = resp.read().decode("utf-8", "ignore")
                # 收紧条件：必须同时出现「周翊然」和「生日会」，降低误报
                if ("周翊然" in html) and ("生日会" in html):
                    found = True
            except Exception as e:
                print(f"[{stamp}] 请求异常（忽略，继续）：{e}")
            if found and not hit_once:
                hit_once = True
                msg = f"搜索页出现「{keyword}」相关内容，快去大麦 App 确认是否开票！"
                print(f"[{stamp}] 命中！{msg}")
                _notify("票务信息监控", msg)
            else:
                print(f"[{stamp}] 暂无（{'已命中过' if hit_once else '未命中'}）。")
            time.sleep(args.interval + random.uniform(0, args.interval * 0.3))
    except KeyboardInterrupt:
        print("\n已停止监控。")
    return 0


CHECKLIST = """
========== 周翊然生日会 抢票备战清单 ==========

【提前几周就要做（信息一出就抢时间已经来不及准备账号了）】
  □ 关注官方：微博 @周翊然Studio、@周翊然官方粉丝后援会、周翊然超话；开开票提醒
  □ 确认平台：大概率大麦(damai)，也可能猫眼/票星球——官宣后第一时间确认
  □ 平台账号实名认证做好（一般强实名，一人一证一票）
  □ 提前把「常用观演人」都添加并实名绑定（你自己+可能一起去的人）
  □ 收货/取票信息、身份证号填好存好
  □ 支付方式：绑好并开通『免密支付/先用后付』，别到付款那步才输密码
  □ App 更新到最新版，登录状态保持在线

【开票前一天 / 当天】
  □ 用本工具 time 校准，确认本地钟差
  □ 网络：优先手机 4G/5G 数据网 + 备用 WiFi 同时准备（有的场次移动端更快）
  □ 多设备：手机 App + 另一台设备/网页 同时守；不同设备用不同网络
  □ 想清楚：目标场次、票档、备选票档（贵的/便宜的都想好，秒选）
  □ 提前进入到该演出详情页，反复刷新到最接近开售

【开售那一刻】
  □ 用本工具 countdown 卡秒，到 0 秒手动点『立即购买』
  □ 第一次没抢到别关页面：马上重试 / 换票档 / 刷回流

【没抢到怎么办（回流票）】
  □ 开票后 15 分钟内、以及付款超时(通常 15 min)节点，常有回流票放出——蹲这几个点
  □ 大麦『缺票登记 / 候补』功能打开
  □ 官方后续常加场或补票，持续盯官博

执行顺序：账号与观演人准备 → 网络校时 → 票档优先级确认 → 倒计时就位 → 回流节点复查。
"""


def cmd_checklist(args):
    print(CHECKLIST)
    return 0


def cmd_plan(args):
    """开售 T-0 决策卡：生成票档点击顺序与多执行位分工。"""
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    if not tiers:
        tiers = ["VIP", "前排", "后排"]
    devices = max(1, args.devices)

    print("\n========== 开售 T-0 决策卡 ==========")
    print(f"票档优先级：{' > '.join(tiers)}")
    print(f"可用『人手/设备』：{devices} 套（每套需各自实名、各用各账号/购票人）\n")

    print("【单套设备的点击顺序（背熟，开售不犹豫）】")
    seq = " → ".join([f"点{t}" for t in tiers])
    print(f"  开售瞬间：{seq}")
    print("  规则：某档进不去/秒没，立刻退回列表点下一档；任一档进了下单页就先拍下（一人一证一票，拍下即锁）。\n")

    if devices >= 2:
        print("【多执行位并行分工】")
        for i in range(devices):
            primary = tiers[min(i, len(tiers) - 1)]
            rest = [t for t in tiers if t != primary]
            fb = ("，失败转 " + " → ".join(rest)) if rest else ""
            who = "你(手机App)" if i == 0 else f"第{i+1}位/设备{i+1}"
            print(f"  {who:<14}→ 主抢 {primary}{fb}")
        print("  每个执行位绑定独立账号、实名信息和目标票档，避免重复决策。\n")
    else:
        print("【单执行位策略】")
        print("  按票档优先级依次尝试；进入任一可提交页面后停止切换。\n")

    print("【回流票时间线（没抢到就蹲这几个点）】")
    print("  T+0~30s     第一波售罄")
    print("  T+15min     付款超时订单释放（第一波回流）—— 重点蹲，成功率最高")
    print("  T+30/45min  后续零星回流，反复刷")
    print("  之后        官方常加场/补票，持续盯官博\n")

    print("【开售前把这些设好，卡秒才有意义】")
    print("  - countdown 卡秒；免密支付开好；观演人提前实名绑定；只需在下单页点『立即购买』。")
    print("  - 每套设备用不同网络（一个数据网、一个 WiFi），别都挤同一个 WiFi。\n")
    return 0


# (问题, 是否必须, 没做的话怎么补)
SELFCHECK_ITEMS = [
    ("平台账号已完成实名认证？", True,
     "去 App「我的-账号设置-实名认证」做完。没实名，开售那一刻直接卡死。"),
    ("所有可能的观演人都已添加并实名绑定？", True,
     "去「我的-观演人管理」把你和同行人的身份信息全部加好。开售时现填百分百来不及。"),
    ("已绑定支付方式并开通免密支付/先用后付？", True,
     "去支付设置开通免密。手动输密码那几秒，票就没了。"),
    ("App 已更新到最新版、且当前是登录状态？", True,
     "现在就更新+登录。开售前弹更新或要求重新登录是经典翻车点。"),
    ("已知道确切开票时间（精确到分）？", True,
     "官宣后确认到分钟，然后用 countdown --at 卡秒。不确定时间，其他准备都白费。"),
    ("已对该演出开启「想看/开票提醒」？", False,
     "去大麦搜「周翊然」，对相关演出点「想看」，平台会推开票通知。"),
    ("已准备两套网络（手机数据网 + WiFi）？", False,
     "开售瞬间主网卡顿就立刻切另一套，别都挤同一个 WiFi。"),
    ("已想好主选票档 + 备选票档（能秒选）？", False,
     "先跑 plan 生成点击顺序并背熟，开售时不做决策、只执行。"),
    ("已约好同行的人，各自实名、各用各账号？", False,
     "运行 plan --devices N 生成各执行位的主选与回退票档。"),
    ("知道 T+15 分钟是回流票重点时段？", False,
     "第一波没抢到别走，付款超时订单会在约 15 分钟释放，那波成功率很高。"),
]


def cmd_selfcheck(args):
    print("\n========== 开票前账号自检 ==========")
    print("逐项回答 y/n（直接回车 = 未完成）\n")
    missing_critical, missing_nice, done = [], [], 0
    total = len(SELFCHECK_ITEMS)
    for i, (question, critical, fix) in enumerate(SELFCHECK_ITEMS, 1):
        tag = "必须" if critical else "建议"
        try:
            ans = input(f"[{i}/{total}]({tag}) {question} ").strip().lower()
        except EOFError:
            ans = ""
        if ans in ("y", "yes", "是"):
            done += 1
        else:
            (missing_critical if critical else missing_nice).append((question, fix))

    print(f"\n—— 自检结果：{done}/{total} 项就绪 ——\n")
    if missing_critical:
        print("【必须补齐，否则开售基本没戏】")
        for q, fix in missing_critical:
            print(f"  ✗ {q}\n      → {fix}")
        print()
    if missing_nice:
        print("【建议补齐，直接影响成功率】")
        for q, fix in missing_nice:
            print(f"  · {q}\n      → {fix}")
        print()
    if not missing_critical and not missing_nice:
        print("全部就绪。开售当天只剩两件事：countdown 卡秒 + 按 plan 的顺序点。\n")
    elif not missing_critical:
        print("硬性条件都齐了，把上面的建议项补完就很稳了。\n")
    return 0


WATCHLIST = """
========== 官方信息监控清单 ==========
目标：生日会一官宣就在 10 分钟内知道（而不是第二天刷到别人晒票）。

【第一梯队：官宣一定最先出现在这里】
  · 微博 @周翊然Studio（工作室官微，行程/活动官宣主渠道）
      https://weibo.com/n/周翊然Studio
  · 微博 @周翊然官方粉丝后援会（常同步转发+补充购票细则）
  · 微博「周翊然」超话（粉丝会第一时间搬运，往往比你自己刷更快）
      操作：这两个号都点「特别关注」，开推送；超话设为常去

【第二梯队：售票平台】
  · 大麦 App：搜「周翊然」→ 对相关演出点「想看 / 开票提醒」（最可能的平台）
      https://www.damai.cn
  · 猫眼演出 / 票星球：同样搜一遍并关注（备选平台）
      操作：三个平台都提前注册+实名，别等确定了才注册

【第三梯队：兜底】
  · 本工具：python3 ticket_helper.py monitor  （每 5 分钟看一次公开搜索页，会漏报，只作补充）
  · 场馆官方公众号 / 主办方微博（官宣后才知道是谁，届时补关注）

【监控节奏（按今年时间线）】
  · 现在 ~ 10 月中：低频。每周看一眼官微即可，重点是把账号实名/观演人/免密支付备齐。
  · 10 月下旬起：调高频率。生日会一般活动前 2~4 周官宣，这是窗口期。
  · 官宣当天：立刻确认「平台 / 开票时间(精确到分) / 票档价格 / 场馆场次 / 限购规则」
      —— 这 5 项发我，我帮你出分钟级作战方案。
  · 开票前 1 天：跑 selfcheck 自检 + time 校准。
  · 开票当天：countdown 卡秒 + plan 按序点 + T+15min 蹲回流。

"""


def cmd_watchlist(args):
    print(WATCHLIST)
    return 0


def main():
    p = argparse.ArgumentParser(description="票务开售准备工具")
    sub = p.add_subparsers(dest="cmd")

    default_url = "https://www.damai.cn"

    pt = sub.add_parser("time", help="校准网络时间，查看本地钟差")
    pt.add_argument("--url", default=default_url)
    pt.add_argument("--samples", type=int, default=5)
    pt.set_defaults(func=cmd_time)

    pc = sub.add_parser("countdown", help="校准后毫秒级倒计时到开售时刻")
    pc.add_argument("--at", required=True, help='开售时间，北京时间，如 "2026-11-10 20:00:00"')
    pc.add_argument("--url", default=default_url)
    pc.add_argument("--samples", type=int, default=5)
    pc.set_defaults(func=cmd_countdown)

    pm = sub.add_parser("monitor", help="温和监控搜索页是否出现相关活动")
    pm.add_argument("--keyword", default="周翊然 生日会")
    pm.add_argument("--interval", type=int, default=300, help="轮询间隔秒，默认300")
    pm.set_defaults(func=cmd_monitor)

    pl = sub.add_parser("checklist", help="打印备战清单")
    pl.set_defaults(func=cmd_checklist)

    pp = sub.add_parser("plan", help="生成开售T-0决策卡（票档优先级+多执行位分工）")
    pp.add_argument("--tiers", default="VIP,前排,后排", help='优先级，逗号分隔，如 "VIP,前排,后排"')
    pp.add_argument("--devices", type=int, default=1, help="可用人手/设备套数（各自实名各自账号）")
    pp.set_defaults(func=cmd_plan)

    ps = sub.add_parser("selfcheck", help="开票前账号自检（交互式，逐项 y/n）")
    ps.set_defaults(func=cmd_selfcheck)

    pw = sub.add_parser("watchlist", help="官方信息监控清单 + 监控节奏")
    pw.set_defaults(func=cmd_watchlist)

    args = p.parse_args()
    if not getattr(args, "cmd", None):
        p.print_help()
        print("\n先跑：python3 ticket_helper.py checklist")
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
