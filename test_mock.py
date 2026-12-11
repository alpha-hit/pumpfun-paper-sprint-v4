#!/usr/bin/env python3
"""Mock pumpfun-replay/v2 harness + scenario checks for v4 (Staircase Breakout).

Runs main.py as a subprocess against a synthetic 6-hour-style replay built
from scripted bonding-curve coins, then asserts strategy behaviour:

  stair      -- slow steady climb 1.00x -> 2.20x: must be bought, ladder
                exits at +12% / +25% / +45% must all fire.
  spike      -- flat, then a vertical 2.1x in 120 slots, then a crash:
                must NEVER be bought (rise is a spike, not a staircase).
  stair-fade -- slow climb, then a slow fade: must be bought, then closed
                by the momentum-death exit (below its price 300 slots
                ago) while still above the -10% stop loss.
  stopper-a  -- slow climb, then a sharp -16% drop: stop-loss exit.
  stopper-b  -- same shape, later: second hard exit, which must arm the
                1200-slot no-new-entry pause.
  cliff      -- slow climb, then a one-step -20% cliff: the true -10%
                stop loss must fire (momentum death is checked after it).
  late-stair -- slow climb whose entry window opens INSIDE that pause:
                must not be bought before the pause ends.
  completer  -- slow climb, then a CompleteEvent: immediate full exit.
  flatline   -- slow climb, then flat: cold time exit (never reached +6%).
  late       -- born at slot 3000, slow climb, bought near the end and
                still open at `done`.

The engine implements the harness semantics from the protocol doc:
hello/batch/done lines, 2-slot order latency, bonding-curve fills
(constant-product virtual reserves), protocol 95bps + creator 30bps
fees, 5000 + 100000 lamports per filled order, slippage rejection,
the 1%-of-real-reserve buy cap and the 5-open-position cap (violations
are recorded and asserted to be zero). Edge cases (malformed line,
unknown message type, empty batch, corrupt batch, done with open
positions) are exercised in a separate run.

Usage: python3 test_mock.py [main.py]
Writes fixtures/scenarios.json (the scenario definitions) and prints a
checklist with final equity. Exit code 0 only if every check passes.
Deterministic: two full runs must produce byte-identical reply streams.
"""

import json
import math
import os
import subprocess
import sys

LAMPORTS_PER_SOL = 1_000_000_000
VQ0 = 30_000_000_000          # 30 SOL virtual quote at launch
VT0 = 1_000_000_000           # 1e9 virtual tokens at launch
RQ0 = 20_000_000_000          # 20 SOL real quote at launch
RT0 = 666_666_666              # real tokens at launch
FEE_BPS = 125                  # protocol 95 + creator 30
TX_FEE = 105_000               # base 5000 + priority 100000
START_CASH = 10_000_000_000
MAX_OPEN = 5
MAX_ORDERS = 16
LATENCY = 2
END_SLOT = 4600

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "main.py")

# Scenario coins: (mint, birth_slot, [(slot, mult_x1000), ...], complete_slot|None)
# mult is the price as a multiple of the launch price, in thousandths.
SCENARIOS = [
    ("MINT_STAIR", 10, [(10, 1000), (400, 1150), (800, 1300), (1200, 1450),
                        (1500, 1550), (2000, 1850), (2400, 2300),
                        (2800, 2300)], None),
    ("MINT_SPIKE", 100, [(100, 1000), (600, 1000), (720, 2100), (900, 900),
                         (1200, 900)], None),
    ("MINT_FADE", 200, [(200, 1000), (600, 1180), (1000, 1340), (1400, 1500),
                        (1600, 1600), (1900, 1450), (2200, 1200),
                        (2600, 1200)], None),
    ("MINT_STOPA", 300, [(300, 1000), (700, 1180), (1100, 1360),
                         (1500, 1550), (1700, 1300), (2000, 1300)], None),
    ("MINT_STOPB", 400, [(400, 1000), (800, 1180), (1200, 1360),
                         (1700, 1550), (1900, 1300), (2200, 1300)], None),
    ("MINT_LATE", 1200, [(1200, 1000), (1700, 1200), (2200, 1380),
                         (2600, 1500), (3100, 1700), (3600, 1700)], None),
    ("MINT_DONE", 2100, [(2100, 1000), (2500, 1180), (2900, 1360),
                         (3300, 1550), (3600, 1550)], 3550),
    ("MINT_FLAT", 2000, [(2000, 1000), (2400, 1180), (2800, 1360),
                        (3200, 1550), (3600, 1550)], None),
    ("MINT_CLIFF", 100, [(100, 1000), (500, 1180), (900, 1360),
                         (1300, 1550), (1350, 1550), (1351, 1250),
                         (1700, 1250)], None),
    ("MINT_TAIL", 3000, [(3000, 1000), (3300, 1200), (3600, 1400),
                         (3900, 1550), (4200, 1600), (4600, 1700)], None),
]


