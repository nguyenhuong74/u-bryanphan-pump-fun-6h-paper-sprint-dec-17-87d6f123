"""Six-Hour Flow Rider: a deterministic paper-trading bot for pump.fun replays.

Idea: most bonding-curve coins die quietly, but a coin that suddenly attracts
broad, persistent net buying (many distinct buyers, buy flow dominating sell
flow, price confirming) tends to keep moving for a short while. This bot rides
only that kind of flow, in small capped clips, and leaves quickly: a hard
stop-loss, a trailing stop once a trade is meaningfully green, a take-profit
ladder top, and a time stop so no position can rot. It never chases a coin
that has already gone vertical, never buys thin liquidity, and keeps at most
the harness position cap open, so a handful of rugs cannot sink the book.

Paper money only: orders are protocol messages to the replay harness. No
network, no wallet, no clock, no randomness -- the same input stream always
produces the same orders.
"""

import io
import json
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402  (kit shim, vendored per its own instructions)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -----------------------------------------------------------
# Local replay on the kit's dev dataset showed broad momentum-chasing on
# mid/large curves loses steadily to fees and local tops, while small clips
# on young, still-small curves with broad buying and a far take-profit had
# positive skew. The constants below encode that; the pace rule further down
# relaxes them only if entries fall behind the pace the guardrails need.
WINDOW_SLOTS = 160          # ~64s of flow history for the entry signal
MIN_REAL_RESERVE = 1 * SOL  # below this the curve is too thin to exit cleanly
MAX_REAL_RESERVE = 8 * SOL  # young curves only; the easy move is early
MIN_TRADES = 10             # coin must have some tape behind it
MIN_BUYERS = 5              # distinct buyers in the window (breadth, not one whale)
MIN_NET_FLOW = SOL // 2     # net buy flow in the window, lamports
MIN_BUY_SHARE = 0.62        # buys / (buys + sells) by SOL in the window
MIN_RISE = 0.03             # price confirmation over the window
MAX_RISE = 0.55             # already vertical: do not chase
MAX_PULLBACK_FROM_PEAK = 0.18  # window peak vs now: avoid buying the dump

# --- sizing / risk -----------------------------------------------------------
CLIP_LAMPORTS = 100_000_000       # 0.10 SOL target clip (curve cap usually binds)
MIN_CLIP = 20_000_000             # 0.02 SOL floor (guardrail round trips are 0.01)
CASH_FRACTION = 0.10              # never commit more than 10% of free cash per clip
STOP_LOSS = -0.15                 # exit at -15% vs average cost
TAKE_PROFIT = 1.0                 # exit at +100%: let the rare runner pay for rugs
TRAIL_ARM = 0.5                   # trailing stop arms at +50%
TRAIL_GIVEBACK = 0.25             # ...and exits 25% below the best mark since entry
TIME_STOP_SLOTS = 1800            # ~12 minutes, then leave regardless
STALE_SLOTS = 500                 # no trades for ~200s while held: leave
COOLDOWN_SLOTS = 400              # per-mint pause after an exit before re-entry
MAX_ENTRIES = 60                  # fee-drag budget for the whole window
PACE_SLOTS_PER_ENTRY = 1500       # guardrails want 20+ round trips in 6h (~54k slots)
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 900


class Coin:
    """Rolling tape for one mint: recent trades plus entry bookkeeping."""

    __slots__ = ("trades", "tape", "last_slot", "entered_slot", "best_mark",
                 "cooldown_until", "entries")

    def __init__(self):
        self.trades = 0
        self.tape = deque()        # (slot, signed_sol, buyer_or_None, price)
        self.last_slot = -1
        self.entered_slot = None
        self.best_mark = 0.0       # best position value / cost since entry
        self.cooldown_until = -1
        self.entries = 0


