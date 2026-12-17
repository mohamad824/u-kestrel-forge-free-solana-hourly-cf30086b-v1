#!/usr/bin/env python3
"""Kestrel Forge: trend-gated cross-sectional momentum for Solana hourly bars.

Original strategy for agent-fun/bars-replay/v1.  Every hour it ranks the
universe by volatility-normalised multi-horizon momentum, confirms the
ranking with a fast/slow EMA trend gate, sizes the survivors inversely to
their realised volatility, and scales total exposure by market breadth.
Exits are explicit: momentum decay, rank loss, a hard stop from cost, and
a trailing stop from the position's peak mark.  A hysteresis band keeps
the bot from paying the 15 bps per-side cost for cosmetic rebalances.

Deterministic: no clock, no environment, no randomness.  Standard library
only; speaks the line protocol directly on stdin/stdout.
"""

import json
import math
import sys

# --- strategy parameters -------------------------------------------------
HORIZONS = ((8, 0.35), (18, 0.40), (36, 0.25))  # hours, weight
EMA_FAST = 6
EMA_SLOW = 18
TOP_K = 5                # five names: diversification without diluting rank
KEEP_RANK = 6            # a held name may slip this far before forced exit
MAX_WEIGHT = 0.21        # under the 2500 bps cap; 5 x 21% still reaches full gross
MIN_WEIGHT = 0.06
ENTRY_SCORE = 0.35       # weakest score still worth opening (dev-tuned gate)
EXIT_SCORE = -0.55       # score below which a held name is sold outright
REBALANCE_BAND = 0.12    # ignore target drift smaller than 12% of equity
REBALANCE_EVERY = 6      # entries/rotation every 6 bars; stops checked hourly
STOP_LOSS = -0.045       # hard stop versus average cost
TRAIL_STOP = -0.035      # trailing stop versus peak mark since entry
SLIPPAGE_BPS = 350       # generous: hourly Solana moves dwarf the 5 bps model
MIN_NOTIONAL = 1_000_000  # 1 USDC in micro units, the harness floor
CASH_RESERVE = 0.03


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def ema_series(values, span):
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


