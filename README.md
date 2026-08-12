# CryptoSignal MVP Core

这是币安 USDT 永续“机会扫描 + 止损止盈 + 评分 + 模拟复盘”系统的第一阶段核心。

当前版本包含本地数据审计、K 线聚合、策略候选、回测、资金费率、风险门禁，以及不下单的实时 Shadow Scanner。它不连接 Binance 下单、Supabase 生产项目或 Gmail 账户。

## 已确认的风险规则

- 模拟资金：10,000U。
- 每笔保证金：100U，逐仓，最高杠杆 20 倍。
- 计划亏损超过 100U 的候选直接抑制，不发出信号。
- 每日亏损上限：600U。
- 每日亏损包含已实现亏损、未实现亏损、手续费、资金费率和滑点。
- 达到上限后，当天不再生成新信号；北京时间 00:00 重置。
- 剩余账户权益不足以覆盖当前持仓风险时，停止接受新仓位。
- 同一 5m K 线同时触发止盈和止损时，按止损先触发。

## 运行

使用 Codex 工作区自带 Python 3.11+，在 PowerShell 中执行：

```powershell
$env:PYTHONPATH = "E:\Codex\CryptoSignal\src"
python -m unittest discover -s E:\Codex\CryptoSignal\tests -v
python -m cryptosignal_core audit --root "E:\Codex\cross-market-signal-alerts\.backtest-cache"
```

查看单个 K 线文件：

```powershell
python -m cryptosignal_core inspect-csv --path "E:\data\BTCUSDT-5m-2025-08.zip"
```

检查一个币种的多月 ZIP 数据：

```powershell
python -m cryptosignal_core inspect-series `
  --root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\klines" `
  --symbol BTCUSDT `
  --interval 5m `
  --start-period 2025-08 `
  --end-period 2026-07
```

聚合 5m 为 15m 或 30m：

```powershell
python -m cryptosignal_core resample `
  --input "E:\data\BTCUSDT-5m-2025-01.csv" `
  --output "E:\data\BTCUSDT-15m-2025-01.csv" `
  --minutes 15
```

对一份 5m 数据运行单币种回测：

```powershell
python -m cryptosignal_core backtest `
  --root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\klines" `
  --symbol BTCUSDT `
  --interval 5m `
  --start-period 2025-08 `
  --end-period 2026-07 `
  --config "E:\Codex\CryptoSignal\configs\default.toml"
```

运行全市场组合回测和 A/B/C 校准：

```powershell
python -m cryptosignal_core portfolio-backtest `
  --klines-root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\klines" `
  --mark-root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\markPriceKlines" `
  --funding-root "E:\Codex\CryptoSignal\data\rest\funding_rate" `
  --symbols-file "E:\Codex\CryptoSignal\data\symbols\symbols_um.csv" `
  --start-period 2025-08 `
  --end-period 2026-07 `
  --report "E:\Codex\CryptoSignal\data\reports\portfolio-backtest.json" `
  --config "E:\Codex\CryptoSignal\configs\default.toml"
```

运行参数/过滤条件搜索（默认均匀抽样 32 个标的、24 个变体，不发送邮件）：

```powershell
python -m cryptosignal_core strategy-search `
  --klines-root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\klines" `
  --mark-root "E:\Codex\CryptoSignal\data\raw\futures\um\monthly\markPriceKlines" `
  --funding-root "E:\Codex\CryptoSignal\data\rest\funding_rate" `
  --symbols-file "E:\Codex\CryptoSignal\data\symbols\symbols_um.csv" `
  --report "E:\Codex\CryptoSignal\data\reports\strategy-search.json" `
  --config "E:\Codex\CryptoSignal\configs\default.toml"
