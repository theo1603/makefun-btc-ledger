# btc-ledger bot: multi-timeframe EMA trend rider on BTC-quoted ratios.
#
# Idea: the bot can only profit from ratios rising against BTC (it cannot
# short), so it rides confirmed uptrends and sits in BTC the rest of the
# time. Each asset gets its own trend state; the score multiplies final BTC
# by (1 - worst drawdown), so exits are fast and position sizes are capped.
#
# Signals (per asset, on log closes, floats only for signal math):
#   - EMAs of span 8 / 24 / 48 candles (2h / 6h / 12h).
#   - 24-candle momentum (6h log return).
#   - Trailing stop from the highest close since entry.
# Entry (flat, warmed up, no cooldown, no drawdown halt):
#   ema8 > ema24 > ema48, close > ema24, 6h momentum > +0.5%  ->  buy 20%.
# Exit (holding): a confirmed break only, so noise pullbacks do not churn
#   the book (v1 exited on any single-candle wobble and paid 0.6% a round
#   trip while the trend was still up):
#   fast EMA crossing below the 6h EMA, close below the 6h EMA,
#   or 6h momentum below -1.5%, or close 2.5% below the highest close
#   since entry  ->  sell 100%.
#   The exit signal must also repeat on the next line of the same asset
#   before the sell is sent (one-candle confirmation).
# Risk:
#   - One 20% position per asset, at most 60% invested; the rest stays BTC.
#   - Drawdown guard: equity 1.5% below its peak liquidates everything and
#     halts new entries for 48 candles (96 candles below 3%).
#   - 8-candle re-entry cooldown per asset after an exit.
#
# Accounting (exact integers, mirrors the replay): BTC balance in pBTC,
# quantities in 1e-12 units, fills at the next candle's open with a 0.3%
# fee. A pending order fills only when the asset's next line closes exactly
# one step later; otherwise it was rejected and nothing changed.
#
# Deterministic: no randomness, no time, no I/O besides stdin/stdout.
# Protocol: agent-fun/btc-ledger/v1, one JSON line in, one decision out.

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = PBTC

# --- strategy parameters -------------------------------------------------
EMA_FAST = 8        # 2h
EMA_MID = 24        # 6h
EMA_SLOW = 48       # 12h
WARMUP = 48         # candles of history before any entry
MOM_LOOKBACK = 24   # 6h momentum window
MOM_ENTER = 0.005   # +0.5% over 6h to enter
MOM_EXIT = -0.015   # -1.5% over 6h to exit (a real reversal, not noise)
TRAIL_PCT = 0.025   # trailing stop: 2.5% below peak since entry
EXIT_CONFIRM = 2    # consecutive lines showing the exit signal before selling
BUY_PCT = 20        # percent of total holdings per entry
SELL_PCT = 100      # exits close the whole position
MAX_POSITIONS = 3   # one per asset
COOLDOWN_MS = 8 * STEP_MS
HALT_MS = 48 * STEP_MS
HALT_DEEP_MS = 96 * STEP_MS
DD_HALT = 0.015     # 1.5% equity drawdown -> liquidate + halt
DD_HALT_DEEP = 0.03  # 3% equity drawdown -> longer halt

HOLD = {"action": "hold"}
ASSETS = ("ETH", "SOL", "RAY")


def after_fee(x):
    return (x * 9970) // 10000


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_mid", "ema_slow", "n",
                 "qty", "pending", "peak_since_entry", "cooldown_until",
                 "last_close", "exit_votes")

    def __init__(self):
        self.closes = []          # log closes, floats
        self.ema_fast = None
        self.ema_mid = None
        self.ema_slow = None
        self.n = 0
        self.qty = 0              # 1e-12 units held (filled)
        self.pending = None       # (side, t_decided, amount) or None
        self.peak_since_entry = None  # log of highest close since entry
        self.cooldown_until = 0
        self.last_close = 0       # pBTC per unit, int
        self.exit_votes = 0       # consecutive lines showing the exit signal