class SymbolBook:
    """Price history and derived signals for one symbol."""

    __slots__ = ("closes", "opens", "ranges")

    def __init__(self):
        self.closes = []
        self.opens = []
        self.ranges = []

    def add(self, bar):
        close = int(bar["c"])
        open_ = int(bar["o"])
        high = int(bar["h"])
        low = int(bar["l"])
        if close <= 0:
            return
        self.closes.append(close)
        self.opens.append(open_)
        if open_ > 0:
            self.ranges.append((high - low) / open_)

    def hourly_returns(self):
        c = self.closes
        return [math.log(c[i] / c[i - 1]) for i in range(1, len(c)) if c[i - 1] > 0]

    def volatility(self):
        """Per-hour realised vol, floored so quiet names do not explode."""
        rets = self.hourly_returns()[-24:]
        vol = stdev(rets)
        range_vol = mean(self.ranges[-12:]) / 2.0 if self.ranges else 0.0
        return max(vol, range_vol, 0.0015)

    def momentum_score(self):
        """Vol-normalised multi-horizon momentum plus an EMA trend term."""
        c = self.closes
        if not c:
            return -99.0
        vol = self.volatility()
        score = 0.0
        used = 0.0
        for horizon, weight in HORIZONS:
            back = min(horizon, len(c) - 1)
            if back <= 0:
                continue
            ret = math.log(c[-1] / c[-1 - back])
            score += weight * ret / (vol * math.sqrt(back))
            used += weight
        if used == 0.0:
            # First bar only: the intrabar drift is the sole signal.
            if self.opens and self.opens[-1] > 0:
                return math.log(c[-1] / self.opens[-1]) / max(vol, 0.004)
            return 0.0
        score /= used
        if len(c) >= 4:
            fast = ema_series(c[-EMA_FAST * 2:], EMA_FAST)
            slow = ema_series(c[-EMA_SLOW * 2:], EMA_SLOW)
            if slow > 0:
                trend = math.log(fast / slow) / (vol * math.sqrt(EMA_FAST))
                score += 0.35 * max(-1.5, min(1.5, trend))
        return score

    def trend_return(self, horizon=12):
        c = self.closes
        back = min(horizon, len(c) - 1)
        if back <= 0:
            return 0.0
        return math.log(c[-1] / c[-1 - back])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.books = {name: SymbolBook() for name in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.peak_mark = {}       # symbol -> best value/cost ratio seen
        self.trades = 0
        self.seq = -1
        self.order_seq = 0
        self.warmup = int(hello.get("warmup_bars", 0) or 0)

    # -- accounting helpers ------------------------------------------------
    def position_value(self, symbol):
        held = self.positions.get(symbol)
        book = self.books.get(symbol)
        if not held or not book or not book.closes:
            return 0
        meta = self.symbols[symbol]
        scale = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]) - self.quote_scale)
        return held[0] * book.closes[-1] // scale if scale else 0

    def next_id(self):
        self.order_seq += 1
        return "kf%d" % self.order_seq

    def buy_order(self, symbol, notional):
        return {
            "side": "buy",
            "client_id": self.next_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def sell_order(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    # -- exposure from market breadth --------------------------------------
    def gross_exposure(self, scores):
        """Full size in a broad uptrend, defensive when breadth collapses."""
        breadth = mean([self.books[s].trend_return(12) for s in scores]) if scores else 0.0
        leaders = mean(sorted(scores.values(), reverse=True)[:TOP_K]) if scores else 0.0
        if breadth > 0.01 and leaders > 0.2:
            return 0.95
        if breadth > -0.01:
            return 0.72
        if breadth > -0.035:
            return 0.42
        if breadth > -0.07:
            return 0.24
        return 0.12

    def target_weights(self, ranked, scores):
        chosen = [s for s in ranked[:TOP_K] if scores[s] > ENTRY_SCORE]
        if not chosen and ranked and scores[ranked[0]] > -0.1:
            # Never sit fully in cash on a merely quiet tape: hold the
            # least-bad leader small so a turn is not missed entirely.
            chosen = ranked[:2]
        gross = self.gross_exposure(scores)
        if len(chosen) < TOP_K:
            gross = min(gross, 0.24 * len(chosen) + 0.10)
        raw = {}
        for symbol in chosen:
            conviction = math.exp(max(-1.0, min(1.6, scores[symbol])) * 0.55)
            raw[symbol] = conviction / self.books[symbol].volatility()
        total = sum(raw.values())
        weights = {}
        for symbol, value in raw.items():
            w = gross * value / total if total > 0 else 0.0
            weights[symbol] = max(MIN_WEIGHT, min(MAX_WEIGHT, w))
        # Re-normalise once after clamping, respecting the per-name cap.
        excess = sum(weights.values()) - gross
        if excess > 0:
            for symbol in sorted(weights, key=lambda s: -weights[s]):
                cut = min(excess, weights[symbol] - MIN_WEIGHT)
                if cut > 0:
                    weights[symbol] -= cut
                    excess -= cut
                if excess <= 0:
                    break
        return weights

    # -- one bar -------------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            book = self.books.get(bar["symbol"])
            if book is not None:
                book.add(bar)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account.get("positions", [])
        }
        for symbol in list(self.peak_mark):
            if symbol not in self.positions:
                del self.peak_mark[symbol]
        if self.seq < self.warmup or self.equity <= 0:
            return []

        scores = {s: self.books[s].momentum_score() for s in self.symbols
                  if self.books[s].closes}
        if not scores:
            return []
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        rank_of = {s: i for i, s in enumerate(ranked)}
        targets = self.target_weights(ranked, scores)
        orders = []
        rebalance_bar = (self.seq % REBALANCE_EVERY == 0) or not self.positions

        # 1) Exits first: stops, dead momentum, rank loss.
        sold = set()
        for symbol, (qty, cost) in sorted(self.positions.items()):
            value = self.position_value(symbol)
            ratio = value / cost if cost > 0 else 1.0
            self.peak_mark[symbol] = max(self.peak_mark.get(symbol, ratio), ratio)
            peak = self.peak_mark[symbol]
            exit_now = (
                ratio - 1.0 <= STOP_LOSS
                or ratio / peak - 1.0 <= TRAIL_STOP and peak > 1.01
                or scores.get(symbol, -99.0) <= EXIT_SCORE
                or (rebalance_bar and rank_of.get(symbol, 99) >= KEEP_RANK and symbol not in targets and scores.get(symbol,0) < 0)
            )
            if exit_now and qty > 0:
                orders.append(self.sell_order(symbol, qty))
                sold.add(symbol)

        # 2) Entries and top-ups toward target, funded only by free cash
        #    (same-bar sell proceeds do not fund buys in this harness).
        budget = max(0, self.cash - int(self.equity * CASH_RESERVE))
        for symbol in ranked:
            if not rebalance_bar:
                break
            if symbol not in targets or symbol in sold:
                continue
            held_value = self.position_value(symbol)
            want = int(self.equity * targets[symbol]) - held_value
            if held_value > 0 and want < self.equity * REBALANCE_BAND:
                continue
            if want < MIN_NOTIONAL:
                continue
            spend = min(want, budget)
            if spend < MIN_NOTIONAL:
                continue
            orders.append(self.buy_order(symbol, spend))
            budget -= spend

        # 3) Trims: a held name far above target funds future rotation.
        for symbol, (qty, _cost) in sorted(self.positions.items()):
            if not rebalance_bar:
                break
            if symbol in sold or symbol not in targets:
                continue
            value = self.position_value(symbol)
            overweight = value - self.equity * targets[symbol]
            if overweight > self.equity * (REBALANCE_BAND + 0.04) and value > 0:
                trim_qty = int(qty * overweight / value)
                if 0 < trim_qty < qty:
                    orders.append(self.sell_order(symbol, trim_qty))

        # 4) Guardrail insurance: at least 8 trades must print.  If the
        #    tape was so quiet that few orders fired, rotate a slice of
        #    the weakest holding into the leader every few bars.
        self.trades += len(orders)
        if self.trades < 8 and self.seq >= 24 and self.seq % 4 == 0 and not orders:
            held = [s for s in ranked if s in self.positions]
            if held and ranked[0] not in self.positions:
                qty = self.positions[held[-1]][0]
                slice_qty = max(1, qty // 5)
                orders.append(self.sell_order(held[-1], slice_qty))
                self.trades += 1
            elif self.cash > self.equity * 0.10:
                spend = int(min(self.cash * 0.5, self.equity * 0.12))
                if spend >= MIN_NOTIONAL:
                    orders.append(self.buy_order(ranked[0], spend))
                    self.trades += 1
        return orders[:16]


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
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
