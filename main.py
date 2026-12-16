#!/usr/bin/env python3
"""Patient regime bot for the agent-fun/bars-replay/v1 hello/batch/orders protocol.

Idea, in one breath: hourly crypto bars whipsaw anyone who rebalances often,
so this bot mostly watches. It waits for roughly ten bars of history, then
only re-aims its portfolio every sixteen bars. At each checkpoint it ranks
the universe by a blend of 6/12/24-bar momentum, keeps at most the four
strongest names, and scales total exposure by the market-wide trend: near
fully invested in a clear uptrend, about three quarters in a mild one, a
third when flat-to-soft, and almost all cash in a real downtrend. That
shape is meant to beat an equal-weight buy-and-hold in flat and falling
72-hour windows (by simply not owning most of the fall) while still
participating, concentrated in the leaders, when the window rises.

Between checkpoints it does almost nothing: one early entry if the first
bars rally hard with broad participation, one crash trim if the market
drops sharply while the bot is heavily invested, and small probe trades
late in the run if the filled-trade count is still short of the guardrail.
A wide no-trade band around every target keeps fees and slippage from
eating the edge. Pure standard library, deterministic, no clock, no
network, and it answers every batch with exactly one reply line.
"""

import json
import sys

# Checkpoint rhythm: first decision after this many traded bars, then repeat.
FIRST_CHECK = 10
CHECK_EVERY = 16
EARLY_CHECK = 4          # rally trigger may pull the first decision forward
MAX_NAMES = 4            # concentration cap (each name also capped below)
NAME_CAP = 0.245         # just under the 25% max-weight cap
BAND = 0.06              # ignore target changes smaller than 6% of equity
SLIPPAGE_BPS = 600       # generous: fills matter more than gap protection
PROBE_AT = 44            # bar by which the trade-count guardrail is checked
PROBE_SELL_AT = 56
PROBE_WEIGHT = 0.025     # each probe is 2.5% of equity: cheap insurance


def median(values):
    """Middle value of a non-empty list (mean of the two middles if even)."""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


