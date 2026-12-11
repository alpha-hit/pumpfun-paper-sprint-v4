#!/usr/bin/env python3
"""Staircase Breakout v4 -- sustained-accumulation breakout trader.

Line protocol (pumpfun-replay/v2) over stdin/stdout:

  hello -> {"type": "hello", "protocol": "pumpfun-replay/v2", "seed": ...,
            "universe": {...}, "capital": {"lamports": "10000000000"},
            "caps": {"max_open_positions": 5,
                     "max_order_bps_of_real_reserve": 100,
                     "max_orders_per_batch": 16, "shorts": false,
                     "leverage": false},
            "latency_slots": 2,
            "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                     "base_fee_lamports": "5000",
                     "priority_fee_lamports": "100000",
                     "failed_tx_bps": 200}}
  batch -> {"type": "batch", "seq": n, "slot": s, "events": [...],
            "marks": [...], "fills": [...],
            "account": {"cash_lamports": ..., "positions": [...]}}
  done  -> {"type": "done", "seq": n, "reason": "end_of_data", "account": {...}}

The bot answers every batch with one reply line:
  {"type": "reply", "seq": n, "orders": [...]}
Buy:  {"side": "buy", "client_id": "b000001", "mint": "...",
       "quote_lamports": "200000000", "max_slippage_bps": 500}
Sell: {"side": "sell", "client_id": "s000001", "mint": "...",
       "token_amount": "12345", "max_slippage_bps": 1000}

Marks are only sent for mints the bot holds or has pending orders on, so
prices come from the batch events themselves: a coin's price is its
bonding-curve price virtual_quote_reserves / virtual_token_reserves.

Strategy (original design; fully deterministic -- a pure function of the
batches received so far, integer math only, no clock, no randomness,
no network, no future data):

  * Staircase entry, not spike chasing. Editions 1-2 bought young coins
    on their first fast push near the peak; edition 3 bought the dip
    after the first push and the reclaim. This edition buys neither: it
    buys a coin that has climbed SLOWLY and steadily -- a staircase.
    A coin 900..7200 slots old qualifies only when its price is at
    least 1.5x launch but the rise is old news (price 600 slots ago was
    already >= 1.2x launch) and the last 300 slots added at most 25%
    (no vertical spike), while it still sits within 3% of its own peak
    (grinding out new highs, not rolling over). Buyers must dominate in
    BOTH halves of the last 1800 slots (recent 900: buys >= 2x sells;
    prior 900: buys >= 1.5x sells), trade count must not be fading
    (recent-900 trades >= prior-900 trades), with 20+ trades total,
    6+ SOL of buys, a trade in the last 60 slots, and a real SOL
    reserve of at least 10 SOL.
  * Reserve-scaled, conviction-tiered sizing. One buy per coin, at most
    one new buy per batch, at most 5 open positions. Base 0.10 SOL;
    0.16 SOL for a strong staircase (recent buys >= 3x recent sells
    and trade count up at least 1.5x); halved while equity is under
    9.5 SOL or cumulative realised losses reach 0.5 SOL. Every buy is
    capped by the harness rule (at most 1% of the mint's real SOL
    reserve per reply).
  * Ladder exits plus a momentum-death exit. Sell a third at +12%,
    half of what is left at +25%, the rest at +45%; a trailing stop
    armed at +30% sells the remainder if it falls back to +18%. The
    signature exit is momentum death: if the price falls at least 2%
    below what it was 300 slots ago while the position is up less than
    +5%, the staircase has broken and the whole position goes. Full exit also
    on a -10% stop loss, a -18% drawdown from the best price since
    entry, a 1200-slot stale-coin exit, an 1800-slot time exit (1200
    slots if the position never reached +6%), or immediately when the
    coin completes.
  * Risk brakes. No new entries if marked equity falls under 9.5 SOL.
    After two consecutive hard exits (stop loss / drawdown) no new
    entries for 1200 slots. The harness flattens everything at the
    end of the window.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy knobs (all in lamports / slots / integer ratios) -------------
BASE_BUY_LAMPORTS = 100_000_000        # 0.10 SOL per entry
STRONG_BUY_LAMPORTS = 160_000_000      # 0.16 SOL for a strong staircase
MIN_BUY_LAMPORTS = 20_000_000          # 0.02 SOL
MIN_AGE_SLOTS = 900
MAX_AGE_SLOTS = 7200                   # ~48 min at ~2.5 slots/s
RECENT_TRADE_SLOTS = 60
MIN_TRADES = 20
MIN_TRADES_RECENT = 8                  # trades in the recent 900 slots
MIN_TRADES_PRIOR = 5                   # trades in the prior 900 slots
MIN_BUY_SOL_LAMPORTS = 6_000_000_000   # 6 SOL of buys since launch
MIN_REAL_RESERVE_LAMPORTS = 10_000_000_000  # 10 SOL real reserve
# Entry price filters (ratios vs launch price).
RISE_NUM = 150                        # price >= 1.5x launch
RISE_DEN = 100
RISE_CAP_NUM = 260                     # price <= 2.6x launch
RISE_CAP_DEN = 100
OLD_RISE_NUM = 120                     # price 600 slots ago >= 1.2x launch
OLD_RISE_DEN = 100
SPIKE_NUM = 125                        # price now <= 1.25x price 300 ago
SPIKE_DEN = 100
PEAK_HOLD_NUM = 97                     # price >= 0.97x its peak
PEAK_HOLD_DEN = 100
# Volume dominance: recent 900 slots, then the 900 before them.
DOM_RECENT_NUM = 2                     # recent buys >= 2x recent sells
DOM_RECENT_DEN = 1
DOM_PRIOR_NUM = 3                      # prior buys >= 1.5x prior sells
DOM_PRIOR_DEN = 2
STRONG_DOM_NUM = 3                     # strong: recent buys >= 3x sells
STRONG_DOM_DEN = 1
GROWTH_NUM = 3                         # strong: trades up >= 1.5x
GROWTH_DEN = 2
WINDOW_SLOTS = 900
SNAPSHOT_EVERY_SLOTS = 60
SNAPSHOT_KEEP_SLOTS = 1200
TRADE_KEEP_SLOTS = 1800
# Ladder exits (ratios vs entry price).
LADDER1_NUM = 112                      # sell a third at +12%
LADDER1_DEN = 100
LADDER2_NUM = 125                      # sell half of the rest at +25%
LADDER2_DEN = 100
LADDER3_NUM = 145                      # sell the rest at +45%
LADDER3_DEN = 100
STOP_LOSS_NUM = 90                     # -10%
STOP_LOSS_DEN = 100
DRAWDOWN_NUM = 82                      # -18% from best since entry
DRAWDOWN_DEN = 100
TRAIL_ARM_NUM = 130                    # arm trailing stop at +30%
TRAIL_ARM_DEN = 100
TRAIL_EXIT_NUM = 118                   # exit if back to +18%
TRAIL_EXIT_DEN = 100
DEATH_GAIN_NUM = 105                   # momentum death only if up < +5%
DEATH_GAIN_DEN = 100
TIME_EXIT_NEVER_UP_NUM = 106           # +6% threshold for the short clock
TIME_EXIT_NEVER_UP_DEN = 100
MAX_HOLD_SLOTS = 1800
MAX_HOLD_SLOTS_COLD = 1200
STALE_EXIT_SLOTS = 1200
EQUITY_BRAKE_LAMPORTS = 9_500_000_000  # stop new entries under 9.5 SOL
LOSS_BUDGET_LAMPORTS = 500_000_000     # halve size after 0.5 SOL lost
HARD_EXIT_PAUSE = 2                    # pause after 2 consecutive hard exits
HARD_EXIT_PAUSE_SLOTS = 1200
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1000
CASH_RESERVE_LAMPORTS = 5_000_000      # keep a little cash for tx fees


def to_int(value):
    """Parse a u64 that arrives as a JSON string (or, defensively, a number)."""
    if type(value) is int:
        return value
    return int(str(value))


def price_at_least(vq, vt, b_vq, b_vt, num, den):
    """True when vq/vt >= (num/den) * (b_vq/b_vt), all integer math."""
    return vq * b_vt * den >= b_vq * vt * num


def price_at_most(vq, vt, b_vq, b_vt, num, den):
    """True when vq/vt <= (num/den) * (b_vq/b_vt), all integer math."""
    return vq * b_vt * den <= b_vq * vt * num


class Coin:
    __slots__ = ("mint", "birth_slot", "birth_vq", "birth_vt", "vq", "vt",
                 "rq", "rt", "last_trade_slot", "n_trades", "buy_sol",
                 "sell_sol", "peak_vq", "peak_vt", "complete",
                 "snapshots", "last_snap_slot", "trades")

    def __init__(self, mint, slot, vq, vt, rq, rt):
        self.mint = mint
        self.birth_slot = slot
        self.birth_vq = vq
        self.birth_vt = vt
        self.vq = vq
        self.vt = vt
        self.rq = rq
        self.rt = rt
        self.last_trade_slot = slot
        self.n_trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.peak_vq = vq
        self.peak_vt = vt
        self.complete = False
        # (slot, vq, vt) snapshots, oldest first, kept ~1200 slots.
        self.snapshots = [(slot, vq, vt)]
        self.last_snap_slot = slot
        # (slot, is_buy, sol_amount) trades, oldest first, kept ~1800 slots.
        self.trades = []

    def note_trade(self, slot, vq, vt, rq, rt, is_buy, sol_amount):
        self.vq = vq
        self.vt = vt
        self.rq = rq
        self.rt = rt
        self.last_trade_slot = slot
        self.n_trades += 1
        if is_buy:
            self.buy_sol += sol_amount
        else:
            self.sell_sol += sol_amount
        self.trades.append((slot, is_buy, sol_amount))
        if vq * self.peak_vt > self.peak_vq * vt:
            self.peak_vq = vq
            self.peak_vt = vt
        self._maybe_snapshot(slot)
        self._prune(slot)

    def note_mark(self, slot, vq, vt, rq, rt):
        self.vq = vq
        self.vt = vt
        self.rq = rq
        self.rt = rt
        if vq * self.peak_vt > self.peak_vq * vt:
            self.peak_vq = vq
            self.peak_vt = vt
        self._maybe_snapshot(slot)
        self._prune(slot)

    def _maybe_snapshot(self, slot):
        if slot - self.last_snap_slot >= SNAPSHOT_EVERY_SLOTS:
            self.snapshots.append((slot, self.vq, self.vt))
            self.last_snap_slot = slot

    def _prune(self, slot):
        keep_snaps = slot - SNAPSHOT_KEEP_SLOTS
        snaps = self.snapshots
        i = 0
        while i < len(snaps) - 1 and snaps[i + 1][0] <= keep_snaps:
            i += 1
        if i:
            del snaps[:i]
        keep_trades = slot - TRADE_KEEP_SLOTS
        trades = self.trades
        j = 0
        while j < len(trades) and trades[j][0] < keep_trades:
            j += 1
        if j:
            del trades[:j]

    def price_at(self, slot):
        """Latest snapshot at or before `slot`, or None if too stale."""
        snaps = self.snapshots
        found = None
        for snap in snaps:
            if snap[0] <= slot:
                found = snap
            else:
                break
        if found is None:
            return None
        # Snapshots are at most 60 slots apart; a snapshot older than
        # 120 slots before the target is too stale to trust.
        if slot - found[0] > 2 * SNAPSHOT_EVERY_SLOTS:
            return None
        return found

    def window_stats(self, slot):
        """(buy, sell, n) for the recent 900 slots and the 900 before."""
        cut_recent = slot - WINDOW_SLOTS
        cut_prior = slot - 2 * WINDOW_SLOTS
        r_buy = r_sell = r_n = 0
        p_buy = p_sell = p_n = 0
        for t_slot, is_buy, sol in self.trades:
            if t_slot >= cut_recent:
                r_n += 1
                if is_buy:
                    r_buy += sol
                else:
                    r_sell += sol
            elif t_slot >= cut_prior:
                p_n += 1
                if is_buy:
                    p_buy += sol
                else:
                    p_sell += sol
        return (r_buy, r_sell, r_n), (p_buy, p_sell, p_n)


class Entry:
    __slots__ = ("vq", "vt", "slot", "peak_vq", "peak_vt", "stage",
                 "quote_spent")

    def __init__(self, vq, vt, slot, quote_spent):
        self.vq = vq
        self.vt = vt
        self.slot = slot
        self.peak_vq = vq
        self.peak_vt = vt
        self.stage = 0          # 0, 1, 2 = ladder rungs sold so far
        self.quote_spent = quote_spent


class Bot:
    def __init__(self):
        self.cash = 0
        self.max_open_positions = 5
        self.max_order_bps = 100
        self.max_orders = 16
        self.coins = {}            # mint -> Coin
        self.active = set()        # mints young enough to consider entering
        self.entered = set()       # mints we have ever bought (one entry each)
        self.entries = {}          # mint -> Entry (for open positions)
        self.positions = {}        # mint -> token_amount (from account)
        self.pending_buy = {}      # client_id -> (mint, quote_lamports)
        self.pending_sell = {}     # client_id -> (mint, kind, stage)
        self.order_seq = 0
        self.first_slot = None
        self.realized_loss = 0     # lamports lost on losing exits
        self.hard_exits = 0        # consecutive hard (SL / drawdown) exits
        self.pause_until_slot = None

    # -- hello -----------------------------------------------------------
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.cash = to_int(capital.get("lamports", "10000000000"))
        caps = msg.get("caps") or {}
        self.max_open_positions = int(caps.get("max_open_positions", 5))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))

    # -- per-batch state updates -----------------------------------------
    def apply_marks(self, marks, slot):
        for mark in marks or []:
            coin = self.coins.get(mark.get("mint"))
            if coin is None:
                continue
            coin.note_mark(
                slot,
                to_int(mark["virtual_quote_reserves"]),
                to_int(mark["virtual_token_reserves"]),
                to_int(mark["real_quote_reserves"]),
                to_int(mark["real_token_reserves"]),
            )

    def apply_events(self, events, slot):
        coins = self.coins
        active = self.active
        for ev in events:
            kind = ev.get("event")
            mint = ev.get("mint")
            if mint is None:
                continue
            if kind == "CreateEvent":
                if mint not in coins:
                    coin = Coin(
                        mint, slot,
                        to_int(ev.get("virtual_quote_reserves", "0")),
                        to_int(ev.get("virtual_token_reserves", "0")),
                        to_int(ev.get("real_quote_reserves", "0")),
                        to_int(ev.get("real_token_reserves", "0")),
                    )
                    coins[mint] = coin
                    active.add(mint)
                continue
            if kind == "TradeEvent":
                coin = coins.get(mint)
                if coin is None:
                    # No CreateEvent seen (pruned, or replay started mid
                    # life): track from here, birth price is today's price,
                    # so the staircase filters will not fire on it.
                    coin = Coin(
                        mint, slot,
                        to_int(ev.get("virtual_quote_reserves", "0")),
                        to_int(ev.get("virtual_token_reserves", "0")),
                        to_int(ev.get("real_quote_reserves", "0")),
                        to_int(ev.get("real_token_reserves", "0")),
                    )
                    coins[mint] = coin
                coin.note_trade(
                    slot,
                    to_int(ev.get("virtual_quote_reserves", "0")),
                    to_int(ev.get("virtual_token_reserves", "0")),
                    to_int(ev.get("real_quote_reserves", "0")),
                    to_int(ev.get("real_token_reserves", "0")),
                    bool(ev.get("is_buy")),
                    to_int(ev.get("sol_amount", "0")),
                )
                if not coin.complete and mint not in self.entered:
                    active.add(mint)
                continue
            if kind == "CompleteEvent":
                coin = coins.get(mint)
                if coin is not None:
                    coin.complete = True
                    active.discard(mint)

    def apply_fills(self, fills, slot):
        for fill in fills or []:
            client_id = fill.get("client_id")
            sell = self.pending_sell.pop(client_id, None)
            if sell is not None:
                if fill.get("status") == "filled":
                    mint, kind, stage = sell
                    entry = self.entries.get(mint)
                    if entry is not None:
                        if kind == "full":
                            del self.entries[mint]
                        else:
                            entry.stage = stage + 1
                continue
            buy = self.pending_buy.pop(client_id, None)
            if buy is None:
                continue
            if fill.get("status") == "filled":
                mint, quote = buy
                coin = self.coins.get(mint)
                if coin is not None:
                    # True cost basis: quote spent per token received.
                    # The curve price at the fill batch is stale by a
                    # batch and misses this buy's own price impact
                    # (~1% on a 0.16 SOL buy), which would flatter every
                    # exit by ~1% and misclassify small losses as wins.
                    # Fall back to the curve price when the fill carries
                    # no token amount.
                    tokens = None
                    try:
                        tokens = to_int(fill.get("token_amount", "0"))
                    except Exception:
                        tokens = None
                    if tokens and tokens > 0:
                        self.entries[mint] = Entry(quote, tokens, slot,
                                                   quote)
                    else:
                        self.entries[mint] = Entry(coin.vq, coin.vt, slot,
                                                   quote)
                    self.entered.add(mint)

    def sync_account(self, account):
        self.cash = to_int((account or {}).get("cash_lamports", self.cash))
        positions = {}
        for pos in (account or {}).get("positions") or []:
            try:
                positions[pos["mint"]] = to_int(pos["token_amount"])
            except Exception:
                continue
        self.positions = positions
        for mint in list(self.entries):
            if mint not in positions:
                del self.entries[mint]
        for client_id, sell in list(self.pending_sell.items()):
            if sell[0] not in positions:
                del self.pending_sell[client_id]
        for mint in positions:
            if mint not in self.entries:
                coin = self.coins.get(mint)
                if coin is not None:
                    # Buy fill missed: backfill with the current curve
                    # price and zero known spend.
                    self.entries[mint] = Entry(coin.vq, coin.vt,
                                               self.first_slot or 0, 0)

    # -- decisions ---------------------------------------------------------
    def marked_equity(self):
        equity = self.cash
        for mint, tokens in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None and coin.vt > 0:
                equity += tokens * coin.vq // coin.vt
        return equity

    def exit_order(self, mint, slot):
        """Return (kind, stage, tokens) when the position should sell now.

        kind is "full" (whole position) or "ladder" (one rung).
        """
        coin = self.coins.get(mint)
        entry = self.entries.get(mint)
        if coin is None or entry is None:
            return None
        tokens = self.positions.get(mint, 0)
        if tokens <= 0:
            return None
        if coin.complete:
            return ("full", None, tokens)
        if slot - coin.last_trade_slot > STALE_EXIT_SLOTS:
            return ("full", None, tokens)
        # Track the peak price since entry for drawdown / trailing stops.
        if coin.vq * entry.peak_vt > entry.peak_vq * coin.vt:
            entry.peak_vq = coin.vq
            entry.peak_vt = coin.vt
        age = slot - entry.slot
        never_up = not price_at_least(coin.vq, coin.vt, entry.vq, entry.vt,
                                      TIME_EXIT_NEVER_UP_NUM,
                                      TIME_EXIT_NEVER_UP_DEN)
        max_hold = MAX_HOLD_SLOTS_COLD if never_up else MAX_HOLD_SLOTS
        if age >= max_hold:
            return ("full", None, tokens)
        if price_at_most(coin.vq, coin.vt, entry.vq, entry.vt,
                         STOP_LOSS_NUM, STOP_LOSS_DEN):
            return ("full", None, tokens)
        if price_at_most(coin.vq, coin.vt, entry.peak_vq, entry.peak_vt,
                         DRAWDOWN_NUM, DRAWDOWN_DEN):
            return ("full", None, tokens)
        if (price_at_least(entry.peak_vq, entry.peak_vt, entry.vq, entry.vt,
                           TRAIL_ARM_NUM, TRAIL_ARM_DEN)
                and price_at_most(coin.vq, coin.vt, entry.vq, entry.vt,
                                  TRAIL_EXIT_NUM, TRAIL_EXIT_DEN)):
            return ("full", None, tokens)
        # Momentum death: the staircase broke -- price is at least 2%
        # below what it was 300 slots ago while the position is up less
        # than +5%. The 2% margin keeps ordinary curve wobble on a flat
        # coin from triggering it.
        if price_at_most(coin.vq, coin.vt, entry.vq, entry.vt,
                         DEATH_GAIN_NUM, DEATH_GAIN_DEN):
            old = coin.price_at(slot - 300)
            if old is not None and coin.vq * old[2] * 100 < old[1] * coin.vt * 98:
                return ("full", None, tokens)
        # Ladder rungs, in order.
        if entry.stage == 0 and price_at_least(
                coin.vq, coin.vt, entry.vq, entry.vt,
                LADDER1_NUM, LADDER1_DEN):
            amount = tokens // 3
            return ("ladder", 0, amount if amount >= 1000 else tokens)
        if entry.stage == 1 and price_at_least(
                coin.vq, coin.vt, entry.vq, entry.vt,
                LADDER2_NUM, LADDER2_DEN):
            amount = tokens // 2
            return ("ladder", 1, amount if amount >= 1000 else tokens)
        if entry.stage == 2 and price_at_least(
                coin.vq, coin.vt, entry.vq, entry.vt,
                LADDER3_NUM, LADDER3_DEN):
            return ("ladder", 2, tokens)
        return None

    def entry_ok(self, coin, slot):
        if coin.complete or coin.mint in self.entered:
            return False
        if coin.mint in self.positions:
            return False
        age = slot - coin.birth_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return False
        if slot - coin.last_trade_slot > RECENT_TRADE_SLOTS:
            return False
        if coin.n_trades < MIN_TRADES:
            return False
        if coin.vt <= 0 or coin.birth_vt <= 0:
            return False
        if coin.buy_sol < MIN_BUY_SOL_LAMPORTS:
            return False
        if coin.rq < MIN_REAL_RESERVE_LAMPORTS:
            return False
        # The rise must be old news, not a fresh spike.
        if not price_at_least(coin.vq, coin.vt, coin.birth_vq, coin.birth_vt,
                              RISE_NUM, RISE_DEN):
            return False
        if not price_at_most(coin.vq, coin.vt, coin.birth_vq, coin.birth_vt,
                             RISE_CAP_NUM, RISE_CAP_DEN):
            return False
        old600 = coin.price_at(slot - 600)
        if old600 is None:
            return False
        if not price_at_least(old600[1], old600[2],
                              coin.birth_vq, coin.birth_vt,
                              OLD_RISE_NUM, OLD_RISE_DEN):
            return False
        old300 = coin.price_at(slot - 300)
        if old300 is None:
            return False
        if not price_at_most(coin.vq, coin.vt, old300[1], old300[2],
                             SPIKE_NUM, SPIKE_DEN):
            return False
        # Still grinding out new highs.
        if not price_at_least(coin.vq, coin.vt, coin.peak_vq, coin.peak_vt,
                              PEAK_HOLD_NUM, PEAK_HOLD_DEN):
            return False
        # Buyers must dominate in BOTH halves of the last 1800 slots,
        # and activity must not be fading.
        (r_buy, r_sell, r_n), (p_buy, p_sell, p_n) = coin.window_stats(slot)
        if r_n < MIN_TRADES_RECENT or p_n < MIN_TRADES_PRIOR:
            return False
        if r_buy * DOM_RECENT_DEN < r_sell * DOM_RECENT_NUM:
            return False
        if p_buy * DOM_PRIOR_DEN < p_sell * DOM_PRIOR_NUM:
            return False
        if r_n < p_n:
            return False
        return True

    def is_strong(self, coin, slot):
        (r_buy, r_sell, r_n), (p_buy, p_sell, p_n) = coin.window_stats(slot)
        if r_buy * STRONG_DOM_DEN < r_sell * STRONG_DOM_NUM:
            return False
        if p_n <= 0 or r_n * GROWTH_DEN < p_n * GROWTH_NUM:
            return False
        return True

    def buy_size(self, coin, slot):
        """Lamports to spend, respecting the 1%-of-real-reserve cap."""
        size = STRONG_BUY_LAMPORTS if self.is_strong(coin, slot) \
            else BASE_BUY_LAMPORTS
        if (self.marked_equity() < EQUITY_BRAKE_LAMPORTS
                or self.realized_loss >= LOSS_BUDGET_LAMPORTS):
            size //= 2
        allowed = coin.rq * self.max_order_bps // 10000
        if size > allowed * 9 // 10:
            size = allowed * 9 // 10
        if size < MIN_BUY_LAMPORTS:
            return 0
        if size > self.cash - CASH_RESERVE_LAMPORTS:
            size = self.cash - CASH_RESERVE_LAMPORTS
        if size < MIN_BUY_LAMPORTS:
            return 0
        return size

    def _book_exit(self, mint, kind, slot):
        """Update the risk brakes for a full exit that is about to go out."""
        if kind != "full":
            return
        coin = self.coins.get(mint)
        entry = self.entries.get(mint)
        if coin is None or entry is None:
            return
        # Losing exit? Book the realised loss and the hard-exit streak.
        if price_at_most(coin.vq, coin.vt, entry.vq, entry.vt, 100, 100):
            # loss ~= quote spent * (1 - price/entry), whole position.
            if entry.quote_spent > 0 and entry.vt > 0 and coin.vt > 0:
                # (entry_price - price) / entry_price, integer math.
                num = entry.vq * coin.vt - coin.vq * entry.vt
                den = entry.vq * coin.vt
                if num > 0:
                    self.realized_loss += entry.quote_spent * num // den
            self.hard_exits += 1
            if self.hard_exits >= HARD_EXIT_PAUSE:
                self.pause_until_slot = slot + HARD_EXIT_PAUSE_SLOTS
                self.hard_exits = 0
        else:
            # A profitable exit resets the hard-exit streak.
            self.hard_exits = 0

    def decide(self, seq, slot):
        orders = []
        # Exits first: a sell in this reply resolves before a buy in the
        # same reply, so the freed position slot is usable. Only a full
        # exit (or the final ladder rung, which sells everything) frees
        # a position slot; a partial ladder sale does not.
        sells = 0
        full_sells = 0
        selling = set(s[0] for s in self.pending_sell.values())
        for mint in sorted(self.positions):
            tokens = self.positions[mint]
            if tokens <= 0 or mint in selling:
                continue
            found = self.exit_order(mint, slot)
            if found is None:
                continue
            kind, stage, amount = found
            if amount <= 0:
                continue
            self._book_exit(mint, kind, slot)
            self.order_seq += 1
            sells += 1
            if kind == "full" or (kind == "ladder" and stage == 2):
                full_sells += 1
            client_id = "s%06d" % self.order_seq
            self.pending_sell[client_id] = (mint, kind, stage)
            orders.append({
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(amount),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        # Entries, only while the risk brakes are off. At most one new
        # buy per batch, so a hot batch cannot pile into correlated coins.
        open_now = len(self.positions) - full_sells
        paused = (self.pause_until_slot is not None
                  and slot < self.pause_until_slot)
        if (not paused
                and self.marked_equity() >= EQUITY_BRAKE_LAMPORTS
                and open_now < self.max_open_positions
                and len(orders) < self.max_orders):
            for mint in sorted(self.active):
                if len(orders) >= self.max_orders:
                    break
                if open_now >= self.max_open_positions:
                    break
                coin = self.coins.get(mint)
                if coin is None:
                    self.active.discard(mint)
                    continue
                if (coin.complete or mint in self.entered
                        or mint in self.positions):
                    self.active.discard(mint)
                    continue
                if slot - coin.birth_slot > MAX_AGE_SLOTS:
                    self.active.discard(mint)
                    continue
                if slot - coin.last_trade_slot > RECENT_TRADE_SLOTS:
                    self.active.discard(mint)
                    continue
                if not self.entry_ok(coin, slot):
                    continue
                size = self.buy_size(coin, slot)
                if size <= 0:
                    continue
                self.order_seq += 1
                client_id = "b%06d" % self.order_seq
                self.pending_buy[client_id] = (mint, size)
                self.entered.add(mint)
                orders.append({
                    "side": "buy",
                    "client_id": client_id,
                    "mint": mint,
                    "quote_lamports": str(size),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                open_now += 1
                break  # one new buy per batch, at most
        return {"type": "reply", "seq": seq, "orders": orders}

    # -- main loop ---------------------------------------------------------
    def run(self, instream, outstream):
        write = outstream.write
        for line in instream:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "hello":
                try:
                    self.on_hello(msg)
                except Exception:
                    pass
            elif mtype == "batch":
                try:
                    seq = int(msg.get("seq", 0))
                    slot = int(msg.get("slot", 0))
                except Exception:
                    try:
                        seq = int(msg.get("seq", 0))
                    except Exception:
                        seq = 0
                    write(json.dumps({"type": "reply", "seq": seq,
                                      "orders": []},
                                     separators=(",", ":")))
                    write("\n")
                    outstream.flush()
                    continue
                try:
                    if self.first_slot is None:
                        self.first_slot = slot
                    self.apply_fills(msg.get("fills"), slot)
                    self.apply_marks(msg.get("marks"), slot)
                    self.apply_events(msg.get("events") or [], slot)
                    self.sync_account(msg.get("account"))
                    reply = self.decide(seq, slot)
                except Exception:
                    reply = {"type": "reply", "seq": seq, "orders": []}
                write(json.dumps(reply, separators=(",", ":")))
                write("\n")
                outstream.flush()
            elif mtype == "done":
                break
            # Unknown message types are ignored, never crash the run.


def main():
    bot = Bot()
    bot.run(sys.stdin, sys.stdout)
    sys.stderr.write("pumpfun-paper-sprint-v4: run finished\n")


if __name__ == "__main__":
    main()
