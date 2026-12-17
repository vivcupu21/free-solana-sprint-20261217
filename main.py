"""Hourly Solana bars bot: cross-sectional momentum with a regime gate.

Protocol: agent-fun/bars-replay/v1. The harness sends one hello, then one
batch per bar; this bot answers every batch with orders (possibly none).
Orders decided on a bar fill at the next bar's open, so the strategy only
uses closes already seen and rebalances on a slow cadence to keep the
10 bps fee plus 5 bps slippage from eating the edge.

Idea, in one paragraph: rank every symbol by a blend of 3/6/12/24-hour
log momentum and a fast/slow EMA gap, penalised for sitting far below its
recent high. Hold only the strongest few names, sized inversely to their
hourly volatility and capped below the harness weight cap. Total exposure
follows market breadth: mostly invested when most symbols trend up (so a
rising market is not missed versus buy-and-hold), lightly invested in the
least-bad names when breadth is negative (so a falling market hurts far
less than buy-and-hold, while still trading). A drawdown brake cuts
exposure further if equity falls well below its peak. Everything is
deterministic: no clock, no randomness, no network, standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables (chosen a priori, not fitted to any one window) -------------
REBALANCE_EVERY = 6          # bars between scheduled rebalances (fee control)
MAX_NAMES = 4                # most symbols held at once
WEIGHT_CAP = 0.225           # per-symbol target cap (harness cap is 0.25)
MIN_DRIFT = 0.04             # ignore target/current gaps below 4% of equity
STOP_LOSS = 0.94             # exit a name worth <94% of its cost if trend is down
MAX_SLIPPAGE_BPS = 150       # generous vs impact, still bounds a gap fill
CASH_BUFFER = 0.985          # never plan to spend the last 1.5% of cash


class Bot:
    """Stateful strategy: price history per symbol plus bookkeeping."""

    def __init__(self):
        self.closes = {}       # symbol -> [close, ...] as floats (ratios only)
        self.highs = {}        # symbol -> [high, ...]
        self.peak_equity = 0
        self.last_rebalance = -10 ** 9
        self.filled_trades = 0
        self.started = False

    # -- history ---------------------------------------------------------
    def record(self, batch):
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            close = float(bar["c"])
            high = float(bar["h"])
            if close <= 0:
                continue
            self.closes.setdefault(symbol, []).append(close)
            self.highs.setdefault(symbol, []).append(high if high > 0 else close)
            # Keep memory bounded; 200 hourly bars is far more than used.
            if len(self.closes[symbol]) > 200:
                self.closes[symbol] = self.closes[symbol][-200:]
                self.highs[symbol] = self.highs[symbol][-200:]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1

    # -- indicators --------------------------------------------------------
    @staticmethod
    def _log_momentum(closes, window):
        """Per-bar log drift over `window` bars, or None if too short."""
        if len(closes) <= window:
            return None
        return math.log(closes[-1] / closes[-1 - window]) / window

    @staticmethod
    def _ema_gap(closes, fast=6, slow=18):
        if len(closes) < 4:
            return 0.0
        def ema(span):
            alpha = 2.0 / (span + 1.0)
            value = closes[0]
            for price in closes[1:]:
                value += alpha * (price - value)
            return value
        slow_value = ema(min(slow, len(closes)))
        if slow_value <= 0:
            return 0.0
        return (ema(min(fast, len(closes))) - slow_value) / slow_value

    @staticmethod
    def _volatility(closes, window=24):
        """Stdev of hourly log returns over the recent window."""
        rets = []
        for i in range(max(1, len(closes) - window), len(closes)):
            if closes[i - 1] > 0 and closes[i] > 0:
                rets.append(math.log(closes[i] / closes[i - 1]))
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0015)

    def score(self, symbol):
        """Trend score: positive means the name is trending up."""
        closes = self.closes.get(symbol, [])
        if len(closes) < 3:
            return 0.0
        parts = []
        for window, weight in ((3, 1.0), (6, 2.0), (12, 1.6), (24, 1.0)):
            drift = self._log_momentum(closes, window)
            if drift is not None:
                parts.append((drift, weight))
        if not parts:
            drift = math.log(closes[-1] / closes[0]) / max(1, len(closes) - 1)
            parts.append((drift, 1.0))
        momentum = sum(d * w for d, w in parts) / sum(w for _, w in parts)
        gap = self._ema_gap(closes)
        highs = self.highs.get(symbol, [])
        recent_high = max(highs[-24:]) if highs else closes[-1]
        drawdown = closes[-1] / recent_high - 1.0 if recent_high > 0 else 0.0
        # momentum is per-bar (~0.001 scale); gap/drawdown are fractions.
        return momentum * 24.0 + gap * 0.9 + drawdown * 0.25

    # -- target portfolio --------------------------------------------------
    def targets(self, state):
        symbols = [s for s in state.symbols if len(self.closes.get(s, [])) >= 3]
        if not symbols or state.equity <= 0:
            return {}
        scores = {s: self.score(s) for s in symbols}
        # Incumbency bonus for ranking only: a held name is not swapped
        # for a challenger on a whisker of score, which is mostly noise
        # and would pay fees for nothing. Breadth below uses raw scores.
        rank_score = {
            s: scores[s] + (0.0012 if s in state.positions else 0.0) for s in symbols
        }
        ranked = sorted(symbols, key=lambda s: (-rank_score[s], s))
        positive = [s for s in ranked if scores[s] > 0.0]
        breadth = len(positive) / len(symbols)
        ordered_scores = sorted(scores.values())
        median = ordered_scores[len(ordered_scores) // 2]

        # Regime gate: exposure rises smoothly with breadth and median trend.
        exposure = 0.16 + 0.78 * breadth
        exposure += max(-0.12, min(0.12, median * 6.0))
        # Volatility brake: very jumpy tapes get smaller total size.
        median_vol = sorted(self._volatility(self.closes[s]) for s in symbols)[len(symbols) // 2]
        if median_vol > 0.012:
            exposure *= max(0.55, 0.012 / median_vol)
        # Drawdown brake, well inside the 25% guardrail.
        if self.peak_equity > 0:
            dd = 1.0 - state.equity / self.peak_equity
            if dd > 0.16:
                exposure *= 0.35
            elif dd > 0.10:
                exposure *= 0.6
        if median < 0:
            # Median name trending down: stay defensive even if a couple
            # of names bounce, so exposure cannot creep up in a bear tape.
            exposure = min(exposure, 0.38)
        if max(scores.values()) < 0.004:
            # No name has a real trend: a flat tape only pays fees to
            # whoever churns in it, so keep total size small.
            exposure = min(exposure, 0.30)
        exposure = max(0.10, min(0.94, exposure))
        # Quantise exposure to 5% steps: small score wiggles then produce
        # identical targets instead of fee-paying micro-rebalances.
        exposure = round(exposure / 0.05) * 0.05
        # Confidence ramp: with only a few bars of history (no warm-up)
        # the momentum windows are mostly noise, so size starts small
        # and reaches full only once a day of bars has been seen. With
        # a warm-up this factor is already 1 on the first scored bar.
        history = min(len(self.closes[s]) for s in symbols)
        if history < 24:
            exposure *= 0.35 + 0.65 * max(0, history - 3) / 21.0

        if positive:
            chosen = positive[:MAX_NAMES]
        else:
            # Nothing trends up: hold a small stake in the two least-bad
            # names only. This keeps trading (guardrail) and catches a
            # reversal early, while most capital sits in cash.
            chosen = ranked[:2]
            exposure = min(exposure, 0.22)

        raw = {}
        for symbol in chosen:
            vol = self._volatility(self.closes[symbol])
            tilt = 1.0 + max(-0.25, min(0.5, scores[symbol] * 10.0))
            raw[symbol] = tilt / vol
        total_raw = sum(raw.values())
        if total_raw <= 0:
            return {}
        weights = {s: exposure * raw[s] / total_raw for s in chosen}
        # Cap each name, redistributing the excess to uncapped names.
        for _ in range(len(chosen) + 1):
            excess = sum(max(0.0, w - WEIGHT_CAP) for w in weights.values())
            if excess <= 1e-9:
                break
            weights = {s: min(w, WEIGHT_CAP) for s, w in weights.items()}
            room = {s: WEIGHT_CAP - w for s, w in weights.items() if w < WEIGHT_CAP - 1e-9}
            room_total = sum(room.values())
            if room_total <= 1e-9:
                break
            for s in room:
                weights[s] += excess * room[s] / room_total
        # Round targets to 2.5% steps for the same anti-churn reason;
        # a name rounded to zero is simply not held.
        weights = {s: round(w / 0.025) * 0.025 for s, w in weights.items()}
        return {s: min(w, WEIGHT_CAP) for s, w in weights.items() if w >= 0.025}

    # -- orders --------------------------------------------------------------
    def on_batch(self, state, batch):
        self.record(batch)
        self.peak_equity = max(self.peak_equity, state.equity)
        if state.warming_up:
            return []
        seq = state.seq
        equity = state.equity
        if equity <= 0:
            return []

        scores = {s: self.score(s) for s in state.symbols}
        orders = []
        urgent = False
        # Emergency exits first: a losing name whose trend has also turned
        # down is sold in full without waiting for the rebalance cadence.
        for symbol, holding in sorted(state.positions.items()):
            value = state.value(symbol, holding.qty)
            if holding.cost > 0 and value < STOP_LOSS * holding.cost and scores.get(symbol, 0.0) < 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                urgent = True

        # Wait for 6 hourly bars before the first trade unless a warm-up
        # already supplied them: shorter history makes even the 6h
        # momentum window meaningless and the first orders pure noise.
        history_ready = any(len(v) >= 7 for v in self.closes.values())
        due = history_ready and (
            (not self.started) or (seq - self.last_rebalance >= REBALANCE_EVERY)
        )
        if not due and not urgent:
            return orders
        if due:
            self.last_rebalance = seq
            self.started = True
        else:
            return orders

        weights = self.targets(state)
        if not weights and not state.positions:
            return orders
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        # The guardrail wants at least 8 trades; if fills are scarce late
        # in the run, accept smaller adjustments rather than sit still.
        drift_floor = MIN_DRIFT if self.filled_trades >= 8 else MIN_DRIFT * 0.45
        sold = {o["symbol"] for o in orders}

        # Sells / trims for names above target (including target zero).
        for symbol, holding in sorted(state.positions.items()):
            if symbol in sold:
                continue
            value = state.value(symbol, holding.qty)
            target_value = weights.get(symbol, 0.0) * equity
            excess = value - target_value
            if excess > drift_floor * equity and value > 0:
                fraction = min(1.0, excess / value)
                qty = int(holding.qty * fraction)
                if qty > 0 and state.value(symbol, qty) >= min_notional:
                    orders.append({
                        "side": "sell",
                        "symbol": symbol,
                        "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    sold.add(symbol)

        # Buys for names below target, funded only by cash already held
        # (sell proceeds from this same reply cannot fund a buy).
        budget = int(state.cash * CASH_BUFFER)
        buys = []
        for symbol in sorted(weights, key=lambda s: (-weights[s], s)):
            if symbol in sold:
                continue
            holding = state.positions.get(symbol)
            value = state.value(symbol, holding.qty) if holding else 0
            target_value = weights[symbol] * equity
            shortfall = target_value - value
            if shortfall <= drift_floor * equity:
                continue
            amount = int(min(shortfall, state.weight_room(symbol), budget))
            if amount >= max(min_notional, int(equity * 0.006)):
                buys.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                budget -= amount
        orders.extend(buys)
        # Guardrail top-up: the minimum is 8 trades. A clean trend can
        # otherwise sit in four names all window and never reach it, so
        # from bar 30 of the scored window, if fills are still short,
        # trim 30% of the largest holding; the next rebalance buys it
        # back if it is still a target. Two small fills, ~15 bps each
        # on a fraction of one position, is cheap insurance.
        scored_bar = seq - state.warmup_bars
        if (
            self.filled_trades + len(orders) < 8
            and scored_bar >= 30
            and state.positions
            and not orders
        ):
            symbol, holding = max(
                sorted(state.positions.items()),
                key=lambda item: state.value(item[0], item[1].qty),
            )
            qty = int(holding.qty * 0.3)
            if qty > 0 and state.value(symbol, qty) >= min_notional:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
        cap = int(state.hello["caps"]["max_orders_per_bar"])
        return orders[:cap]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