```

## 数据说明

当前已下载 Binance USDT 永续月度 5m K 线和 Mark Price ZIP，并补充年度资金费率 CSV；加载器会直接读取 ZIP，并从 5m 聚合 15m/30m。组合回测使用 Mark Price 做保守的止损触发/权益标记，并按资金费率事件计入多空资金费。

首轮 BTCUSDT 一年基线回测仅用于验证链路：105,120 根 K 线，净 PnL 约 -19,612U，胜率约 22.6%。这不是盈利结论，说明策略参数和成本模型仍需分阶段校准。

## 本轮结果

- 已完成 526 个当前 USDT 永续标的的 2025-08 至 2026-07 全市场组合回测。
- 组合回测接入 Mark Price（523 个标的有归档）和资金费率（526 个标的），并计入手续费、滑点和资金费。
- 当前策略的训练/验证/测试校准没有得到 A 或 B 级分数桶；因此按“只有 A 级发邮件”的规则，当前不应发送信号。
- 10,000U 账户的组合净 PnL 为约 -9,998.85U，账户底线在前 4 个交易周后触发；全年不能视为持续满足“每周至少一笔”。
- 参数搜索的全市场验证候选为 `lb6 / ATR2.0 / RR1.5 / hold12 / score90`，净 PnL 仍约 -9,998.29U，测试期期望值约 -0.2975R，因此没有锁定可用策略。
- 改进版加入动态评分、趋势强度、成交量、实体和追涨过滤，并选出只做多候选 `lb6 / ATR2.0 / RR2.0 / hold72 / score80 / gap0.4 / volume1.5`；全市场净 PnL 约 -9,996.11U，原始 PnL 转为 +388.41U，但成本后仍未扭亏。
- 结果文件：`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-2025-08-2026-07.json`。
- 搜索文件：`E:\Codex\CryptoSignal\data\reports\strategy-search-2025-08-2026-07.json`。
- 改进版搜索/回测文件：`E:\Codex\CryptoSignal\data\reports\strategy-search-improved-2025-08-2026-07.json`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-improved-top-v1-2025-08-2026-07.json`。
- 本轮组合层改为同一入场时刻按评分优先选择，并增加交易退出原因、持仓时长、MFE/MAE 归因；同时使用并行逐标的回放和时区解析缓存加速全市场研究。
- 高分门槛实验：`min_score=90` 的全市场净 PnL 约 -7,281.11U；`min_score=95` 的全市场净 PnL 约 -1,693.86U，期末权益约 8,306.14U，但测试期望值仍为负，不能视为已盈利。
- 本轮结果文件：`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v4-2025-08-2026-07.json`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v5-2025-08-2026-07.json`。
- 下一策略族“趋势回调/回踩确认”已实现：30m 趋势、已完成 15m 确认、5m EMA 回踩收复/跌破，并增加成本比例过滤；同时修正三类策略只读取已完成的 15m/30m K 线，避免前视偏差。
- 趋势回调 v1 全市场结果为净 PnL 约 -9,996.35U，期末权益约 3.65U；492,437 个候选信号产生 2,014 笔组合成交，手续费和滑点合计约 8,057.10U，测试期望值约 -0.323R，因此该策略不应启用。
- 趋势回调 v1 配置和报告：`E:\Codex\CryptoSignal\configs\pullback-v1.toml`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-pullback-v1-run1-2025-08-2026-07.json`；收紧版样本报告：`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-pullback-v2-sample50-2025-08-2026-07.json`。
- 前视修正后的评分 95 对照结果与此前报告一致：净 PnL 约 -1,693.86U、测试期望值约 -0.245R；对应校正报告为 `E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v5-corrected-2025-08-2026-07.json`。
- 退出优化实验冻结评分 95 入场，增加“浮盈达到 0.8R 后下一根 K 线起保本止损”，并将止盈改为 1.25R；全市场净 PnL 约 -1,846.13U，期末权益约 8,153.87U，测试期望改善至 -0.138R，但净收益较评分 95 基线少约 152.27U，仍不能启用。
- 退出优化配置和报告：`E:\Codex\CryptoSignal\configs\exit-v6-rr125-be08.toml`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-exit-v6-rr125-be08-2025-08-2026-07.json`。
- 部分止盈+剩余仓位追踪 v7 已完成：达到 1R 平仓 50%，剩余仓位从下一根 K 线起以 0.75R 距离追踪；全市场净 PnL 约 -1,696.19U，期末权益约 8,303.81U，测试期望改善至 -0.114R，但仍比评分 95 基线少约 2.33U，不能启用。
- v7 结果包含 150 笔 `PARTIAL_TP_TRAIL`，全年 51 周均有交易，平均约 9.12 笔/周；完整配置和报告：`E:\Codex\CryptoSignal\configs\exit-v7-partial1-trail075.toml`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-exit-v7-partial1-trail075-2025-08-2026-07.json`。

## 本轮风险与实时性修正

本轮新增配置为 `configs/optimized-v11-risk-universe.toml`：

- 实际杠杆根据止损距离动态降低，20 倍仅作为上限，并加入 1.5% 强平缓冲近似约束。
- 过滤单根 5m 成交额低于 1,000,000U、绝对资金费率高于 0.1% 的候选。
- 默认 400 根启动 K 线、后续增量拉取；请求预算保守限制在 1,800 权重/分钟。
- 使用 Binance 服务端时间，默认每 5 分钟对齐扫描；活动仓位继续逐根回放中间闭合 K 线。
- Shadow 状态加入单进程锁、原子写入和 `.bak` 备份。