def target_mult(waypoints, slot):
    """Interpolated price multiple (thousandths) at `slot`."""
    if slot <= waypoints[0][0]:
        return waypoints[0][1]
    for (s0, m0), (s1, m1) in zip(waypoints, waypoints[1:]):
        if slot <= s1:
            return m0 + (m1 - m0) * (slot - s0) // (s1 - s0)
    return waypoints[-1][1]


class CoinState:
    def __init__(self, mint, birth, waypoints, complete_slot):
        self.mint = mint
        self.birth = birth
        self.waypoints = waypoints
        self.complete_slot = complete_slot
        self.vq = VQ0
        self.vt = VT0
        self.rq = RQ0
        self.rt = RT0
        self.completed = False
        self.hold_parity = 0

    def launch_price_num_den(self):
        return VQ0, VT0

    def price_mult_now(self):
        # Current price / launch price, as a float-free ratio *1000.
        return self.vq * VT0 * 1000 // (self.vt * VQ0)

    def trade_to_target(self, slot):
        """One market trade moving the curve toward the waypoint price.

        Returns an event dict, or None when the price is already there.
        """
        mult = target_mult(self.waypoints, slot)
        tp_num = VQ0 * mult          # target price = VQ0/VT0 * mult/1000
        tp_den = VT0 * 1000
        # Buy: (vq+q)^2 / (vt*vq) = tp  ->  q = sqrt(tp*vt*vq) - vq
        q = math.isqrt(tp_num * self.vt * self.vq // tp_den) - self.vq
        if q > 0:
            tokens = self.vt * q // (self.vq + q)
            if tokens <= 0:
                return None
            self.vq += q
            self.vt -= tokens
            self.rq += q
            self.rt -= tokens
            return self._event(slot, True, q)
        # Sell: vq*vt / (vt+t)^2 = tp  ->  t = sqrt(vq*vt/tp) - vt
        t = math.isqrt(self.vq * self.vt * tp_den // tp_num) - self.vt
        if t > 0:
            quote = self.vq * t // (self.vt + t)
            if quote <= 0:
                return None
            self.vq -= quote
            self.vt += t
            self.rq -= quote
            self.rt += t
            return self._event(slot, False, quote)
        return None

    def micro_trade(self, slot):
        """Tiny alternating trade that keeps a held coin alive without
        moving its price (used after the last waypoint)."""
        self.hold_parity ^= 1
        if self.hold_parity:
            q = 2_000_000
            tokens = self.vt * q // (self.vq + q)
            self.vq += q
            self.vt -= tokens
            self.rq += q
            self.rt -= tokens
            return self._event(slot, True, q)
        quote = 2_000_000
        t = self.vt * quote // (self.vq - quote)
        self.vq -= quote
        self.vt += t
        self.rq -= quote
        self.rt += t
        return self._event(slot, False, quote)

    def _event(self, slot, is_buy, sol_amount):
        return {
            "event": "TradeEvent",
            "mint": self.mint,
            "slot": slot,
            "is_buy": is_buy,
            "sol_amount": str(sol_amount),
            "virtual_quote_reserves": str(self.vq),
            "virtual_token_reserves": str(self.vt),
            "real_quote_reserves": str(self.rq),
            "real_token_reserves": str(self.rt),
        }


class Engine:
    def __init__(self):
        self.coins = {m: CoinState(m, b, w, c) for m, b, w, c in SCENARIOS}
        self.cash = START_CASH
        self.positions = {}          # mint -> tokens
        self.pending_orders = []     # (exec_slot, order, order_price, order_rq)
        self.violations = []
        self.orders_seen = 0
        self.fills_seen = 0
        self.max_open_seen = 0
        self.replies = []            # raw reply lines (for determinism)
        self.buy_slots = {}          # mint -> [slots where a buy was ordered]
        self.sell_slots = {}         # mint -> [(slot, kind)] from bot orders
        self.order_prices = {}       # client_id -> (mint, price_num, price_den)
        self.entry_price = {}        # mint -> (vq, vt) at buy fill
        self.exit_ratios = {}        # mint -> [(slot, exit_mult_x1000, entry_mult)]
        self.complete_slot_of = {m: c for m, _, _, c in SCENARIOS
                                 if c is not None}

    def run(self, proc):
        for slot in range(0, END_SLOT + 1):
            events = []
            # Births.
            for coin in self.coins.values():
                if coin.birth == slot:
                    events.append({
                        "event": "CreateEvent", "mint": coin.mint,
                        "slot": slot,
                        "virtual_quote_reserves": str(coin.vq),
                        "virtual_token_reserves": str(coin.vt),
                        "real_quote_reserves": str(coin.rq),
                        "real_token_reserves": str(coin.rt),
                    })
            # Market trades.
            for coin in self.coins.values():
                if slot < coin.birth or coin.completed:
                    continue
                if coin.complete_slot is not None and slot >= coin.complete_slot:
                    coin.completed = True
                    events.append({"event": "CompleteEvent",
                                   "mint": coin.mint, "slot": slot})
                    continue
                if slot <= coin.waypoints[-1][0]:
                    ev = coin.trade_to_target(slot)
                    if ev is None:
                        # Target already reached (integer steps): a real
                        # coin still trades every slot, so emit a tiny
                        # alternating trade instead of going quiet.
                        ev = coin.micro_trade(slot)
                else:
                    ev = coin.micro_trade(slot)
                if ev is not None:
                    events.append(ev)
            # Fills due this slot (orders placed 2 slots ago).
            fills = self._execute_due(slot)
            # Marks only for held / pending mints.
            watched = set(self.positions) | {o[1]["mint"]
                                             for o in self.pending_orders}
            marks = []
            for mint in sorted(watched):
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                marks.append({
                    "mint": mint,
                    "virtual_quote_reserves": str(coin.vq),
                    "virtual_token_reserves": str(coin.vt),
                    "real_quote_reserves": str(coin.rq),
                    "real_token_reserves": str(coin.rt),
                })
            account = {
                "cash_lamports": str(self.cash),
                "positions": [{"mint": m, "token_amount": str(t)}
                              for m, t in sorted(self.positions.items())
                              if t > 0],
            }
            batch = {"type": "batch", "seq": slot, "slot": slot,
                     "events": events, "marks": marks, "fills": fills,
                     "account": account}
            proc.stdin.write(json.dumps(batch) + "\n")
            proc.stdin.flush()
            reply_line = proc.stdout.readline()
            if not reply_line:
                raise RuntimeError("bot stopped replying at slot %d" % slot)
            self.replies.append(reply_line)
            reply = json.loads(reply_line)
            assert reply.get("type") == "reply", reply
            assert reply.get("seq") == slot, (reply.get("seq"), slot)
            orders = reply.get("orders") or []
            if len(orders) > MAX_ORDERS:
                self.violations.append("slot %d: %d orders" % (slot, len(orders)))
            for order in orders:
                self.orders_seen += 1
                mint = order["mint"]
                coin = self.coins[mint]
                if order["side"] == "buy":
                    self.buy_slots.setdefault(mint, []).append(slot)
                    quote = int(order["quote_lamports"])
                    cap = coin.rq * 100 // 10000
                    if quote > cap:
                        self.violations.append(
                            "slot %d: buy %s exceeds 1%% reserve cap" % (slot, mint))
                    self.order_prices[order["client_id"]] = (
                        mint, coin.vq, coin.vt)
                else:
                    self.sell_slots.setdefault(mint, []).append(slot)
                self.pending_orders.append(
                    (slot + LATENCY, order, coin.vq, coin.vt, coin.rq))
            if len(self.positions) > MAX_OPEN:
                self.violations.append("slot %d: %d open positions"
                                       % (slot, len(self.positions)))
            self.max_open_seen = max(self.max_open_seen, len(self.positions))
        # done
        proc.stdin.write(json.dumps({
            "type": "done", "seq": END_SLOT + 1, "reason": "end_of_data",
            "account": {"cash_lamports": str(self.cash),
                        "positions": [{"mint": m, "token_amount": str(t)}
                                      for m, t in sorted(self.positions.items())
                                      if t > 0]}}) + "\n")
        proc.stdin.flush()

    def _execute_due(self, slot):
        fills = []
        due, rest = [], []
        for item in self.pending_orders:
            (due if item[0] == slot else rest).append(item)
        self.pending_orders = rest
        for _, order, _ovq, _ovt, order_rq in due:
            mint = order["mint"]
            coin = self.coins[mint]
            exec_price_num, exec_price_den = coin.vq, coin.vt
            order_price_num, order_price_den = _ovq, _ovt
            # Slippage: execution price must be within the order's band.
            bps = int(order.get("max_slippage_bps", 500))
            ok = (exec_price_num * order_price_den * 10000
                  <= order_price_num * exec_price_den * (10000 + bps)
                  and exec_price_num * order_price_den * 10000
                  >= order_price_num * exec_price_den * (10000 - bps))
            if order["side"] == "buy":
                quote = int(order["quote_lamports"])
                if quote > order_rq * 100 // 10000:
                    ok = False  # harness rejects over-cap buys
            if not ok:
                self.cash -= TX_FEE
                fills.append({"client_id": order["client_id"],
                              "status": "failed"})
                continue
            if order["side"] == "buy":
                quote = int(order["quote_lamports"])
                q_eff = quote * (10000 - FEE_BPS) // 10000
                tokens = coin.vt * q_eff // (coin.vq + q_eff)
                coin.vq += q_eff
                coin.vt -= tokens
                coin.rq += q_eff
                coin.rt -= tokens
                self.cash -= quote + TX_FEE
                self.positions[mint] = self.positions.get(mint, 0) + tokens
                self.entry_price[mint] = (coin.vq, coin.vt)
                self.fills_seen += 1
                fills.append({"client_id": order["client_id"],
                              "status": "filled",
                              "token_amount": str(tokens)})
            else:
                tokens = int(order["token_amount"])
                held = self.positions.get(mint, 0)
                tokens = min(tokens, held)
                if tokens <= 0:
                    fills.append({"client_id": order["client_id"],
                                  "status": "failed"})
                    continue
                kind = "full" if tokens == held else "partial"
                quote = coin.vq * tokens // (coin.vt + tokens)
                coin.vq -= quote
                coin.vt += tokens
                coin.rq -= quote
                coin.rt += tokens
                proceeds = quote * (10000 - FEE_BPS) // 10000 - TX_FEE
                self.cash += proceeds
                self.positions[mint] = held - tokens
                if self.positions[mint] <= 0:
                    del self.positions[mint]
                if mint in self.entry_price:
                    evq, evt = self.entry_price[mint]
                    self.exit_ratios.setdefault(mint, []).append(
                        (slot, coin.vq * evt * 1000 // (coin.vt * evq),
                         evq * VT0 * 1000 // (evt * VQ0), kind))
                self.fills_seen += 1
                fills.append({"client_id": order["client_id"],
                              "status": "filled",
                              "token_amount": str(tokens)})
        return fills

    def final_equity(self):
        equity = self.cash
        for mint, tokens in self.positions.items():
            coin = self.coins[mint]
            equity += tokens * coin.vq // coin.vt
        return equity


def run_replay():
    proc = subprocess.Popen(
        [sys.executable, MAIN], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    hello = {"type": "hello", "protocol": "pumpfun-replay/v2", "seed": 7,
             "universe": {}, "capital": {"lamports": str(START_CASH)},
             "caps": {"max_open_positions": MAX_OPEN,
                      "max_order_bps_of_real_reserve": 100,
                      "max_orders_per_batch": MAX_ORDERS,
                      "shorts": False, "leverage": False},
             "latency_slots": LATENCY,
             "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                      "base_fee_lamports": "5000",
                      "priority_fee_lamports": "100000",
                      "failed_tx_bps": 200}}
    proc.stdin.write(json.dumps(hello) + "\n")
    proc.stdin.flush()
    engine = Engine()
    engine.run(proc)
    proc.stdin.close()
    proc.wait(timeout=30)
    return engine


def run_edge_cases():
    """Malformed lines, unknown types, empty and corrupt batches, done
    with open positions -- the bot must answer every valid batch and
    exit 0."""
    lines = [
        {"type": "hello", "protocol": "pumpfun-replay/v2", "seed": 1,
         "capital": {"lamports": str(START_CASH)},
         "caps": {"max_open_positions": 5,
                  "max_order_bps_of_real_reserve": 100,
                  "max_orders_per_batch": 16, "shorts": False,
                  "leverage": False}},
        {"type": "batch", "seq": 1, "slot": 100, "events": [], "marks": [],
         "fills": [], "account": {"cash_lamports": str(START_CASH),
                                  "positions": []}},
        "this is not json",
        {"type": "mystery", "seq": 2},
        {"type": "batch", "seq": 3, "slot": "not-a-number", "events": [],
         "marks": [], "fills": [],
         "account": {"cash_lamports": str(START_CASH), "positions": []}},
        {"type": "batch", "seq": 4, "slot": 101, "events": [],
         "marks": [], "fills": [],
         "account": {"cash_lamports": str(START_CASH),
                     "positions": [{"mint": "MINT_X"}]}},
        {"type": "done", "seq": 5, "reason": "end_of_data",
         "account": {"cash_lamports": str(START_CASH),
                     "positions": [{"mint": "MINT_X",
                                    "token_amount": "12345"}]}},
    ]
    proc = subprocess.Popen(
        [sys.executable, MAIN], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    replies = []
    for item in lines:
        proc.stdin.write(item if isinstance(item, str)
                         else json.dumps(item))
        proc.stdin.write("\n")
        proc.stdin.flush()
        if isinstance(item, dict) and item.get("type") == "batch":
            # The bot answers EVERY parseable batch, corrupt ones included.
            line = proc.stdout.readline()
            assert line, "no reply to a batch"
            reply = json.loads(line)
            assert reply["type"] == "reply"
            if isinstance(item.get("slot"), int):
                assert reply["seq"] == item["seq"]
                replies.append(reply)
            else:
                assert reply["orders"] == [], reply
    proc.stdin.close()
    rc = proc.wait(timeout=30)
    assert rc == 0, "edge-case run exited %d" % rc
    assert len(replies) == 2, replies
    assert replies[0]["orders"] == [] and replies[1]["orders"] == []
    return replies


def main():
    os.makedirs(os.path.join(HERE, "fixtures"), exist_ok=True)
    with open(os.path.join(HERE, "fixtures", "scenarios.json"), "w") as fh:
        json.dump([{"mint": m, "birth": b, "waypoints": w,
                    "complete_slot": c} for m, b, w, c in SCENARIOS],
                  fh, indent=1)
    checks = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))
        print(("PASS " if ok else "FAIL ") + name
              + ((" -- " + str(detail)) if detail else ""))

    e1 = run_replay()
    e2 = run_replay()
    check("determinism: two runs byte-identical",
          e1.replies == e2.replies,
          "%d replies" % len(e1.replies))

    buys = {m: s for m, s in e1.buy_slots.items()}
    check("staircase coin bought", "MINT_STAIR" in buys,
          buys.get("MINT_STAIR"))
    check("spike coin NEVER bought", "MINT_SPIKE" not in buys)
    check("stair-fade coin bought", "MINT_FADE" in buys)
    check("stopper-a bought", "MINT_STOPA" in buys)
    check("stopper-b bought", "MINT_STOPB" in buys)
    check("cliff coin bought", "MINT_CLIFF" in buys)
    check("completer bought", "MINT_DONE" in buys)
    check("flatline bought", "MINT_FLAT" in buys)
    check("tail coin bought", "MINT_TAIL" in buys, buys.get("MINT_TAIL"))

    stair_sells = e1.sell_slots.get("MINT_STAIR", [])
    check("staircase ladder: 3 sells (rungs +12/+25/+45%)",
          len(stair_sells) >= 3, stair_sells)
    ratios = e1.exit_ratios.get("MINT_STAIR", [])
    check("staircase ladder exits at rising prices",
          len(ratios) >= 3 and ratios[0][1] >= 1100
          and ratios[1][1] >= 1220 and ratios[2][1] >= 1400,
          [r[1] for r in ratios])

    fade_exits = e1.exit_ratios.get("MINT_FADE", [])
    check("stair-fade closed by momentum death above the stop loss",
          len(fade_exits) >= 1 and fade_exits[0][1] > 900,
          [r[1] for r in fade_exits])

    stopa_exits = e1.exit_ratios.get("MINT_STOPA", [])
    check("stopper-a closed by a protective exit before the trough",
          len(stopa_exits) >= 1 and 900 <= stopa_exits[0][1] <= 1000,
          [r[1] for r in stopa_exits])

    cliff_exits = [r for r in e1.exit_ratios.get("MINT_CLIFF", [])
                   if r[3] == "full"]
    check("cliff coin closed by the true -10% stop loss",
          len(cliff_exits) >= 1 and 800 <= cliff_exits[0][1] <= 880,
          [r[1] for r in cliff_exits])

    stopb_exits = e1.exit_ratios.get("MINT_STOPB", [])
    check("stopper-b closed (hard exit)",
          len(stopb_exits) >= 1, [r[1] for r in stopb_exits])
    # Rebuild the bot's hard-exit streak from the full exits: two
    # consecutive losing full exits arm a 1200-slot no-entry pause.
    # exit_ratios records the FILL slot, the bot books at the ORDER
    # slot, so subtract the 2-slot latency.
    full_exits = []
    for mint, rs in e1.exit_ratios.items():
        for slot, ratio, _entry, kind in rs:
            if kind == "full":
                full_exits.append((slot - LATENCY, ratio))
    full_exits.sort()
    streak = 0
    pause_ends = []
    for slot, ratio in full_exits:
        if ratio < 1000:
            streak += 1
            if streak >= 2:
                pause_ends.append(slot + 1200)
                streak = 0
        else:
            streak = 0
    late_buys = buys.get("MINT_LATE", [])
    # late-stair first reaches 1.5x at slot 2600, inside the pause.
    check("late-stair NOT bought during the hard-exit pause",
          bool(pause_ends) and all(s >= max(pause_ends) for s in late_buys)
          and 2600 < max(pause_ends),
          {"pause_ends": pause_ends, "late_buys": late_buys})

    done_sells = e1.sell_slots.get("MINT_DONE", [])
    done_complete = e1.complete_slot_of["MINT_DONE"]
    check("completer exited at/after its CompleteEvent",
          any(done_complete <= s <= done_complete + 5 for s in done_sells),
          done_sells)
    flat_exits = e1.exit_ratios.get("MINT_FLAT", [])
    check("flatline closed by the cold time exit",
          len(flat_exits) >= 1, [r[1] for r in flat_exits])

    check("no harness cap violations", not e1.violations, e1.violations)
    check("never more than 5 open positions",
          e1.max_open_seen <= 5, e1.max_open_seen)
    check("tail coin still open at done (flattened by harness)",
          "MINT_TAIL" in e1.positions,
          list(e1.positions))

    equity = e1.final_equity()
    pnl = (equity - START_CASH) / LAMPORTS_PER_SOL
    check("final equity holds up (no blow-up)",
          equity > 9_800_000_000, "%.4f SOL" % (equity / LAMPORTS_PER_SOL))

    edge = run_edge_cases()
    check("edge cases: malformed/unknown/empty/corrupt/done handled",
          len(edge) == 2)

    print("\n--- mock replay summary ---")
    print("batches: %d  orders: %d  fills: %d" % (
        len(e1.replies), e1.orders_seen, e1.fills_seen))
    print("buys: %s" % {m: s for m, s in sorted(buys.items())})
    print("sells: %s" % {m: s for m, s in sorted(e1.sell_slots.items())})
    print("final equity: %.4f SOL  net PnL: %+.4f SOL"
          % (equity / LAMPORTS_PER_SOL, pnl))
    print("open at done: %s" % sorted(e1.positions))
    failed = [c for c, ok, _ in checks if not ok]
    print("checks: %d/%d passed" % (len(checks) - len(failed), len(checks)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
