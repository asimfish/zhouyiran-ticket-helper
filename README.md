# 票务开售准备与 GUI Agent 仿真系统

该仓库包含命令行准备工具、本地票务靶场、GUI agent、性能基准和连续训练模式。各组件可独立运行，也可组合成完整的定时开售实验流水线。

## 组件

| 组件 | 入口 | 功能 |
|---|---|---|
| 开售准备工具 | `ticket_helper.py` | 网络校时、倒计时、公开信息监控、账号自检、票档决策卡 |
| 作业演示控制台 | `testbed/demo_dashboard.py` | 一键启动高保真移动 Mock、坐标 Agent、实时轨迹与截图 |
| Mock 票务服务 | `testbed/mock_ticketing/server.py` | 定时开售、库存原子占用、排队、挑战校验、订单与付款超时回流 |
| 旧 benchmark Agent | `testbed/gui_agent/agent.py` | 仅供仓库本地仿真实验；强制精确 loopback 与零外联 |
| 安全坐标 Agent | `testbed/gui_agent/coords.py` | 仅操作本轮签名 localhost 页面，完成固定坐标购票演示 |
| Benchmark | `testbed/bench/` | 感知模式对照、并发竞争、仿真层消融和分位测量 |
| 连续训练模式 | `server.py --train` | 音频倒计时、成绩卡、分位统计和自动重开 |

`ticket_helper.py` 使用 Python 标准库。GUI agent 与截图生成使用 Playwright、Pillow 和 NumPy。

## 命令行工具

```bash
cd /Users/liyufeng/Desktop/research/zhouyiran_ticket_helper
python3 ticket_helper.py --help

python3 ticket_helper.py watchlist
python3 ticket_helper.py checklist
python3 ticket_helper.py plan --tiers "VIP,前排,后排" --devices 3
python3 ticket_helper.py selfcheck
python3 ticket_helper.py time
python3 ticket_helper.py countdown --at "2026-11-10 20:00:00"
python3 ticket_helper.py monitor
```

核心实现：

- `time` / `countdown` 从多个毫秒时间接口采样，以 RTT 中点估计服务端时间，并使用 HTTP `Date` 作为后备数据源。
- `countdown` 在 T-60s、T-30s、T-10s 和最后 5 秒发出终端、系统通知与声音提示。
- `monitor` 默认每 5 分钟读取公开搜索结果，同时匹配“周翊然”和“生日会”后触发通知。
- `plan` 根据票档优先级与执行位数量生成固定决策顺序。
- `selfcheck` 逐项记录账号、观演人、支付方式、登录状态、网络和设备准备结果。

命令行工具负责时间、信息和通知，不包含浏览器点击或交易接口。

## 作业一键演示

首次运行前由使用者安装演示依赖和 Chromium：

```bash
python3 -m pip install -r requirements-demo.txt
python3 -m playwright install chromium
```

默认命令会打开本地控制台，并为每一轮创建独立的 Mock 服务和可见 Chromium：

```bash
python3 testbed/demo_dashboard.py
```

在控制台配置开售倒计时、三个票档的本地库存和优先级，点击“**一键运行坐标演示**”。系统会自动：

1. 等待本地开售；
2. 按固定像素坐标进入选票页；
3. 在 VIP 售罄时回退到前排或后排；
4. 选择虚构观演人并同意本地条款；
5. 幂等提交 Mock 订单；
6. 实时展示状态、点击轨迹和四张关键截图。

无界面测试模式：

```bash
python3 testbed/demo_dashboard.py --headless-agent --no-open
```

每轮证据写入 `testbed/artifacts/demo_runs/<run_id>/`。`trace.jsonl` 不包含原始 capability、签名密钥或提交 token；截图带 SHA-256 摘要，Dashboard 校验后才显示。

`success` 仅表示“本地库存预占成功、Mock 订单已提交”，不表示真实购票或付款成功。