公平的同口径比较（同为 332 个标的、上市至少 90 天、同一年度窗口）为：

| 指标 | 改进前 v10 | 改进后 v11 | 变化 |
| --- | ---: | ---: | ---: |
| 交易笔数 | 45 | 14 | -31 |
| 基准净 PnL | +154.99U | +175.44U | +20.45U |
| 1.25 倍成本压力净 PnL | +109.91U | +161.81U | +51.89U |
| Profit Factor | 1.407 | 2.270 | +0.863 |
| 最大回撤 | 1.34% | 0.82% | -0.52 个百分点 |

另有旧版全市场 526 标的对照：旧版 60 笔、净 PnL `+160.99U`，压力成本下 `+100.91U`。由于新版收紧了上市年龄、成交额、资金费率并启用动态杠杆，526 标的对照不能替代上表的公平比较。新版样本只有 14 笔，训练/验证/测试分别为 8/3/3 笔，验证集净 PnL 为 `-50.67U`，且尚未形成 A 级评分阈值；因此不能据此认定策略已经稳定盈利。

新版报告：`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v11-risk-universe-2025-08-2026-07.json`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v11-risk-universe-cost-stress125-2025-08-2026-07.json`。

## 本轮交易频率平衡

在保持动态杠杆、上市满 90 天、只做多和原退出规则不变的前提下，本轮搜索评分 `96/97/98`、5m 成交额 `30/50/100 万U`、绝对资金费率 `0.10%/0.15%/0.20%`，再对胜出区域细化。最终冻结配置为 `configs/optimized-v12-frequency-balanced.toml`：评分至少 `96.5`、单根 5m 成交额至少 `450,000U`、绝对资金费率不超过 `0.20%`。

同一 332 标的、2025-08 至 2026-07 回放中，v12 有 63 笔成交和 30 个活跃交易周，净 PnL `+584.26U`、PF `1.803`、最大回撤 `1.08%`；1.25 倍手续费/滑点压力下净 PnL `+523.20U`。训练/验证/测试分别为 38/13/13 笔，净 PnL 分别为 `+134.66U`、`+151.37U`、`+348.26U`。相对 v11 的 14 笔和 `+175.44U`，增加 49 笔和 `+408.82U`，但仍未形成 A 级评分阈值，只能用于 Shadow 前向验证。

v12 报告：`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v12-frequency-balanced-2025-08-2026-07.json`、`E:\Codex\CryptoSignal\data\reports\portfolio-backtest-optimized-v12-frequency-balanced-cost-stress125-2025-08-2026-07.json`。完整搜索报告：`E:\Codex\CryptoSignal\data\reports\strategy-grid-v12-frequency-summary-2025-08-2026-07.json`、`E:\Codex\CryptoSignal\data\reports\strategy-grid-v12-refined-summary-2025-08-2026-07.json`。

## Shadow Scanner 与前向验证

Shadow 模式只生成并记录机会、模拟持仓和结果，不发送 Gmail、不下单。它每次轮询会：

- 从 Binance USDⓈ-M 公共 REST API 获取当前 USDT 永续交易标的、5m K 线和全市场 Mark Price 快照。
- 只使用已闭合 K 线生成当前信号；首次启动不会重放历史信号。
- 对活动仓位处理两次扫描之间的全部闭合 5m K 线；活动仓位额外获取 Mark Price K 线作为止盈/止损触发源，失败时记录错误并降级到合约 K 线。
- 以本地 JSON 账本保存持仓、去重后的信号事件、已实现交易、资金费率、权益曲线和运行错误。
- 以逐仓、100U 保证金、20 倍上限、每笔最大亏损 100U、每日 600U 风险门禁和最多 6 个持仓运行。

单币种 smoke test：

```powershell
$env:PYTHONPATH = "E:\Codex\CryptoSignal\src"
python -m cryptosignal_core shadow-scan `
  --config "E:\Codex\CryptoSignal\configs\optimized-v12-frequency-balanced.toml" `
  --symbols-file "E:\Codex\CryptoSignal\data\symbols\symbols_um.csv" `
  --max-symbols 1 `
  --kline-limit 400 `
  --state "E:\Codex\CryptoSignal\data\shadow\shadow-state.json"
```

