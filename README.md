# Vortex Perp Drift — predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/rorkyendo/predicted-perps-week-01-vortex/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/rorkyendo/predicted-perps-week-01-vortex/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Live crypto perpetuals paper-trading bot for the make.fun
[predicted-perps-week-01](https://make.fun/competitions/predicted-perps-week-01)
race on [predicted.gg](https://predicted.gg), scored by annualized
MPPM (gamma = 10) over UTC calendar-day splits across the seven-day
window (Dec 26, 2026 23:48 UTC to Jan 2, 2027 23:48 UTC). Paid
places require MPPM > 0, beating the cash-par floor; ties break on
lower max drawdown, and any liquidation scores the -100 floor.

## Strategy

Gamma 10 punishes variance and drawdown far harder than it rewards
raw return, and one bad UTC day poisons every split. The bot
therefore trades small, selective, and flat when a day is decided:

- **Basket**: BTC, ETH and SOL perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`) — long or
  short, nothing else ever ordered, so out-of-class fills stay 0.
- **Cash ballast**: 2.0% of equity per tranche, at most two tranches
  per symbol, gross exposure hard-capped at 15%. At that size a 10%
  adverse crypto day costs roughly 1.5% of equity — liquidation is
  not a realistic outcome.
- **Entries**: only when the 1h EMA9/EMA21 spread, the 6h and 24h
  returns, and 15m EMA alignment all agree in one direction,
  realised 15m volatility is calm, and hourly funding is not
  strongly against the position. A second tranche needs 3+ hours
  elapsed and the first tranche at least +0.4% green; entries are
  spaced at least 2 hours per symbol so fees stay small against
  the moves harvested.
- **Exits**: -1.0% per-position stop, a trailing exit arming at
  +1.2% and leaving on a 0.5% give-back, exit on a strong opposite
  signal, a 36h time stop for stale positions, and flattening one
  hour before the deadline.
- **Daily-split protection**: a -0.30% UTC-day circuit breaker
  flattens everything and stands down for the rest of that day; a
  +0.50% UTC-day gain locks the split in the same way.
- **Fill floor**: entry thresholds relax if fills lag late in the
  week, with a last-resort small tranche in the strongest trend,
  keeping the week above the 10 window-fills gate without
  overtrading on normal days.
- **Prices**: predicted.gg serves no quotes by design; the bot
  reads Hyperliquid's public mids, candles and funding rates and
  executes market orders on predicted.gg.
- **Tagging**: every race order carries
  `client_order_id = mf1.<commit8>.<n>` with a counter persisted
  across restarts, so retries never reuse an id (the venue dedupes).

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` (the only scored sandbox artifact).
- `PREDICTED.json` — bind-by-receipt file linking this entry to the
  fresh predicted.gg agent (resting far-below-touch BTC-USD limit
  buy carrying the deterministic `mf1:` nonce; it never fills).
- `bind.py` — produced `PREDICTED.json` from the agent credentials.
- `bot.py` — the live trading bot, run on our own infrastructure
  across the seven-day window.

## Running

```sh
# bind (once, before submitting)
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
PREDICTED_AGENT_HANDLE=... python3 bind.py

# live bot across the race window
CT_API_KEY=... RACE_COMMIT8=<first 8 of submitted commit> \
BOT_STATE=bot-state.json python3 bot.py
```

API keys come from the environment only and are never committed.
Python 3 standard library only; no third-party dependencies.

## License

MIT — see `LICENSE`.