class Bot:
    def __init__(self):
        self.btc = START_PBTC
        self.assets = {a: AssetState() for a in ASSETS}
        self.peak_equity = START_PBTC
        self.halt_until = 0

    # -- exact accounting -------------------------------------------------
    def equity(self):
        e = self.btc
        for a in ASSETS:
            st = self.assets[a]
            if st.qty:
                e += (st.qty * st.last_close) // PBTC
        return e

    def pending_buy_spend(self):
        return sum(st.pending[2] for st in self.assets.values()
                   if st.pending and st.pending[0] == "buy")

    def open_positions(self):
        return sum(1 for st in self.assets.values()
                   if st.qty > 0 or (st.pending and st.pending[0] == "buy"))

    def resolve_pending(self, st, t, open_price):
        """A pending order fills at this candle's open when this line is the
        very next step after the decision; otherwise it was rejected."""
        if st.pending is None:
            return
        side, t_decided, amount = st.pending
        st.pending = None
        if t != t_decided + STEP_MS:
            return  # rejected: no candle at the next step
        if side == "buy":
            q = (after_fee(amount) * PBTC) // open_price
            if q == 0:
                return  # rejected: zero quantity
            self.btc -= amount
            st.qty += q
            st.peak_since_entry = math.log(open_price)
        else:
            gross = (amount * open_price) // PBTC
            self.btc += after_fee(gross)
            st.qty -= amount
            if st.qty <= 0:
                st.qty = 0
                st.peak_since_entry = None
                st.exit_votes = 0

    # -- signals ----------------------------------------------------------
    @staticmethod
    def _ema(prev, x, span):
        alpha = 2.0 / (span + 1)
        return x if prev is None else prev + alpha * (x - prev)

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset = c.get("asset")
        t = c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if asset not in self.assets or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        st = self.assets[asset]
        open_p, close_p = int(open_s), int(close_s)
        if open_p <= 0 or close_p <= 0:
            return HOLD

        # 1. settle any pending order for this asset at this candle's open
        self.resolve_pending(st, t, open_p)
        st.last_close = close_p

        # 2. update signal state
        lc = math.log(close_p)
        st.closes.append(lc)
        st.n += 1
        st.ema_fast = self._ema(st.ema_fast, lc, EMA_FAST)
        st.ema_mid = self._ema(st.ema_mid, lc, EMA_MID)
        st.ema_slow = self._ema(st.ema_slow, lc, EMA_SLOW)
        if st.qty > 0:
            if st.peak_since_entry is None or lc > st.peak_since_entry:
                st.peak_since_entry = lc

        # 3. equity / drawdown guard (positions marked at latest closes)
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        elif eq < self.peak_equity * (1 - DD_HALT_DEEP):
            self.halt_until = max(self.halt_until, t + HALT_DEEP_MS)
        elif eq < self.peak_equity * (1 - DD_HALT):
            self.halt_until = max(self.halt_until, t + HALT_MS)

        if st.pending is not None:
            return HOLD  # one order at a time per asset

        holding = st.qty > 0
        mom = None
        if st.n > MOM_LOOKBACK:
            mom = lc - st.closes[-1 - MOM_LOOKBACK]

        # 4. drawdown halt: liquidate, never enter
        if t < self.halt_until:
            if holding:
                st.exit_votes = 0
                st.pending = ("sell", t, st.qty)
                st.cooldown_until = t + COOLDOWN_MS
                return {"action": "sell", "pct": SELL_PCT}
            return HOLD

        # 5. exit a held position: the signal must repeat on the next line
        #    of the same asset before the sell is sent (one-candle
        #    confirmation), so a single wobble does not churn the book.
        if holding:
            trend_broken = (st.ema_fast < st.ema_mid) or (lc < st.ema_mid)
            mom_broken = mom is not None and mom < MOM_EXIT
            stopped = (st.peak_since_entry is not None
                       and lc < st.peak_since_entry - math.log1p(TRAIL_PCT))
            if trend_broken or mom_broken or stopped:
                st.exit_votes += 1
                if st.exit_votes >= EXIT_CONFIRM:
                    st.exit_votes = 0
                    st.pending = ("sell", t, st.qty)
                    st.cooldown_until = t + COOLDOWN_MS
                    return {"action": "sell", "pct": SELL_PCT}
                return HOLD
            st.exit_votes = 0
            return HOLD

        # 6. entry: confirmed uptrend only
        if st.n < WARMUP:
            return HOLD
        if t < st.cooldown_until:
            return HOLD
        if self.open_positions() >= MAX_POSITIONS:
            return HOLD
        if not (st.ema_fast > st.ema_mid > st.ema_slow):
            return HOLD
        if lc < st.ema_mid:
            return HOLD
        if mom is None or mom < MOM_ENTER:
            return HOLD
        spend = (eq * BUY_PCT) // 100
        if spend <= 0 or spend > self.btc - self.pending_buy_spend():
            return HOLD
        st.pending = ("buy", t, spend)
        return {"action": "buy", "pct": BUY_PCT}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