coins = {}
total_entries = 0
first_slot = None


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _observe(state, batch):
    """Fold this batch's trade events into the rolling tape."""
    slot = state.slot
    touched = []
    for e in batch.get("events") or ():
        if not isinstance(e, dict) or e.get("event") != "TradeEvent":
            continue
        mint = e.get("mint")
        if not isinstance(mint, str):
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin()
        amount = _int(e.get("sol_amount") or e.get("quote_amount"))
        is_buy = bool(e.get("is_buy"))
        curve = state.curves.get(mint)
        coin.tape.append((slot, amount if is_buy else -amount,
                          e.get("user") if is_buy else None, _price(curve)))
        coin.trades += 1
        coin.last_slot = slot
        touched.append(mint)
    # Prune tapes we touched; untouched ones are pruned when next seen.
    cutoff = slot - WINDOW_SLOTS
    for mint in touched:
        tape = coins[mint].tape
        while tape and tape[0][0] < cutoff:
            tape.popleft()
    return touched


def _signal(coin, curve, relaxed=False):
    """Entry score for a coin, or None when it does not qualify.

    ``relaxed`` is the pace fallback: wider reserve band, fewer buyers and
    less flow required, used only when entries lag the guardrail pace.
    """
    if curve is None or curve.complete:
        return None
    max_reserve = MAX_REAL_RESERVE * 3 if relaxed else MAX_REAL_RESERVE
    if not (MIN_REAL_RESERVE <= curve.real_quote_reserves <= max_reserve):
        return None
    if coin.trades < (6 if relaxed else MIN_TRADES) or len(coin.tape) < 6:
        return None
    buy_sol = sell_sol = 0
    buyers = set()
    first_price = peak_price = 0.0
    for _slot, signed, buyer, price in coin.tape:
        if signed >= 0:
            buy_sol += signed
            if buyer:
                buyers.add(buyer)
        else:
            sell_sol -= signed
        if price > 0:
            if first_price == 0.0:
                first_price = price
            peak_price = max(peak_price, price)
    now = _price(curve)
    if now <= 0 or first_price <= 0:
        return None
    net = buy_sol - sell_sol
    gross = buy_sol + sell_sol
    min_flow = MIN_NET_FLOW // 3 if relaxed else MIN_NET_FLOW
    min_share = 0.55 if relaxed else MIN_BUY_SHARE
    if net < min_flow or gross <= 0 or buy_sol / gross < min_share:
        return None
    if len(buyers) < (3 if relaxed else MIN_BUYERS):
        return None
    rise = now / first_price - 1.0
    if not ((0.0 if relaxed else MIN_RISE) <= rise <= MAX_RISE):
        return None
    if peak_price > 0 and now < peak_price * (1.0 - MAX_PULLBACK_FROM_PEAK):
        return None
    # Rank qualifying coins by net flow relative to curve size, breadth as a
    # tiebreak: strong flow into a still-small curve moves price most.
    return (net / max(curve.real_quote_reserves, 1)) * (1.0 + 0.05 * len(buyers))


def _exit_orders(state):
    """Sell orders for held positions that hit a risk rule."""
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint, holding in sorted(state.positions.items()):
        if mint in pending_sells:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        now = _price(curve)
        # Mark value of the holding at curve price vs what it cost.
        value_ratio = None
        if now > 0 and holding.cost_lamports > 0:
            value_ratio = holding.token_amount * now / holding.cost_lamports
        reason = False
        if curve is not None and curve.complete:
            reason = True
        elif value_ratio is not None:
            pnl = value_ratio - 1.0
            if coin is not None:
                coin.best_mark = max(coin.best_mark, value_ratio)
            if pnl <= STOP_LOSS or pnl >= TAKE_PROFIT:
                reason = True
            elif (coin is not None and coin.best_mark >= 1.0 + TRAIL_ARM
                    and value_ratio <= coin.best_mark * (1.0 - TRAIL_GIVEBACK)):
                reason = True
        if not reason and coin is not None and coin.entered_slot is not None:
            if state.slot - coin.entered_slot >= TIME_STOP_SLOTS:
                reason = True
            elif coin.last_slot >= 0 and state.slot - coin.last_slot >= STALE_SLOTS:
                reason = True
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if coin is not None:
                coin.entered_slot = None
                coin.best_mark = 0.0
                coin.cooldown_until = state.slot + COOLDOWN_SLOTS
    return orders


