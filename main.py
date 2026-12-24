"""Deterministic pump.fun paper-trading bot for agent-fun/replay/v2.

Protocol shape: the harness sends one hello line, then one batch per slot
(events, marks, fills, account); the bot answers each batch with orders
(buy/sell) decided on that slot. Orders resolve two slots later, so every
order carries a tight slippage cap instead of chasing a moved curve.

Strategy, in one paragraph: most fresh bonding curves die, so the first
ticket is tiny and only bought on a confirmed dip -- a young curve that
already attracted a crowd, pulled back 10-50% from its peak price, and is
seeing buy-dominated flow again. Losers are cut fast (stop, time stop,
flow death). Winners are pyramided: while a position is in profit and
buy flow still dominates, add cap-sized slices up to a per-coin budget,
bank half on a triple, and trail the rest. A late guardrail filler buys
minimum-size round trips on liquid curves if the distinct-coin count is
behind pace, so the 20-coin minimum bar is met with margin.

Everything is a pure function of the batch stream: no clock, no network,
no unseeded randomness, sorted iteration wherever order could matter.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
SLIPPAGE_BPS = 800

# Entry (dip-lottery sleeve)
RQ_LO = 0.5 * SOL
RQ_HI = 6.0 * SOL
DIP_LO = 0.10
DIP_HI = 0.50
MIN_BUYERS = 8
MAX_AGE_SLOTS = 1500
FLOW_WINDOW = 300
MIN_BUY_SHARE = 0.65
MIN_BUY_FLOW = 0.3 * SOL
FIRST_TICKET = int(0.06 * SOL)

# Pyramid adds
ADD_MIN_GAIN = 0.25
ADD_GAP_SLOTS = 80
ADD_SLICE = int(0.30 * SOL)
MAX_INVESTED = 1.0 * SOL

# Exits
STOP_GAIN = -0.08
TRAIL_DROP = 0.15
TRAIL_MIN_GAIN = 0.15
TIME_STOP_SLOTS = 1200
TIME_STOP_GAIN = 0.20
BANK_GAIN = 2.0
BANK_FRACTION = 0.5

# Guardrail filler
FILLER_TICKET = int(0.02 * SOL)
FILLER_HOLD_SLOTS = 80
FILLER_MIN_RQ = 25.0 * SOL
PACE_CHECKS = ((15000, 22), (35000, 30), (90000, 30))

CASH_KEEP = int(0.5 * SOL)
MIN_ORDER = 15_000_000


class Coin:
    """Per-mint bookkeeping built from the batch event stream."""

    __slots__ = (
        "created_slot", "creator", "peak_price", "buyers", "flow",
        "creator_bought", "creator_sold", "traded", "sleeve",
        "entry_slot", "buys", "sells", "peak_value", "last_buy_slot",
        "banked", "filler_since",
    )

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.peak_price = 0.0
        self.buyers = set()
        self.flow = deque()
        self.creator_bought = 0
        self.creator_sold = 0
        self.traded = False
        self.sleeve = None
        self.entry_slot = None
        self.buys = 0
        self.sells = 0
        self.peak_value = 0
        self.last_buy_slot = -10**9
        self.banked = False
        self.filler_since = None


coins = {}
roundtrip_coins = set()
cycle_coins = set()  # mints with an open buy/sell cycle to reconcile
first_slot = None


def coin_for(mint, slot, creator=None):
    coin = coins.get(mint)
    if coin is None:
        coin = Coin(slot, creator)
        coins[mint] = coin
    elif creator and coin.creator is None:
        coin.creator = creator
    return coin


def flow_totals(coin, slot):
    """Buy/sell lamports inside the trailing flow window ending at slot."""
    while coin.flow and coin.flow[0][0] < slot - FLOW_WINDOW:
        coin.flow.popleft()
    buy_vol = 0
    sell_vol = 0
    for _, is_buy, amount in coin.flow:
        if is_buy:
            buy_vol += amount
        else:
            sell_vol += amount
    return buy_vol, sell_vol


def sell_proceeds(tokens, curve):
    """Approximate net lamports for selling tokens into the curve now."""
    if tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = curve.virtual_quote_reserves * tokens // (curve.virtual_token_reserves + tokens)
    return gross - gross * 125 // 10000


def absorb_batch(state, batch):
    """Fold this slot's events and fills into the per-coin books."""
    slot = batch["slot"]
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            coin_for(mint, slot, event.get("creator"))
            continue
        coin = coin_for(mint, slot, event.get("creator"))
        if kind != "TradeEvent":
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.virtual_token_reserves > 0:
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if price > coin.peak_price:
                coin.peak_price = price
        amount = int(event["quote_amount"])
        is_buy = bool(event["is_buy"])
        coin.flow.append((slot, is_buy, amount))
        if is_buy:
            coin.buyers.add(event["user"])
            if event["user"] == coin.creator:
                coin.creator_bought += amount
        elif event["user"] == coin.creator:
            coin.creator_sold += amount
    for fill in batch["fills"]:
        if fill.get("status") != "filled":
            continue
        coin = coin_for(fill["mint"], slot)
        if fill["side"] == "buy":
            coin.buys += int(fill["quote_lamports"])
            cycle_coins.add(fill["mint"])
            if coin.entry_slot is None:
                coin.entry_slot = slot
            coin.last_buy_slot = slot
        else:
            coin.sells += int(fill["quote_lamports"])
    # A flat coin starts a fresh cycle if it is ever traded again. Only
    # coins with an open cycle are checked, never the whole universe.
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(cycle_coins):
        if mint in state.positions or mint in pending_mints:
            continue
        coin = coins[mint]
        coin.buys = 0
        coin.sells = 0
        coin.peak_value = 0
        coin.entry_slot = None
        coin.banked = False
        cycle_coins.discard(mint)


