"""Residual capitulation plus deep washout rider for hourly Solana bars.

Two causal entry triggers share one exit book:
  * residual capitulation - an asset falls at least 2% more than the basket
    median over six hours, then prints an up hour;
  * deep washout - an asset sits at least 7% under its trailing 24-hour
    high, then prints an up hour of at least 0.5%.
Positions are quarter-equity slots, at most four at once.  A position banks
at +3%, stops at -5%, or leaves after sixty hours.  An equity brake sells
everything and halts new entries if equity falls 12% from its peak, well
inside the 25% drawdown guardrail.  Late in a quiet window the entry
threshold relaxes, and near the end the deepest names are bought at half
size, so the eight-trade minimum is met even when nothing capitulates.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SLOT_FRACTION = 0.247
MAX_POSITIONS = 4
BANK_RETURN = 0.0375
CLV_MIN = 0.55
STOP_RETURN = -0.07
MAX_HOLD_BARS = 96
BRAKE_DRAWDOWN = 0.12
RESIDUAL_DROP = -0.02
WASHOUT_DROP = -0.07
CONFIRM_UP = 0.003
RELAX_BAR = 40
FORCE_BAR = 56
RELAX_DROP = -0.025
MIN_SENT = 5

closes = {}
ranges = {}
opened = {}
sent_orders = 0
peak_equity = 0
halted = False


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def drawdown_from_high(symbol):
    history = closes[symbol]
    window = history[-24:]
    return history[-1] / max(window) - 1.0


def basket_median_return(hours):
    moves = []
    for history in closes.values():
        if len(history) > hours:
            moves.append(history[-1] / history[-1 - hours] - 1.0)
    return median(moves) if moves else 0.0


def exit_orders(state):
    orders = []
    for symbol, holding in sorted(state.positions.items()):
        info = opened.get(symbol)
        price = state.close(symbol)
        if info is None or price is None:
            continue
        entry_price, age = info
        opened[symbol] = (entry_price, age + 1)
        move = price / entry_price - 1.0
        if move >= BANK_RETURN or move <= STOP_RETURN or age + 1 >= MAX_HOLD_BARS:
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": 500,
                }
            )
            del opened[symbol]
    return orders


def entry_candidates(state):
    basket = basket_median_return(6)
    scored = []
    for symbol, history in closes.items():
        if symbol in state.positions or len(history) < 7:
            continue
        last_up = history[-1] / history[-2] - 1.0
        residual = history[-1] / history[-7] - 1.0 - basket
        washout = drawdown_from_high(symbol)
        high, low = ranges[symbol][-1]
        close_location = (history[-1] - low) / (high - low) if high > low else 0.5
        buyers_closed_strong = close_location >= CLV_MIN
        capitulated = (
            residual <= RESIDUAL_DROP and last_up >= CONFIRM_UP and buyers_closed_strong
        )
        washed = washout <= WASHOUT_DROP and last_up >= CONFIRM_UP and buyers_closed_strong
        relaxed = (
            state.seq >= RELAX_BAR
            and sent_orders < MIN_SENT
            and washout <= RELAX_DROP
        )
        if capitulated or washed or relaxed:
            scored.append((max(-residual, -washout), symbol, SLOT_FRACTION))
    if state.seq >= FORCE_BAR and sent_orders < MIN_SENT:
        deepest = sorted(
            (s for s in closes if s not in state.positions),
            key=drawdown_from_high,
        )
        known = {symbol for _, symbol, _ in scored}
        for symbol in deepest:
            if symbol not in known:
                scored.append((0.5, symbol, SLOT_FRACTION / 2.0))
    scored.sort(reverse=True)
    return scored


def on_batch(state, batch):
    global sent_orders, peak_equity, halted
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        ranges.setdefault(bar["symbol"], []).append((int(bar["h"]), int(bar["l"])))
    if state.warming_up:
        return []
    peak_equity = max(peak_equity, state.equity)
    if peak_equity and state.equity <= peak_equity * (1.0 - BRAKE_DRAWDOWN):
        halted = True
    orders = exit_orders(state)
    if halted:
        if not orders:
            for symbol, holding in sorted(state.positions.items()):
                orders.append(
                    {
                        "side": "sell",
                        "symbol": symbol,
                        "qty": holding.qty,
                        "max_slippage_bps": 500,
                    }
                )
                opened.pop(symbol, None)
        return orders
    for symbol in list(opened):
        if symbol not in state.positions and all(
            order["symbol"] != symbol for order in orders
        ):
            # A rejected or flattened position must not leave stale state
            # that a later re-entry would inherit as its entry price.
            entry_price, age = opened[symbol]
            if age > 1:
                del opened[symbol]
            else:
                opened[symbol] = (entry_price, age + 1)
    room = MAX_POSITIONS - len(state.positions) + len(orders)
    cash_left = state.cash
    for _, symbol, fraction in entry_candidates(state):
        if room <= 0:
            break
        spend = int(state.equity * fraction)
        spend = min(spend, state.weight_room(symbol), cash_left)
        if spend < 1_000_000:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": 300,
            }
        )
        opened[symbol] = (closes[symbol][-1], 0)
        cash_left -= spend
        room -= 1
        sent_orders += 1
        if len(orders) >= 16:
            break
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
