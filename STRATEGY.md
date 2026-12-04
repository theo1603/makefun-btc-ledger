# STRATEGY.md — makefun-btc-ledger

## The game

The bot starts with 1 BTC of paper money and trades ETH, SOL and RAY
against BTC on 15-minute candles. Every trade pays a 0.3% fee and must be
20–100% of total holdings. Orders fill at the asset's next candle open.
The score is final BTC × (1 − worst drawdown), so protecting the equity
peak matters as much as catching upside — and an entry needs at least one
filled trade to take a prize at all.

## The idea

The bot cannot short: it only profits when an asset's ratio rises against
BTC. So it rides confirmed uptrends and sits in BTC the rest of the time.
Each asset is judged on its own trend state, positions are small (20% of
equity each, at most three at once), and exits need confirmation, because
a round trip costs 0.6% in fees and a single-candle wobble is not a trend
change.

## Signals (per asset, on log closes)

- EMAs of span 8 / 24 / 48 candles (2h / 6h / 12h).
- 24-candle momentum: the 6-hour log return.
- A trailing stop from the highest close since entry.

## Entry (flat, warmed up, no cooldown, no drawdown halt)

All of these must hold:

- `EMA8 > EMA24 > EMA48` and close above EMA24 — the trend is aligned.
- 6h momentum above +0.5%.
- At least 48 candles of history for the asset.
- Fewer than 3 open positions, and no re-entry cooldown running for the
  asset (8 candles after an exit).

Then buy 20% of total holdings. The spend is computed from the bot's own
exact-integer ledger (BTC in pBTC, quantities in 1e-12 units), mirroring
the replay: a buy is only sent when the spend fits the BTC balance after
subtracting buys still waiting to fill.

## Exit (holding)

A break is only acted on when the exit signal repeats on the next line of
the same asset (one-candle confirmation, two consecutive votes). Any of
these counts as the signal:

- fast EMA crossing below the 6h EMA, or close below the 6h EMA;
- 6h momentum below −1.5%;
- close 2.5% below the highest close since entry (trailing stop).

On confirmation the whole position is sold (100%). A single line showing
the signal, followed by a line that does not, resets the vote count.

## Drawdown guard

Equity is marked at the latest close of every position, per line. If it
falls 1.5% below its peak, every position is liquidated at once and no new
entries are taken for 48 candles; below 3%, the halt is 96 candles. The
halt keeps extending while equity stays under the threshold. This guard
bypasses the exit confirmation — it is a risk control, not a trend call.

## Accounting

All money math is exact integers: BTC in pBTC, quantities in 1e-12 units,
fills at the next candle's open with a 0.3% fee taken as
`floor(x × 9970 / 10000)`. A pending order fills only when the asset's
next line closes exactly one step after the decision; otherwise it was
rejected and nothing changed. Signal math (EMAs, momentum, trailing stop)
uses floats on log closes only — it never touches the money.

## Determinism

No randomness, no clock, no network, no I/O besides stdin/stdout. The
same candle feed always produces the same decisions, so the harness's
two runs agree byte for byte.

## Measured behaviour (practice window, 2026-12-01–2026-12-04, 288 steps)

- Score 0.9692 BTC, final 0.9847 BTC, worst drawdown 1.57%, 16 filled
  trades (ETH 4, SOL 6, RAY 6), 0 rejected orders. Verified with the
  kit's own `grade-local` (process driver), which reproduced the run.
- The same bot on later slices of the practice data (starting 18h and
  36h in) scored 0.9704 and 1.0184 BTC, so the behaviour is not tuned to
  one stretch of candles.
- For reference, the kit's momentum baseline scores 0.6209 BTC on the
  same window (440 trades, 21.2% drawdown): churn is what loses here.

## What was tried and rejected

- Exiting on the first signal line (no confirmation): slightly worse on
  the full practice window and churnier.
- A 16-candle re-entry cooldown instead of 8: worse on all three
  practice slices.
- Closing below the 12h EMA instead of the 6h EMA as the exit trigger:
  no consistent gain; the 6h trigger plus confirmation is kept.
- 25–30% positions, looser/tighter momentum entry, a 1% drawdown halt,
  at most 2 positions: each helped one slice of the practice data and
  hurt another, so none was adopted — the final window is a different
  three days and the design values are kept.
