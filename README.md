# 12h Momentum Probe with Trailing Stop

![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)
![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/shincanx/solbars-1318i/rank.svg)
![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/shincanx/solbars-1318i/reward.svg)

Entry for the [make.fun bounty](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e):
Free Solana Hourly Bars Sprint, 72h net PnL.

## Strategy

`main.py` is a deterministic, standard-library-only bot speaking the
`agent-fun/bars-replay/v1` line protocol (hello / batch / done on stdin, one
reply per batch on stdout) over the 7-symbol hourly universe (FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH, WIF) with $10,000 USDC starting capital and
a 25% maximum weight per symbol. Buys use `notional_quote_units`, sells use
`qty`, and every order carries `max_slippage_bps=300`.

- Wait 12 bars, then rebalance every 12 bars on the trailing 12h return.
- Hold the top 4 symbols whose 12h return is above +1%, at 24.8% of equity
  each, just under the 25% weight cap.
- Probe: if nothing clears +1% but the median 12h return is above -1% and
  the leader is above +0.5%, hold the top 2 at 12% of equity each instead of
  sitting in cash.
- Trailing stop: a held symbol closing 5% below its highest close since
  entry is sold in full and put on a 12-bar cooldown before re-entry.
- At a rebalance, sells go first and buys always follow on the next bar, so
  sell proceeds are cash before they are spent.
- Adjustments smaller than 2% of equity are skipped to avoid fee churn.

## Dev grade

Local grade on the kit's dev window (`grade-local --driver process
--worktree`): net PnL **+143.01 USDC**, max drawdown **2.60%**, **16 trades**
over 5 symbols, 0 rejected orders, guardrails met — against a buy-and-hold
baseline around -858 USDC on the same window.