全市场持续运行，每 5 分钟扫描一次：

```powershell
python -m cryptosignal_core shadow-scan `
  --config "E:\Codex\CryptoSignal\configs\optimized-v12-frequency-balanced.toml" `
  --symbols-file "E:\Codex\CryptoSignal\data\symbols\symbols_um.csv" `
  --state "E:\Codex\CryptoSignal\data\shadow\shadow-state.json" `
  --workers 8 `
  --kline-limit 400 `
  --min-listing-age-days 90 `
  --interval-seconds 300 `
  --loop
```

生成前向验证报告：

```powershell
python -m cryptosignal_core forward-report `
  --config "E:\Codex\CryptoSignal\configs\optimized-v12-frequency-balanced.toml" `
  --state "E:\Codex\CryptoSignal\data\shadow\shadow-state.json" `
  --report "E:\Codex\CryptoSignal\data\reports\shadow-forward-validation.json"
```

当前实现仍以本地 JSON 为事实源；Supabase 结果 sink、Vercel 定时部署和 Gmail A 级邮件属于下一步接入项。只有前向验证达到预设样本量、成本压力测试仍为正且风险门禁没有异常触发，才应考虑发送信号。

## v13 Shadow + 自动复盘

`configs/optimized-v13-email-shadow.toml` 在 v12 信号逻辑上增加了额外一根 5m 的邮件执行延迟。Shadow 账本现在包含待入场信号、邮件 Outbox、逐笔自动复盘、20/30/50 笔滚动指标，以及 PF、平均 R 和回撤熔断建议。正式 Gmail 发送和真实下单仍未启用。

Supabase 结果表全部使用 `cs_` 前缀，并且运行时同步默认关闭。只有服务端同时设置 `CS_SUPABASE_SYNC=1`、`SUPABASE_URL=https://jfvbikivtpfjgfsnggiz.supabase.co` 和 `SUPABASE_SERVICE_ROLE_KEY` 才会同步；同步器会拒绝其他项目 URL，并只允许写入 `cs_*` 表。

同一 2025-08 至 2026-07、332 标的口径下，v13 延迟版 64 笔、净 PnL `+297.59U`、PF `1.313`、最大回撤 `3.26%`；1.25 倍成本压力下净 PnL `+239.62U`。但训练段净 PnL `-142.72U`、期望 `-0.207R`，校准等级为 C，当前结论是只运行 Shadow、不发 Gmail。完整汇总见 `data/reports/shadow-auto-review-v13-validation-summary.json`。

## 云端双 Shadow

- `v14-profit-stable`：信号后下一根 5m K 线开盘模拟入场，并将最低评分提高到 97、最低单根 5m 成交额提高到 500,000U。
- `v13-email-shadow`：额外延迟一根 5m K 线，继续作为邮件人工执行对照组。
- 两个账本共享一次 Binance 全市场数据抓取，状态分别持久化到 Supabase `cs_shadow_ledgers`。
- Vercel Hobby 只承载健康和受保护状态 API；15 分钟调度由 GitHub Actions 执行，避免 Hobby Cron 每日一次的限制。

同一 2025-08 至 2026-07、332 标的回测口径下，v14 组合接受 47 笔，净 PnL `+568.79U`、胜率 `65.96%`、PF `2.088`、最大回撤 `1.07%`、平均期望 `+0.164R`。1.25 倍手续费和滑点压力下净 PnL `+523.28U`、PF `1.972`、最大回撤 `1.10%`。训练、验证、测试三段净 PnL 均为正，但训练样本只有 28 笔，校准等级仍保持 C。Gmail 仅用于向用户发送人工判断提示；项目仍不下真实订单。

Gmail 通知通过 GitHub Actions 中的 `GMAIL_SMTP_USERNAME`、`GMAIL_APP_PASSWORD` 和 `GMAIL_TO` Secrets 启用；`CS_GMAIL_ENABLED=1` 时，v14 信号会发送到指定邮箱供人工判断。App Password 只能存放在 GitHub Secret，不得写入仓库或日志。邮件发送不会调用交易所下单接口，Shadow 模拟持仓和自动复盘仍会继续运行。

生产环境需要在 GitHub Actions Secrets 设置 `SUPABASE_SERVICE_ROLE_KEY`。Vercel 项目需要设置同名服务端环境变量，状态查询使用 `GET /api?view=status` 并通过 `Authorization: Bearer <STATUS_SECRET>` 鉴权。任何密钥都不得使用 `NEXT_PUBLIC_` 前缀或提交到仓库。
