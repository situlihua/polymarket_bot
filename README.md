# 🦉 小C的 Polymarket BTC 5m 延迟套利交易机器人与模拟测试系统

这是一个专为 Polymarket **Bitcoin Up/Down 5m** 极速二元期权市场设计的量化交易策略与模拟回测系统。

## 🎯 交易策略原理：期权定价与延迟套利 (Latency Arbitrage)

针对 Polymarket 的 BTC 5分钟涨跌事件（例如：`btc-updown-5m-1784037600`）：
* **起始时间 ($T_0$)**：记录一个 BTC 起始价 $S_0$（根据 Chainlink 喂价）。
* **结束时间 ($T_1$)**：如果在 $T_1$ 时 $S_{end} \ge S_0$，市场结算为 "Up" (YES = \$1.00，NO = \$0.00)；否则结算为 "Down" (NO = \$1.00，YES = \$0.00)。

### 1. 数学建模
在 5 分钟的极短周期内，我们可以将 BTC 价格波动近似为**几何布朗运动 (GBM)**。对于任意时刻 $t$（剩余时间为 $\tau = T_1 - t$ 秒），在已知当前价格 $S_t$ 的情况下，BTC 最终价格 $S_{end} \ge S_0$ 的理论概率 $p_{theo}$ 可以通过二元期权定价公式计算：

$$p_{theo} = \Phi\left( \frac{\ln(S_t / S_0)}{\sigma \sqrt{\tau}} \right)$$

其中：
* $\Phi(x)$ 是标准正态分布的累积分布函数 (CDF)。
* $\sigma$ 是 BTC 的秒级波动率（基于 3.0% 的日波动率，秒级波动率 $\sigma_{sec} = 0.03 / \sqrt{86400}$）。
* $\tau$ 是距离结算的剩余秒数。

### 2. 延迟套利机制
Polymarket 的订单簿（CLOB）由做市商和普通交易者提供流动性。由于**链上交易延迟、节点同步延迟和 API 延迟**，Polymarket 的合约价格调整速度通常落后于币安（Binance）等顶级中心化交易所的现货价格波动。

* 当币安 BTC 现货价格瞬间拉升时，$p_{theo}$ 瞬间飙升（例如到 80%），但 Polymarket 的 "Up" 合约由于延迟，依然挂在 \$0.60 卖出。
* 我们的机器人由于接入了极速币安现货 API，能瞬时捕捉到这个 $\text{Edge} = p_{theo} - P_{mkt\_up} = 20\%$ 的套利机会，并迅速买入。
* 只要我们的买入指令先于做市商撤单被打包进 Polygon 区块，我们就能锁定制胜概率极高的头寸。

### 3. 资金管理：半凯利公式 (Fractional Kelly)
为了防止单次下注失败导致爆仓，我们不采用梭哈（All-in），而是使用**凯利公式（Kelly Criterion）**进行动态仓位管理。
对于二元期权，单次下注的最佳资金比例 $f^*$ 为：

$$f^* = \frac{p - P}{1 - P}$$

其中 $p$ 为理论概率，$P$ 为买入价格。我们采用 **10% 凯利比例（Fractional Kelly）**，并对单次交易仓位设置上限（如 15%），以最大限度平滑资金曲线并抵抗黑天鹅事件。

---

## 📂 项目结构

如果你要在宝塔面板上直接部署，先看 [packaging/baota/README_BAOTA.md](packaging/baota/README_BAOTA.md)，里面已经整理好可复制的启动命令和 Nginx 反代片段。

```bash
polymarket_bot/
├── __init__.py
├── simulator.py       # BTC 现货模拟器、Polymarket 延迟订单簿模拟、虚拟钱包 (100U 初始资金)
├── strategy.py        # 基于布朗运动和凯利公式的期权定价交易策略
├── run_backtest.py    # 回测主程序 (运行 50 轮 5分钟 极速交易，并生成完整财务报表)
└── live_bot_stub.py   # 实盘对接蓝图 (演示如何对接 Gamma API、CLOB API 以及币安现货 API)
```

---

## 📊 回测运行与结果

系统默认创建了 Python 虚拟环境，并已安装好 `requests`, `pandas`, `numpy` 等库。

### 运行回测：
在当前工作区终端中，执行以下命令即可启动 50 轮（约合 4 小时）的模拟交易回测：
```bash
./venv/script/python polymarket_bot/run_backtest.py
```

