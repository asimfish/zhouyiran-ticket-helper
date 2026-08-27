# 票务开售准备与 GUI Agent 仿真系统

该仓库包含命令行准备工具、本地票务靶场、GUI agent、性能基准和连续训练模式。各组件可独立运行，也可组合成完整的定时开售实验流水线。

## 组件

| 组件 | 入口 | 功能 |
|---|---|---|
| 开售准备工具 | `ticket_helper.py` | 网络校时、倒计时、公开信息监控、账号自检、票档决策卡 |
| Mock 票务服务 | `testbed/mock_ticketing/server.py` | 定时开售、库存原子占用、排队、挑战校验、订单与付款超时回流 |
| GUI agent | `testbed/gui_agent/agent.py` | 页面感知、票档优先级决策、像素坐标点击、挑战页处理 |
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
python3 testbed/mock_ticketing/smoke_test.py
python3 testbed/mock_ticketing/realism_test.py
python3 testbed/mock_ticketing/trainer_test.py
python3 testbed/bench/run_realistic.py --trials 3
```

当前自动验收共 69 项断言：

- 基础机制：14 项
- 仿真层：33 项
- 连续训练模式：22 项

## 实现范围

- Mock 服务监听 `127.0.0.1`，GUI agent 默认连接 `http://127.0.0.1:8899`。
- GUI agent 的颜色、页面类型、路由和挑战识别均针对仓库内 Mock 页面实现。
- 仓库中没有外部票务平台的页面适配器、选择器、登录流程或交易连接器。

## 许可

MIT，见 [`LICENSE`](LICENSE)。