### 双轨作业边界

- 真实信息轨：`ticket_helper.py` 只做公开信息监控、网络校时、倒计时和人工确认提醒。
- 自动化展示轨：完整点击和提交只在仓库自建的 `127.0.0.1` Mock 页面运行。
- 不包含真实平台登录、验证码处理、风控规避、排队绕过、真实订单或付款连接器。
- 坐标 Agent 遇到挑战页会以 `needs-human` 停止。

## 本地仿真系统

启动基础靶场和 GUI agent：

```bash
python3 testbed/mock_ticketing/server.py --port 8899 --open-in 8
python3 testbed/gui_agent/agent.py --mode screencast --headed
```

启动完整仿真层：

```bash
python3 testbed/mock_ticketing/server.py \
  --port 8899 \
  --open-in 8 \
  --realistic
```

可独立配置的仿真层包括：

- 网络 RTT、抖动、丢包和开售瞬时拥塞
- 双段对数正态到达分布的虚拟人群
- 被动设备特征评分
- 等候队列、限速放行和批次随机化
- UI 位置随机化与选择器混淆
- 会话级购买数量限制
- 滑块、点选和随机挑战类型

GUI agent 支持 `vision-naive`、`vision`、`screencast`、`dom` 和 `human` 五种感知模式。动作层统一使用 `page.mouse`，便于隔离感知开销。

该旧 Agent 只用于复现既有 benchmark，不是作业演示入口；它现在同样拒绝非 `127.0.0.1` base、环境代理、跨 origin 请求和重定向。作业演示使用带页面 HMAC 与严格 trace 的 `coords.py`。

## 连续训练模式

```bash
python3 testbed/mock_ticketing/server.py --train --crowd 3000
```

训练模式提供：

- 开售前 3/2/1 秒短音和开售时高音
- 基于同步点外推与 `requestAnimationFrame` 的帧级提示
- 本轮用时、个人最好、近 8 轮中位数与趋势图
- 相对于虚拟人群到达分布的分位统计
- 默认每 15 秒自动重开，结果页自动返回下一轮

![训练模式倒计时](testbed/docs/trainer_countdown.png)

![训练模式成绩卡](testbed/docs/trainer_scorecard.png)

## 性能数据

当前靶场参数下：

- `vision-naive` 单帧感知 28.32 ms
- `vision` 单帧感知 18.12 ms
- `screencast` 单帧感知 1.90 ms
- 端到端中位延迟由 383 ms 降至 248 ms
- `dom` 理论下界为 226 ms

完整实验参数、分层结果和缺陷复盘见 [`testbed/README.md`](testbed/README.md)。

## 测试

```bash
python3 testbed/demo_test.py
python3 testbed/demo_test.py --section e2e
python3 testbed/mock_ticketing/smoke_test.py
python3 testbed/mock_ticketing/realism_test.py
python3 testbed/mock_ticketing/trainer_test.py
python3 testbed/bench/run_realistic.py --trials 3
```

当前新增演示验收共 174 项断言，覆盖配置、幂等提交、HTTP、坐标安全、Dashboard 和真实浏览器 E2E。原有仿真回归共 69 项：

- 基础机制：14 项
- 仿真层：33 项
- 连续训练模式：22 项

新旧串行回归合计 243 项断言。

## 实现范围

- Mock 服务监听 `127.0.0.1`，GUI agent 默认连接 `http://127.0.0.1:8899`。
- 新坐标 Agent 只接受 Dashboard 本轮生成并签名的精确 `http://127.0.0.1:<port>` origin；HTTP、WebSocket、WebRTC、重定向和弹窗均有本地边界。
- GUI agent 的颜色、页面类型、路由和挑战识别均针对仓库内 Mock 页面实现。
- 仓库中没有外部票务平台的页面适配器、选择器、登录流程或交易连接器。

## 许可

MIT，见 [`LICENSE`](LICENSE)。
