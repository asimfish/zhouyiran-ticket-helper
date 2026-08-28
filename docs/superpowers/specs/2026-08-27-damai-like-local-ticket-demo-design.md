# 大麦风格本地购票演示系统

日期：2026-08-27
状态：已实现

## 目标与边界

该功能用于课程作业，在仓库自建票务服务中展示完整的移动端购票流程：

`等待开售 → 选择票档 → 确认订单 → 本地提交 → 展示结果`

移动页面参考常见票务 App 的信息层级，但演出、场馆、观演人和订单均为虚构数据，并持续显示 `LOCAL DEMO`。

项目采用双轨形式：

- `ticket_helper.py`：公开信息监控、网络校时、倒计时和人工确认；
- `testbed/demo_dashboard.py`：只在 localhost Mock 中自动点击和提交。

不实现真实平台登录、验证码处理、风控规避、排队绕过、真实订单或付款。

## 单命令入口

```bash
python3 testbed/demo_dashboard.py
```

Dashboard 默认打开控制页和可见 Chromium。控制页可配置：

- 开售倒计时；
- VIP、前排、后排的本地库存；
- 票档优先级。

点击“一键运行坐标演示”后，Dashboard 创建本轮独立 Mock 和坐标 Agent。测试模式：

```bash
python3 testbed/demo_dashboard.py --headless-agent --no-open
```

## 架构

### Dashboard

`testbed/demo_dashboard.py` 负责：

- 监听固定的 `http://127.0.0.1:<dashboard_port>`；
- 校验场景配置；
- 为每轮生成随机 `run_id`、请求 capability 和页面签名密钥；
- 以参数数组启动独立 Mock、Agent 和 Chromium；
- 通过事件流展示 trace；
- 校验截图大小和 SHA-256 后再显示；
- 在取消、超时、SIGHUP、SIGTERM 或退出时回收整个进程组。

Control session 使用 `sessionStorage` 中的随机值，并通过 `X-Demo-Session` 发送。副作用请求还要求精确 `Host`、`Origin`、CSRF 和 JSON。运行记录绑定创建它的 control session。

### Mobile Mock

新增模块：

- `testbed/mock_ticketing/demo_profile.py`
- `testbed/mock_ticketing/demo_flow.py`
- `testbed/mock_ticketing/mobile_ui.py`

页面路由：

- `/demo/event`
- `/demo/select`
- `/demo/confirm`
- `/demo/result`
- `/demo/challenge`

本地接口：

- `GET /api/demo/meta`
- `POST /api/demo/prepare`
- `POST /api/demo/submit`
- `GET /api/demo/submissions/<submission_id>`

`prepare` 生成绑定 run、session、票档、观演人和请求摘要的 submission 与 token。`submit` 在线程锁内执行幂等状态迁移；重复请求返回首次结果，不会重复扣减库存。

### Coordinate Agent

`testbed/gui_agent/coords.py` 使用固定 `390×844 / DPR 1` 视口和 `page.mouse` 像素坐标。

正常状态：

`DETAIL_WAITING → DETAIL_READY → SELECT → CONFIRM → SUBMITTING → RESULT_SUCCESS`

分支：

- 票档不可用或提交竞争售罄：回到 `SELECT` 尝试下一优先级；
- 全部售罄：`SOLD_OUT`；
- 挑战页：`NEEDS_HUMAN`；
- 安全边界不符：`GUARD_REJECTED`；
- 其他异常：`ERROR`。

每次点击前重新校验：

- 精确 Mock origin；
- 页面 `run_id`、路径、UI 版本和独立 HMAC；
- viewport、visual viewport、DPR 和滚动位置；
- DOM 矩形、`elementFromPoint` 和 disabled 状态。

## 网络与密钥边界

- Mock 和 Dashboard 只监听 `127.0.0.1`。
- 页面 HMAC 使用独立 signing key，不使用会随请求发送的 capability。
- capability 和 signing key 只通过最小化的子进程环境传递，不进入 URL、argv、页面、API 响应或 trace。
- Python HTTP 客户端明确禁用环境代理和重定向。
- Chromium 通过本地 allowlist 代理访问本轮唯一 Mock origin。
- 跨 origin HTTP、重定向第二跳、CONNECT、WebSocket、WebRTC、WebTransport、iframe、弹窗、下载和 service worker 均被阻止。
- 挑战页停止并交给人工，不尝试自动处理。

## Trace 与证据

`testbed/gui_agent/trace.py` 输出严格 JSONL：

- 连续 sequence、时间、run、UI 版本和视口；
- 合法状态迁移；
- 点击动作、坐标、页面路径和耗时；
- 票档尝试链、submission ID、token 短摘要和本地订单号；
- 最终 outcome；
- 关键截图相对路径、字节数和 SHA-256。

成功终态必须具有四张可读取且摘要一致的截图：

- `detail-ready.png`
- `tier-selected.png`
- `confirm-ready.png`
- `submitted.png`

截图通过目录 fd、`O_EXCL` 和 `O_NOFOLLOW` 写入与读取。trace 不记录原始 token、capability、signing key、真实账号或支付信息。

## 验收

```bash
python3 testbed/demo_test.py
python3 testbed/demo_test.py --section e2e
python3 testbed/mock_ticketing/smoke_test.py
python3 testbed/mock_ticketing/realism_test.py
python3 testbed/mock_ticketing/trainer_test.py
```

E2E 从真实 Dashboard 页面配置场景并只点击一次运行按钮，等待坐标 Agent 完成，检查成功状态、事件流、四张浏览器可见截图以及控制页零外部请求。

`success` 只代表本地库存预占和 Mock 订单提交成功，不代表真实票务平台购票或付款。