def position_orders(state, slot, orders, cash):
    """Exits and pyramid adds for held positions; returns remaining cash."""
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        coin = coin_for(mint, slot)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        holding = state.positions[mint]
        value = sell_proceeds(holding.token_amount, curve)
        total = value + coin.sells
        gain = total / max(1, coin.buys) - 1.0 if coin.buys else 0.0
        if total > coin.peak_value:
            coin.peak_value = total
        buy_vol, sell_vol = flow_totals(coin, slot)
        sell_all = False
        if coin.sleeve == "filler":
            sell_all = coin.filler_since is not None and slot - coin.filler_since >= FILLER_HOLD_SLOTS
        elif gain < STOP_GAIN:
            sell_all = True
        elif gain > TRAIL_MIN_GAIN and coin.peak_value and total < coin.peak_value * (1 - TRAIL_DROP):
            sell_all = True
        elif coin.entry_slot is not None and slot - coin.entry_slot > TIME_STOP_SLOTS and gain < TIME_STOP_GAIN:
            sell_all = True
        elif sell_vol > buy_vol * 2.2 and sell_vol > 0.8 * SOL and gain > -0.05:
            sell_all = True
        if sell_all:
            if mint not in pending_mints:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
            continue
        if coin.sleeve != "dip":
            continue
        if gain > BANK_GAIN and not coin.banked and mint not in pending_mints:
            coin.banked = True
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": int(holding.token_amount * BANK_FRACTION),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            continue
        invested = coin.buys - coin.sells
        cap = state.max_buy_lamports(mint)
        if (
            gain > ADD_MIN_GAIN
            and slot - coin.last_buy_slot >= ADD_GAP_SLOTS
            and invested < MAX_INVESTED
            and buy_vol > sell_vol
            and curve.real_quote_reserves < 90 * SOL
            and mint not in pending_mints
            and cap >= 10_000_000
        ):
            amount = min(cap, ADD_SLICE, int(MAX_INVESTED - invested), cash - CASH_KEEP)
            if amount >= 10_000_000:
                orders.append({
                    "side": "buy", "mint": mint, "quote_lamports": amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                cash -= amount + state.tx_fee_lamports()
    return cash


def entry_orders(state, batch, orders, cash):
    """First tickets on dip candidates, plus guardrail filler if behind pace."""
    slot = batch["slot"]
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    candidates = []
    filler_candidates = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint in seen or mint in state.positions or mint in pending_mints:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.traded:
            continue
        if coin.creator_sold > max(coin.creator_bought, 1) and coin.creator_sold > 0.3 * SOL:
            continue
        reserve = curve.real_quote_reserves
        if curve.virtual_token_reserves <= 0 or coin.peak_price <= 0:
            continue
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        dip = 1.0 - price / coin.peak_price
        buy_vol, sell_vol = flow_totals(coin, slot)
        share = buy_vol / (buy_vol + sell_vol + 1)
        if (
            RQ_LO <= reserve <= RQ_HI
            and DIP_LO <= dip <= DIP_HI
            and len(coin.buyers) >= MIN_BUYERS
            and slot - coin.created_slot <= MAX_AGE_SLOTS
            and share >= MIN_BUY_SHARE
            and buy_vol >= MIN_BUY_FLOW
        ):
            candidates.append((buy_vol, mint))
        elif reserve >= FILLER_MIN_RQ and len(coin.buyers) >= 20:
            filler_candidates.append((reserve, mint))

    def place(mint, ticket, sleeve):
        nonlocal cash, slots_free
        if slots_free <= 0:
            return False
        amount = min(ticket, state.max_buy_lamports(mint), cash - int(0.3 * SOL))
        if amount < MIN_ORDER:
            return False
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        cash -= amount + state.tx_fee_lamports()
        slots_free -= 1
        coin = coins[mint]
        coin.traded = True
        coin.sleeve = sleeve
        if sleeve == "filler":
            coin.filler_since = slot
        if amount >= 10_000_000:
            roundtrip_coins.add(mint)
        return True

    # Drawdown guard: with little free cash left, stop opening new dip
    # tickets and keep what remains for adds on proven winners and filler.
    if cash >= int(1.5 * SOL):
        for _, mint in sorted(candidates, reverse=True):
            place(mint, FIRST_TICKET, "dip")
    elapsed = slot - (first_slot if first_slot is not None else slot)
    need = 0
    for after, target in PACE_CHECKS:
        if elapsed > after and len(roundtrip_coins) < target:
            need = max(need, target - len(roundtrip_coins))
    if need > 0 and slots_free > 1:
        for _, mint in sorted(filler_candidates, reverse=True):
            if need <= 0:
                break
            if place(mint, FILLER_TICKET, "filler"):
                need -= 1
    return cash


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    absorb_batch(state, batch)
    orders = []
    cash = state.free_cash_lamports()
    cash = position_orders(state, batch["slot"], orders, cash)
    entry_orders(state, batch, orders, cash)
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
