#!/usr/bin/env python3
"""Hourly Solana bars bot: 12h cross-sectional momentum, defensive probe, trailing stop.

Protocol: agent-fun/bars-replay/v1 (hello / batch / done on stdin, one reply per
batch on stdout). Standard library only, deterministic, no clock or network.

Strategy ($10,000 USDC, 7 symbols, max weight 25% per symbol):
  - Wait 12 bars, then rebalance every 12 bars on the trailing 12h return.
  - Hold the top 4 symbols whose 12h return is above +1%, at 24.8% of equity
    each (just under the 25% weight cap).
  - Probe: if nothing clears +1% but the median 12h return is above -1% and
    the leader is above +0.5%, hold the top 2 at 12% of equity each instead
    of sitting in cash.
  - Trailing stop: a held symbol that closes 5% below its highest close since
    entry is sold in full and put on a 12-bar cooldown before it can re-enter.
  - At a rebalance, sells go first and the buys always follow on the next
    bar (sell proceeds never fund a buy in the same reply, and the entry
    timing stays uniform whether or not anything was sold).
  - Adjustments smaller than 2% of equity are skipped to avoid fee churn.
  - Every order carries max_slippage_bps=300; buys use notional_quote_units,
    sells use qty.
"""

import json
import sys

WAIT_BARS = 12
REBALANCE_BARS = 12
LOOKBACK_BARS = 12
TOP_N = 4
MIN_RETURN = 0.01          # +1% over 12h to qualify for a full position
TARGET_BPS = 2480          # 24.8% of equity per full position (cap is 25%)
PROBE_N = 2
PROBE_BPS = 1200           # 12% of equity per probe position
PROBE_MEDIAN_MIN = -0.01   # median 12h return must be above -1%
PROBE_LEADER_MIN = 0.005   # leader 12h return must be above +0.5%
TRAILING_STOP = 0.05       # sell 5% below the peak close since entry
COOLDOWN_BARS = 12
MIN_ADJUST_BPS = 200       # skip adjustments under 2% of equity
MAX_SLIPPAGE_BPS = 300
BPS = 10000


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (int, at qty_scale)
        self.latest_close = {}       # symbol -> close (int, at price_scale)
        self.history = {s: [] for s in self.symbols}  # close or None per seq
        self.peak = {}               # symbol -> highest close since entry
        self.cooldown_until = {}     # symbol -> first seq it may re-enter
        self.pending_buys = None     # {symbol: target_bps} for the next bar
        self.next_rebalance = max(WAIT_BARS, self.warmup)
        self.order_seq = 0

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        """Quote units a qty of symbol is worth at its latest close."""
        close = self.latest_close.get(symbol)
        if close is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        return qty * close * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def held_value(self, symbol):
        return self.value(symbol, self.positions.get(symbol, 0))

    def weight_room(self, symbol):
        room = self.max_weight_bps * self.equity // BPS - self.held_value(symbol)
        return room if room > 0 else 0

    def order(self, side, symbol, amount_key, amount):
        self.order_seq += 1
        return {
            "side": side,
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            amount_key: str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- signal -------------------------------------------------------------
    def ranked_returns(self, seq):
        """(symbol, 12h return) best first, cooldown symbols excluded."""
        ranked = []
        for symbol in self.symbols:
            if seq < self.cooldown_until.get(symbol, -1):
                continue
            closes = self.history[symbol]
            if seq - LOOKBACK_BARS < 0 or seq >= len(closes):
                continue
            now, then = closes[seq], closes[seq - LOOKBACK_BARS]
            if now is None or then is None or then <= 0:
                continue
            ranked.append((symbol, now / then - 1.0))
        ranked.sort(key=lambda item: -item[1])  # stable: ties keep universe order
        return ranked

    def targets(self, seq):
        """{symbol: target_bps} chosen at a rebalance bar."""
        ranked = self.ranked_returns(seq)
        if not ranked:
            return {}
        qualified = [s for s, r in ranked if r > MIN_RETURN][:TOP_N]
        if qualified:
            return {s: TARGET_BPS for s in qualified}
        returns = sorted(r for _, r in ranked)
        median = returns[len(returns) // 2] if len(returns) % 2 else (
            returns[len(returns) // 2 - 1] + returns[len(returns) // 2]
        ) / 2.0
        if median > PROBE_MEDIAN_MIN and ranked[0][1] > PROBE_LEADER_MIN:
            return {s: PROBE_BPS for s, _ in ranked[:PROBE_N]}
        return {}

    # -- order construction ---------------------------------------------------
    def build_buys(self, targets):
        """Buy orders bringing each target symbol up to its target weight."""
        min_adjust = MIN_ADJUST_BPS * self.equity // BPS
        wanted = {}
        for symbol, target_bps in targets.items():
            if symbol not in self.latest_close:
                continue
            target_value = target_bps * self.equity // BPS
            add = target_value - self.held_value(symbol)
            if add < min_adjust:  # skip adjustments under 2% of equity
                continue
            add = min(add, self.weight_room(symbol))
            if add >= self.min_notional:
                wanted[symbol] = add
        total = sum(wanted.values())
        if total <= 0 or self.cash <= 0:
            return []
        orders = []
        for symbol, add in wanted.items():
            if total > self.cash:  # scale down to the cash actually available
                add = add * self.cash // total
            if add < min_adjust or add < self.min_notional:
                continue
            orders.append(self.order("buy", symbol, "notional_quote_units", add))
        return orders[: self.max_orders]

    def build_sells(self, targets):
        """Sell orders: full exits outside the target, trims above target."""
        min_adjust = MIN_ADJUST_BPS * self.equity // BPS
        orders = []
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            if qty <= 0:
                continue
            current = self.held_value(symbol)
            if symbol not in targets:
                orders.append(self.order("sell", symbol, "qty", qty))
                continue
            excess = current - targets[symbol] * self.equity // BPS
            if excess < min_adjust or current <= 0:
                continue  # skip adjustments under 2% of equity
            sell_qty = qty * excess // current
            if sell_qty > 0:
                orders.append(self.order("sell", symbol, "qty", sell_qty))
        return orders[: self.max_orders]

    def trailing_sells(self, seq):
        """Full exits for positions 5% below their peak close; sets cooldown."""
        orders = []
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            close = self.latest_close.get(symbol)
            if qty <= 0 or close is None:
                continue
            peak = self.peak.get(symbol, close)
            if close <= peak * (1.0 - TRAILING_STOP):
                orders.append(self.order("sell", symbol, "qty", qty))
                self.cooldown_until[symbol] = seq + COOLDOWN_BARS
                if self.pending_buys:
                    self.pending_buys.pop(symbol, None)
        return orders[: self.max_orders]

    # -- per-batch decision ---------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            self.latest_close[bar["symbol"]] = int(bar["c"])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in self.symbols:
            self.history[symbol].append(self.latest_close.get(symbol))
            if symbol in self.positions:
                close = self.latest_close.get(symbol)
                if close is not None:
                    self.peak[symbol] = max(self.peak.get(symbol, close), close)
            else:
                self.peak.pop(symbol, None)

        if seq < self.warmup:
            return []

        # Trailing stops are checked every bar and outrank everything else;
        # pending buys wait one more bar rather than share a reply with sells.
        stops = self.trailing_sells(seq)
        if stops:
            return stops

        if self.pending_buys is not None:
            targets, self.pending_buys = self.pending_buys, None
            return self.build_buys(targets)

        if seq < self.next_rebalance:
            return []
        self.next_rebalance = seq + REBALANCE_BARS
        targets = self.targets(seq)
        sells = self.build_sells(targets)
        # Buys always follow on the next bar, once any sell proceeds are cash.
        self.pending_buys = targets
        return sells


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