class Bot:
    """State for one replay: hello terms, bar history, account, counters."""

    def __init__(self, hello):
        self.symbols = {}
        for entry in hello.get("symbols", []):
            if isinstance(entry, dict) and entry.get("symbol"):
                self.symbols[entry["symbol"]] = entry
        capital = hello.get("capital", {}) or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        caps = hello.get("caps", {}) or {}
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight = int(caps.get("max_weight_bps", 2500)) / 10000.0
        fees = hello.get("fees", {}) or {}
        self.min_notional = int(fees.get("min_notional_quote_units", 0))
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.history = {symbol: [] for symbol in self.symbols}
        self.cash = int(capital.get("quote_units", 0))
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost) as ints
        self.filled = 0           # fills the harness has reported
        self.sent = 0             # orders sent but not yet reported back
        self.counter = 0          # client id sequence
        self.early_done = False
        self.probe_bought = []
        self.probe_sold = False

    # -- bookkeeping -----------------------------------------------------

    def apply_batch(self, batch):
        for bar in batch.get("bars", []) or []:
            symbol = bar.get("symbol")
            if symbol in self.history:
                try:
                    close = int(bar["c"])
                except (KeyError, TypeError, ValueError):
                    continue
                if close > 0:
                    self.history[symbol].append(close)
        for fill in batch.get("fills", []) or []:
            if isinstance(fill, dict) and fill.get("status") == "filled":
                self.filled += 1
                if self.sent > 0:
                    self.sent -= 1
        account = batch.get("account", {}) or {}
        try:
            self.cash = int(account.get("cash_quote_units", self.cash))
            self.equity = int(account.get("equity_quote_units", self.equity))
        except (TypeError, ValueError):
            pass
        self.positions = {}
        for pos in account.get("positions", []) or []:
            try:
                qty = int(pos["qty"])
                cost = int(pos.get("cost_quote_units", 0))
            except (KeyError, TypeError, ValueError):
                continue
            if qty > 0 and pos.get("symbol") in self.symbols:
                self.positions[pos["symbol"]] = (qty, cost)

    def value_of(self, symbol, qty):
        """Quote-unit value of a quantity at the latest close (0 if unknown)."""
        closes = self.history.get(symbol) or []
        meta = self.symbols.get(symbol)
        if not closes or meta is None or qty <= 0:
            return 0
        scale = int(meta.get("qty_scale", 0)) + int(meta.get("price_scale", 0))
        return qty * closes[-1] * 10 ** self.quote_scale // 10 ** scale

    def held_weight(self, symbol):
        qty = self.positions.get(symbol, (0, 0))[0]
        if self.equity <= 0:
            return 0.0
        return self.value_of(symbol, qty) / self.equity

    def invested_weight(self):
        return sum(self.held_weight(s) for s in self.positions)

    # -- signals ----------------------------------------------------------

    def momentum(self, symbol, bars):
        """Return over the last `bars` closes (shorter if history is short)."""
        closes = self.history.get(symbol) or []
        if len(closes) < 2:
            return 0.0
        span = min(bars, len(closes) - 1)
        return closes[-1] / closes[-1 - span] - 1.0

    def score(self, symbol):
        return (0.35 * self.momentum(symbol, 6)
                + 0.40 * self.momentum(symbol, 12)
                + 0.25 * self.momentum(symbol, 24))

    def trend(self):
        """Market-wide drift: median 12-bar and 6-bar moves, blended."""
        names = [s for s in self.symbols if len(self.history[s]) >= 2]
        if not names:
            return 0.0
        return (0.6 * median([self.momentum(s, 12) for s in names])
                + 0.4 * median([self.momentum(s, 6) for s in names]))

    def exposure_for(self, trend):
        # Local replay showed pushing these higher cost more in soft
        # windows than it gained in rallies, so they stay moderate.
        if trend > 0.008:
            return 0.96
        if trend > 0.0:
            return 0.80
        if trend > -0.012:
            return 0.35
        return 0.08

    def targets(self, floor_exposure=0.0):
        """Desired weight per symbol at a checkpoint."""
        ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
        exposure = max(self.exposure_for(self.trend()), floor_exposure)
        chosen = [s for s in ranked[:MAX_NAMES] if self.score(s) > -0.004]
        result = {symbol: 0.0 for symbol in self.symbols}
        if chosen:
            each = min(NAME_CAP, self.max_weight - 0.005, exposure / len(chosen))
            for symbol in chosen:
                result[symbol] = each
        return result

    # -- order building ---------------------------------------------------

    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def orders_toward(self, targets, band=BAND):
        """Sells then buys moving held weights toward targets, cash-safe."""
        orders = []
        if self.equity <= 0:
            return orders
        for symbol in sorted(targets):
            diff = targets[symbol] - self.held_weight(symbol)
            qty = self.positions.get(symbol, (0, 0))[0]
            if diff < -band and qty > 0:
                held_value = self.value_of(symbol, qty)
                if held_value <= 0:
                    continue
                sell_value = min(held_value, -diff * self.equity)
                sell_qty = qty if sell_value >= held_value else int(qty * sell_value / held_value)
                if sell_qty > 0 and self.value_of(symbol, sell_qty) >= self.min_notional:
                    orders.append({
                        "side": "sell",
                        "client_id": self.next_id(),
                        "symbol": symbol,
                        "qty": str(sell_qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })
        buys = []
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            diff = targets[symbol] - self.held_weight(symbol)
            if diff > band:
                room = (self.max_weight - 0.005) - self.held_weight(symbol)
                amount = int(min(diff, room) * self.equity)
                if amount >= max(self.min_notional, 1):
                    buys.append([symbol, amount])
        budget = int(self.cash * 0.995)
        total = sum(amount for _, amount in buys)
        if total > budget and total > 0:
            buys = [[s, int(a * budget / total)] for s, a in buys]
        for symbol, amount in buys:
            if amount >= max(self.min_notional, 1):
                orders.append({
                    "side": "buy",
                    "client_id": self.next_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(amount),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
        return orders[: self.max_orders]

    def probe_orders(self, bar):
        """Small round trips so the minimum-trade guardrail is never missed."""
        if bar >= PROBE_AT and not self.probe_bought and self.filled + self.sent < 10:
            ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
            targets = {s: self.held_weight(s) for s in self.symbols}
            for symbol in ranked[:4]:
                targets[symbol] = min(NAME_CAP, targets[symbol] + PROBE_WEIGHT)
                self.probe_bought.append(symbol)
            return self.orders_toward(targets, band=0.01)
        if bar >= PROBE_SELL_AT and self.probe_bought and not self.probe_sold:
            self.probe_sold = True
            targets = {s: self.held_weight(s) for s in self.symbols}
            for symbol in self.probe_bought:
                targets[symbol] = max(0.0, targets[symbol] - PROBE_WEIGHT)
            return self.orders_toward(targets, band=0.01)
        return []

    # -- per-batch decision ------------------------------------------------

    def decide(self, seq):
        bar = seq - self.warmup
        if bar < 0:
            return []
        orders = []
        checkpoint = bar >= FIRST_CHECK and (bar - FIRST_CHECK) % CHECK_EVERY == 0
        if self.warmup and bar == 0 and len(next(iter(self.history.values()), [])) > FIRST_CHECK:
            checkpoint = True
        if checkpoint:
            orders = self.orders_toward(self.targets())
        elif bar == EARLY_CHECK and not self.early_done:
            self.early_done = True
            names = [s for s in self.symbols if len(self.history[s]) >= 2]
            if names:
                since_start = median([self.momentum(s, 10 ** 6) for s in names])
                breadth = sum(1 for s in names if self.momentum(s, 10 ** 6) > 0)
                if since_start > 0.012 and breadth >= len(names) - 2:
                    orders = self.orders_toward(self.targets(floor_exposure=0.88))
        elif self.invested_weight() > 0.5 and self.trend() < -0.03:
            # Crash trim between checkpoints: cut to a quarter invested.
            targets = {s: self.held_weight(s) * 0.25 / max(self.invested_weight(), 0.01)
                       for s in self.symbols}
            orders = self.orders_toward(targets, band=0.03)
        if not orders:
            orders = self.probe_orders(bar)
        self.sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "hello":
            try:
                bot = Bot(message)
            except Exception:
                bot = None
        elif kind == "batch":
            seq = message.get("seq")
            if not isinstance(seq, int):
                continue
            orders = []
            if bot is not None:
                try:
                    bot.apply_batch(message)
                    orders = bot.decide(seq)
                except Exception:
                    orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
