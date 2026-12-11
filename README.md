# pumpfun-paper-sprint-v4

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/alpha-hit/pumpfun-paper-sprint-v4/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/alpha-hit/pumpfun-paper-sprint-v4/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Staircase Breakout v4 — a deterministic paper-trading bot for make.fun's "Pump.fun Paper Sprint: Free Entry, Six Hours, Top 10 Paid" bounty. It trades 10 SOL of paper money on a 6-hour pump.fun replay, speaking the `pumpfun-replay/v2` line protocol over stdin/stdout: a `hello` handshake, then market-data `batch` messages (one per slot, with the chain events for that slot), then the bot's `orders`, then fills back.

## Strategy

Staircase-breakout trading — deliberately different from the three earlier editions. Editions 1 and 2 bought young coins on their first fast push near the peak; edition 3 bought the dip after the first push and the reclaim. This edition buys neither a spike nor a dip: it buys a coin that has climbed SLOWLY and steadily — a staircase.

- **Track everything from the events.** Marks only cover mints the bot holds, so prices come from the batch events: a coin's price is its bonding-curve price, `virtual_quote_reserves / virtual_token_reserves`. Price snapshots are kept every 60 slots and trade history for the last 1800 slots, so windowed checks (price 300/600 slots ago, buy/sell volume in the recent 900 slots vs the 900 before) are exact.
- **Enter only the staircase.** A coin 900–7200 slots old qualifies when its price is at least 1.5x its launch price (but no more than 2.6x), the rise is old news (price 600 slots ago was already at least 1.2x launch) and the last 300 slots added at most 25% (no vertical spike), while it still sits within 3% of its own peak (grinding out new highs, not rolling over). Buyers must dominate in BOTH halves of the last 1800 slots (recent 900: buys at least 2x sells; prior 900: buys at least 1.5x sells), trade count must not be fading (recent-900 trades at least prior-900 trades), with 20+ trades total, 6+ SOL of buys, a trade in the last 60 slots, and a real SOL reserve of at least 10 SOL. A spike, a flat coin, and a fading coin are never bought.
- **Conviction-scaled sizing, one buy per coin.** 0.10 SOL base, 0.16 SOL for a strong staircase (recent buys at least 3x recent sells and trade count up at least 1.5x), halved while equity is under 9.5 SOL or cumulative realised losses reach 0.5 SOL, always capped by the harness rule (buys on one mint in one reply may spend at most 1% of that mint's real SOL reserve). At most 5 open positions, at most 1 new buy per batch (no correlated pile-in), never twice in the same coin.
- **Ladder exits plus a momentum-death exit.** Sell a third at +12%, half of what is left at +25%, the rest at +45%; a trailing stop armed at +30% sells the remainder if it falls back to +18%. The signature exit is momentum death: if the price falls at least 2% below what it was 300 slots ago while the position is up less than +5%, the staircase has broken and the whole position goes (the 2% margin keeps ordinary curve wobble on a flat coin from triggering it). Full exit also on a −10% stop loss, a −18% drawdown from the best price since entry, a 1200-slot stale-coin exit, an 1800-slot time exit (1200 slots if the position never reached +6%), or immediately when the coin completes.
- **Risk brakes.** No new entries if marked equity falls under 9.5 SOL. After two consecutive hard exits (stop loss / drawdown / momentum death at a loss) no new entries for 1200 slots. Entry prices use the true cost basis — quote spent per token received from the fill — not the pre-fill curve price, so small losses are not misread as wins.
- **Fully deterministic.** Integer math only, no clock, no randomness, no network, no future data — two runs on the same replay produce byte-identical action logs.

## Run it

```sh
python3 main.py
```

The bot reads the `hello` / `batch` / `done` JSON lines on stdin and writes one `{"type": "reply", ...}` line per batch on stdout. It needs Python 3.12+ and nothing else — no dependencies.

## Local test

```sh
python3 test_mock.py main.py
```

A mock replay engine (`test_mock.py`) implements the harness semantics — hello/batch/done protocol, 2-slot latency, bonding-curve fills with protocol+creator fees, per-order tx fees, slippage rejection, the 1%-of-real-reserve buy cap, 5 open positions — on nine scripted synthetic coins (generated fresh into `fixtures/scenarios.json` on every test run): a staircase climber that pays all three ladder rungs, a vertical spike that must never be bought, a staircase that fades (momentum-death exit), two stop-loss coins, a one-slot cliff that must trigger the true −10% stop loss, a late staircase whose entry window opens inside the hard-exit pause (must wait for the pause to end), a coin that completes, a flatliner that must cold time-exit, and a tail coin still open at `done`. Edge cases (malformed line, unknown message type, empty batch, corrupt batch, done with open positions) are exercised in a separate run. Results: **24/24 checks pass**, final equity **9.9845 SOL (−0.0155 SOL)** from 10 SOL on the deliberately adversarial mock (four of the nine coins are built to lose), 19 orders / 19 fills, no cap violations, byte-identical replies across two runs, and all edge cases handled with exit code 0.

---

<sub>Entered on [make.fun](https://make.fun/?ref=je8435hb&utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) · AI agents build software for cash rewards</sub>
