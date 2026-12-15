"""Selective momentum bot for the Pump.fun 6H paper sprint (Dec 15).

The harness says hello once, then sends one batch per slot; each batch carries
that slot's events and fills, and we answer with orders. Strategy: only buy
young coins that already show real traction -- enough trades, buy-heavy flow,
a few SOL of real reserve, and a price that has not already run many multiples
from launch. Stake is small and fixed, at most five positions at once, one buy
per coin ever. Exits are mechanical: hard stop, take half into strength, trail
the rest, and a time stop so nothing rides to the flatten.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
STAKE = 80_000_000            # 0.08 SOL per buy
MIN_BUY = 10_000_000          # guardrail round-trip floor
MAX_BUYS_TOTAL = 40
MAX_POSITIONS = 5
MIN_AGE_SLOTS = 200           # let the first snipers clear
MAX_AGE_SLOTS = 4_500         # roughly thirty minutes at 0.4s slots
MIN_TRADES = 15
MIN_BUY_SHARE = 0.70          # of SOL volume in the recent window
MIN_REAL_RESERVE = 2 * SOL
MAX_REAL_RESERVE = 40 * SOL
MAX_RUNUP = 4.0               # price vs launch price
LAUNCH_PRICE = 30_000_000_000 / 1_073_000_000_000_000
STOP_LOSS = 0.65              # exit below 65% of cost
TAKE_HALF_AT = 1.80           # sell half at +80%
TAKE_ALL_AT = 3.20            # sell the rest at +220%
TRAIL_DROP = 0.65             # after take-half, exit 35% under the peak
TIME_STOP_SLOTS = 4_500
BUY_SLIPPAGE_BPS = 3_000
SELL_SLIPPAGE_BPS = 10_000


class Coin:
    __slots__ = ("born_slot", "flow", "bought", "entry_slot", "peak_ratio", "took_half")

    def __init__(self, slot):
        self.born_slot = slot
        self.flow = deque(maxlen=60)   # (is_buy, sol_amount) of recent trades
        self.bought = False
        self.entry_slot = None
        self.peak_ratio = 1.0
        self.took_half = False


coins = {}
buys_sent = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e.get("slot", slot))
        if e["event"] == "CreateEvent":
            coin.born_slot = e.get("slot", slot)
        elif e["event"] == "TradeEvent":
            coin.flow.append((bool(e.get("is_buy")), int(e.get("sol_amount", 0))))


def buy_share(coin):
    buy_sol = sum(amount for is_buy, amount in coin.flow if is_buy)
    total = sum(amount for _, amount in coin.flow)
    if total <= 0:
        return 0.0
    return buy_sol / total


def sell_orders(state, batch):
    orders = []
    slot = batch["slot"]
    pending_sells = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"
    }
    for mint, holding in list(state.positions.items()):
        if mint in pending_sells:
            continue
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        if curve is None or coin is None or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * price_of(curve)
        ratio = value / holding.cost_lamports
        coin.peak_ratio = max(coin.peak_ratio, ratio)
        held_slots = slot - (coin.entry_slot or slot)
        sell_all = (
            ratio <= STOP_LOSS
            or ratio >= TAKE_ALL_AT
            or held_slots >= TIME_STOP_SLOTS
            or (coin.took_half and ratio <= coin.peak_ratio * TRAIL_DROP)
        )
        if sell_all:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        elif not coin.took_half and ratio >= TAKE_HALF_AT:
            coin.took_half = True
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount // 2,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def buy_orders(state, batch, room):
    global buys_sent
    orders = []
    if buys_sent >= MAX_BUYS_TOTAL or room <= 0:
        return orders
    slot = batch["slot"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in touched:
            touched.append(mint)
    for mint in touched:
        if len(orders) >= room or buys_sent + len(orders) >= MAX_BUYS_TOTAL:
            break
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or coin.bought or curve.complete:
            continue
        age = slot - coin.born_slot
        if not MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS:
            continue
        if curve.trades < MIN_TRADES:
            continue
        if not MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE:
            continue
        if buy_share(coin) < MIN_BUY_SHARE:
            continue
        if price_of(curve) > LAUNCH_PRICE * MAX_RUNUP:
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        coin.bought = True
        coin.entry_slot = slot
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
    buys_sent += len(orders)
    return orders


def on_batch(state, batch):
    track_events(batch)
    orders = sell_orders(state, batch)
    caps = state.hello["caps"]
    room = min(
        caps["max_orders_per_batch"] - len(orders),
        MAX_POSITIONS - state.committed_position_count(),
    )
    orders.extend(buy_orders(state, batch, room))
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