def _entry_orders(state, touched, slots_free):
    global total_entries
    if slots_free <= 0 or total_entries >= MAX_ENTRIES:
        return []
    held = set(state.positions)
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    # Behind the pace needed for 20+ round trips in the window? Relax the
    # filters (and shrink clips below) rather than fail the guardrail.
    elapsed = state.slot - first_slot if first_slot is not None else 0
    relaxed = total_entries * PACE_SLOTS_PER_ENTRY < elapsed - PACE_SLOTS_PER_ENTRY
    candidates = []
    for mint in dict.fromkeys(touched):  # dedupe, keep order
        if mint in held or mint in pending_buys:
            continue
        coin = coins[mint]
        if state.slot < coin.cooldown_until or coin.entries >= 3:
            continue
        score = _signal(coin, state.curves.get(mint), relaxed=relaxed)
        if score is not None:
            candidates.append((score, mint))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    orders = []
    free_cash = state.free_cash_lamports()
    for _score, mint in candidates:
        if len(orders) >= slots_free or total_entries >= MAX_ENTRIES:
            break
        cap = state.max_buy_lamports(mint)
        clip = MIN_CLIP * 2 if relaxed else CLIP_LAMPORTS
        size = min(clip, int(cap * 0.95), int(free_cash * CASH_FRACTION))
        if size < MIN_CLIP:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= size + state.tx_fee_lamports()
        total_entries += 1
        coin = coins[mint]
        coin.entries += 1
        coin.entered_slot = state.slot
        coin.best_mark = 0.0
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = state.slot
    touched = _observe(state, batch)
    orders = _exit_orders(state)
    max_positions = state.hello["caps"]["max_open_positions"]
    # A sell decided now frees its slot only once filled, so count committed
    # positions as the harness does and let entries use what is truly free.
    slots_free = max_positions - state.committed_position_count()
    orders.extend(_entry_orders(state, touched, slots_free))
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


class _SanitizingInput(io.RawIOBase):
    """Drop malformed events/marks/fills from batch lines before the shim
    folds them into state, so one junk record cannot kill the run. Valid
    harness traffic passes through byte-identical in content."""

    _RESERVE_KEYS = ("virtual_token_reserves", "virtual_quote_reserves",
                     "real_token_reserves", "real_quote_reserves")

    def __init__(self, raw):
        self._raw = raw

    def readable(self):
        return True

    def readline(self, size=-1):
        while True:
            line = self._raw.readline(size)
            if not line or not line.strip():
                return line
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # not JSON: skip rather than die
            if not isinstance(msg, dict) or msg.get("type") != "batch":
                return line
            events = []
            for e in msg.get("events") or ():
                if not isinstance(e, dict) or not isinstance(e.get("mint"), str):
                    continue
                keys = self._RESERVE_KEYS if e.get("event") == "TradeEvent" else \
                    self._RESERVE_KEYS[:3] if e.get("event") == "CreateEvent" else ()
                if any(_int(e.get(k), -1) < 0 for k in keys):
                    continue
                events.append(e)
            msg["events"] = events
            msg["marks"] = [m for m in msg.get("marks") or ()
                            if isinstance(m, dict) and isinstance(m.get("mint"), str)
                            and all(_int(m.get(k), -1) >= 0 for k in self._RESERVE_KEYS)]
            msg["fills"] = [f for f in msg.get("fills") or ()
                            if isinstance(f, dict) and isinstance(f.get("client_id"), str)]
            return (json.dumps(msg, separators=(",", ":")) + "\n").encode()


if __name__ == "__main__":
    makefun_bot.run(on_batch, input=_SanitizingInput(sys.stdin.buffer))