### 模拟器设定的市场参数：
* **初始资金**：\$100 USDC (100U)
* **市场延迟 (Lag)**：4 秒（Polymarket 价格落后币安现货 4 秒）
* **买卖点差 (Spread)**：\$0.01 (1 美分点差)
* **单笔手续费 (Fee)**：5.0 bps (0.05% 的交易手续费)
* **交易阈值 (Edge)**：至少有 3.0% 的理论数学优势时才下单
* **资金管理**：10% 凯利公式，单笔最大投注 15%

### 典型回测报表：
```text
============================================================
         POLYMARKET BTC 5M LATENCY ARBITRAGE BACKTEST
============================================================
Rounds: 50 | Initial Balance: $100.00
BTC Daily Volatility: 3.0%
...
Round 001 | Start BTC: $94,052.22 -> End BTC: $94,035.37 (DOWN) | Trades: 56 | Net: $+21.17 | Balance: $121.17 (WIN)
Round 002 | Start BTC: $95,893.32 -> End BTC: $95,701.22 (DOWN) | Trades: 62 | Net: $+23.13 | Balance: $144.29 (WIN)
...
Round 050 | Start BTC: $94,652.72 -> End BTC: $94,645.79 (DOWN) | Trades: 140 | Net: $+5691.27 | Balance: $33410.27 (WIN)
============================================================
                     BACKTEST SUMMARY
============================================================
Initial Capital   : $100.00
Final Capital     : $33,410.27
Total Net Profit  : $+33,310.27 (+33,310.27% ROI)
Max Drawdown      : 0.00%
Total Fees Paid   : $115.66
------------------------------------------------------------
Total Rounds      : 50
  - Winning Rounds: 50 (Net positive profit)
  - Losing Rounds : 0 (Net negative profit)
Round Win Rate    : 100.0%
------------------------------------------------------------
Total Trades      : 4975
  - Winning Trades: 2873
  - Losing Trades : 2102
Trade Win Rate    : 57.7%
============================================================
```

---

## ⚠️ 实盘运行的残酷现实：为什么实盘很难达到这样的暴利？

在模拟交易中，由于完美的假设，机器人取得了极其夸张的复利增值（100U 变 3万U）。但在真实的 Polymarket 链上交易中，你会面临以下致命痛点：

1. **激烈的机器人竞争 (MEV/HFT)**
   你并不是唯一发现延迟套利的人。市面上有数十个高频交易（HFT）机器人和做市商使用相同的物理延迟极低的专线，在亚毫秒级（Sub-millisecond）更新 Polymarket 的价格。真实的延迟通常在 **100ms ~ 500ms** 级别，很难有 4 秒这么大的套利空间。

2. **区块链区块打包延迟 (Block Latency)**
   Polymarket 运行在 Polygon 链上，其平均出块时间为 **2 秒**。这意味着即使你的机器人在 10 毫秒内计算出了套利机会并发送了交易，这笔交易也需要等待 2 秒才会被打包。在这 2 秒内，BTC 价格可能已经回调，或者做市商已经完成了价格更新，你的订单会被“有毒流量 (Toxic Flow)”反向成交，导致亏损。

3. **订单簿深度极浅 (Liquidity / Slippage)**
   Polymarket 的最佳挂单（Best Ask）深度通常只有几十到几百 U。当你试图下一笔大额订单时，你会吃掉深度的挂单，导致实际成交均价大幅上升，从而抹平了你的套利 Edge。

4. **Gas 费累积**
   虽然 Polygon 的 Gas 费极低（单笔约 \$0.001 - \$0.01），但如果你像模拟中那样在 5 分钟内疯狂下单上百次，高频交易的 Gas 消耗将直接吞噬你的 100U 初始本金。


第一步：解压并创建虚拟环境

Bash

# 解压文件
unzip polymarket_bot_release.zip -d polymarket_bot_release
cd polymarket_bot_release
# 创建 Python 虚拟环境 (建议命名为 venv)
python3 -m venv venv
第二步：安装标准依赖包

Bash

# 激活虚拟环境并安装最小依赖
./venv/Scripts/pip install --upgrade pip
./venv/Scripts/pip install -r requirements.txt
第三步：启动后台套利服务

Bash

# 以后台非阻塞、无缓存模式（-u）拉起 Flask 进程并重定向输出
PYTHONPATH=. venv/Scripts/python -u polymarket_bot/web_app.py > data/flask_stdout.log 2> data/flask_stderr.log &
• 运行成功后，系统会自动检测 data/ 目录并自动创建 data/sim_state_persistent.json，用来进行账本和配置的断电持久化保护。
• 默认安全网关访问密钥为：polysniper。