#!/usr/bin/env python3
"""Conservative momentum bot for the agent-fun/replay/v2 paper-trading harness.

Protocol: newline-delimited JSON. The harness sends one "hello", then
"batch" messages (events, marks, fills, account) and finally "done" on
stdin. For every batch this bot replies on stdout with exactly one
{"type": "reply", "seq": <same seq>, "orders": [...]} line.

Strategy, in one paragraph: most fresh bonding-curve coins go to zero, so
capital preservation comes first. We only buy a coin that has already
attracted broad, buy-dominated flow (many distinct buyers, buy volume far
above sell volume, a real SOL reserve big enough that our order is a small
fraction of it), while its price is rising but not yet parabolic. Position
size is a small slice of the 10 SOL bankroll and never more than the
harness cap of 1% of the coin's real reserve. Every position has a hard
stop-loss, a trailing stop once it is comfortably green, a take-profit
ceiling, and a time stop, so no position is ever left to bleed. One entry
per coin, at most five open positions, deterministic: no randomness, no
clock, no network.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- sizing -------------------------------------------------------------
BANKROLL = 10 * LAMPORTS
MAX_POSITION = 120_000_000          # 0.12 SOL hard cap per coin
MIN_POSITION = 22_000_000           # 0.022 SOL floor (guardrail is 0.01)
RESERVE_BPS = 85                    # stay under the 100 bps-of-reserve cap
MAX_OPEN = 5
CASH_FLOOR = 1 * LAMPORTS           # never commit the last SOL

# --- entry filters ------------------------------------------------------
MIN_REAL_RESERVE = 2_600_000_000    # 2.6 SOL of real reserve before we touch it
MAX_REAL_RESERVE = 85 * LAMPORTS    # late-stage curves have little room left
MIN_AGE_SLOTS = 15                  # let the first sniper frenzy settle
MAX_AGE_SLOTS = 2_400               # ~16 minutes; older than that, stale
MIN_BUY_TRADES = 10
MIN_BUYERS = 6
MIN_BUY_SHARE = 0.72                # buy lamports / all lamports so far
MAX_SINGLE_BUY_SHARE = 0.40         # one whale >40% of buy flow = fragile:
                                    # its exit alone can drain the curve, so
                                    # broad-buyer counts alone are not enough
RESERVE_DRAIN_RATIO = 0.55          # exit if real reserve falls below 55%
                                    # of entry reserve: liquidity leaving
                                    # precedes price collapse and makes a
                                    # later sell fill far worse
MIN_RISE = 1.25                     # price vs first price we saw
MAX_RISE = 4.5                      # do not chase a vertical chart
MIN_RECENT = 1.04                   # price vs ~75 slots ago: still rising
MAX_RECENT = 1.85                   # ...but not in a single vertical leg
RECENT_SLOTS = 75

# --- exit rules ---------------------------------------------------------
STOP_LOSS = 0.82                    # -18% from entry fill price
TRAIL_ARM = 1.22                    # trailing stop arms at +22%
TRAIL_GAP = 0.86                    # exit 14% below the post-entry peak
TAKE_PROFIT = 2.6                   # bank a 2.6x, do not get greedy
FADE_GAP = 0.84                     # 16% off peak even before trail arms
SOFT_HOLD_SLOTS = 750               # ~5 min: leave unless clearly working
SOFT_HOLD_MIN = 1.10
HARD_HOLD_SLOTS = 2_600             # ~17 min absolute maximum hold
CREATOR_SELL_EXIT = True

BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 1_400


class Coin:
    __slots__ = (
        "mint", "born_slot", "creator", "first_price", "price", "peak",
        "real_reserve", "buy_trades", "sell_trades", "buy_lamports",
        "sell_lamports", "buyers", "last_slot", "last_was_buy",
        "creator_sold", "complete", "history", "entered",
        "max_buy_lamports",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.born_slot = slot
        self.creator = None
        self.first_price = None
        self.price = None
        self.peak = None
        self.real_reserve = 0
        self.buy_trades = 0
        self.sell_trades = 0
        self.buy_lamports = 0
        self.sell_lamports = 0
        self.buyers = set()
        self.last_slot = slot
        self.last_was_buy = False
        self.creator_sold = False
        self.complete = False
        self.history = deque(maxlen=64)
        self.entered = False
        self.max_buy_lamports = 0


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}       # mint -> {entry_price, entry_slot, peak}
        self.pending_buy = set()
        self.pending_sell = set()
        self.counter = 0
        self.cash = BANKROLL
        self.batch_count = 0

    # -- helpers ---------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def next_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    @staticmethod
    def price_of(virtual_quote, virtual_token):
        try:
            vq = int(virtual_quote)
            vt = int(virtual_token)
        except (TypeError, ValueError):
            return None
        if vq <= 0 or vt <= 0:
            return None
        return vq / vt

    def note_price(self, c, slot, price):
        if price is None or price <= 0:
            return
        if c.first_price is None:
            c.first_price = price
        c.price = price
        if c.peak is None or price > c.peak:
            c.peak = price
        if not c.history or c.history[-1][0] != slot:
            c.history.append((slot, price))
        else:
            c.history[-1] = (slot, price)
        pos = self.positions.get(c.mint)
        if pos is not None and price > pos["peak"]:
            pos["peak"] = price

    def recent_ratio(self, c, slot):
        """Current price over the price roughly RECENT_SLOTS ago."""
        if c.price is None or not c.history:
            return None
        target = slot - RECENT_SLOTS
        old = None
        for s, p in c.history:
            if s <= target:
                old = p
            else:
                break
        if old is None:
            # Not enough history yet: fall back to the oldest sample if it
            # is at least a third of the lookback old.
            s0, p0 = c.history[0]
            if slot - s0 < RECENT_SLOTS // 3:
                return None
            old = p0
        if old <= 0:
            return None
        return c.price / old

    # -- event intake ----------------------------------------------------
    def on_event(self, ev, slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        eslot = ev.get("slot", slot)
        if kind == "CreateEvent":
            c = self.coin(mint, eslot)
            c.born_slot = eslot
            c.creator = ev.get("creator")
            self.note_price(c, eslot, self.price_of(
                ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves"),
                ev.get("virtual_token_reserves")))
        elif kind == "TradeEvent":
            c = self.coin(mint, eslot)
            if c.creator is None:
                c.creator = ev.get("creator")
            amount = int(ev.get("sol_amount") or 0)
            if ev.get("is_buy"):
                c.buy_trades += 1
                c.buy_lamports += amount
                if amount > c.max_buy_lamports:
                    c.max_buy_lamports = amount
                if len(c.buyers) < 48:
                    c.buyers.add(ev.get("user"))
                c.last_was_buy = True
            else:
                c.sell_trades += 1
                c.sell_lamports += amount
                c.last_was_buy = False
                if ev.get("user") and ev.get("user") == c.creator:
                    c.creator_sold = True
            c.last_slot = eslot
            try:
                c.real_reserve = int(ev.get("real_quote_reserves")
                                     or ev.get("real_sol_reserves") or 0)
            except ValueError:
                pass
            self.note_price(c, eslot, self.price_of(
                ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves"),
                ev.get("virtual_token_reserves")))
        elif kind == "CompleteEvent":
            c = self.coin(mint, eslot)
            c.complete = True

    def on_fill(self, fill, slot):
        mint = fill.get("mint")
        side = fill.get("side")
        if side == "buy":
            self.pending_buy.discard(mint)
        elif side == "sell":
            self.pending_sell.discard(mint)
        if fill.get("status") != "filled":
            return
        quote = int(fill.get("quote_lamports") or 0)
        tokens = int(fill.get("token_amount") or 0)
        if side == "buy" and tokens > 0:
            price = quote / tokens
            coin = self.coins.get(mint)
            self.positions[mint] = {
                "entry_price": price,
                "entry_slot": fill.get("slot", slot),
                "peak": price,
                "entry_reserve": coin.real_reserve if coin else 0,
            }
        elif side == "sell":
            self.positions.pop(mint, None)

    # -- decisions -------------------------------------------------------
    def exit_orders(self, slot, account_positions):
        orders = []
        for mint, held in account_positions.items():
            if mint in self.pending_sell:
                continue
            c = self.coins.get(mint)
            pos = self.positions.get(mint)
            if c is None or c.price is None:
                continue
            if pos is None:
                # Position we did not record a fill for (should not happen):
                # derive an entry price from cost basis and start the clock.
                tokens = int(held.get("token_amount") or 0)
                cost = int(held.get("cost_lamports") or 0)
                if tokens <= 0 or cost <= 0:
                    continue
                pos = {"entry_price": cost / tokens, "entry_slot": slot,
                       "peak": c.price, "entry_reserve": c.real_reserve}
                self.positions[mint] = pos
            entry = pos["entry_price"]
            if entry <= 0:
                continue
            ratio = c.price / entry
            peak_ratio = pos["peak"] / entry
            held_slots = slot - pos["entry_slot"]
            entry_reserve = pos.get("entry_reserve") or 0
            reserve_drained = (
                entry_reserve > 0 and c.real_reserve > 0
                and c.real_reserve < entry_reserve * RESERVE_DRAIN_RATIO)
            reason = (
                c.complete
                or reserve_drained
                or (CREATOR_SELL_EXIT and c.creator_sold)
                or ratio <= STOP_LOSS
                or ratio >= TAKE_PROFIT
                or (peak_ratio >= TRAIL_ARM
                    and c.price <= pos["peak"] * TRAIL_GAP)
                or (peak_ratio < TRAIL_ARM
                    and c.price <= pos["peak"] * FADE_GAP
                    and held_slots >= 30)
                or (held_slots >= SOFT_HOLD_SLOTS and ratio < SOFT_HOLD_MIN)
                or held_slots >= HARD_HOLD_SLOTS
            )
            if reason:
                tokens = int(held.get("token_amount") or 0)
                if tokens > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self.next_id("s"),
                        "mint": mint,
                        "token_amount": str(tokens),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
                    self.pending_sell.add(mint)
        return orders

    def entry_candidate(self, c, slot):
        if c.entered or c.complete or c.creator_sold:
            return None
        if c.price is None or c.first_price is None:
            return None
        age = slot - c.born_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        if c.buy_trades < MIN_BUY_TRADES or len(c.buyers) < MIN_BUYERS:
            return None
        total = c.buy_lamports + c.sell_lamports
        if total <= 0 or c.buy_lamports / total < MIN_BUY_SHARE:
            return None
        if c.buy_lamports > 0 and (
                c.max_buy_lamports / c.buy_lamports > MAX_SINGLE_BUY_SHARE):
            return None
        if not c.last_was_buy:
            return None
        if c.real_reserve < MIN_REAL_RESERVE or c.real_reserve > MAX_REAL_RESERVE:
            return None
        rise = c.price / c.first_price
        if rise < MIN_RISE or rise > MAX_RISE:
            return None
        # Not already rolling over from its own peak.
        if c.peak and c.price < c.peak * 0.88:
            return None
        recent = self.recent_ratio(c, slot)
        if recent is None or recent < MIN_RECENT or recent > MAX_RECENT:
            return None
        size = min(MAX_POSITION, c.real_reserve * RESERVE_BPS // 10_000)
        if size < MIN_POSITION:
            return None
        if size > self.cash - CASH_FLOOR:
            return None
        return size

    def entry_orders(self, slot, touched, open_count):
        orders = []
        room = MAX_OPEN - open_count
        if room <= 0:
            return orders
        scored = []
        for mint in touched:
            if mint in self.positions or mint in self.pending_buy:
                continue
            c = self.coins.get(mint)
            if c is None:
                continue
            size = self.entry_candidate(c, slot)
            if size is None:
                continue
            # Prefer broad flow and a healthy but not vertical rise.
            score = (len(c.buyers) * 2 + c.buy_trades
                     + int(40 * (c.buy_lamports
                                 / max(1, c.buy_lamports + c.sell_lamports))))
            scored.append((-score, mint, size))
        scored.sort()
        for _neg, mint, size in scored[:room]:
            c = self.coins[mint]
            c.entered = True
            self.pending_buy.add(mint)
            orders.append({
                "side": "buy",
                "client_id": self.next_id("b"),
                "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
        return orders

    def prune(self, slot):
        """Drop long-dead coins so a 24h window stays light in memory."""
        if len(self.coins) < 6000:
            return
        keep = set(self.positions) | self.pending_buy | self.pending_sell
        dead = [m for m, c in self.coins.items()
                if m not in keep and slot - c.last_slot > 6000]
        for m in dead:
            del self.coins[m]

    # -- main loop -------------------------------------------------------
    def handle_batch(self, msg):
        slot = msg.get("slot", 0)
        self.batch_count += 1
        account = msg.get("account") or {}
        try:
            self.cash = int(account.get("cash_lamports") or self.cash)
        except ValueError:
            pass
        account_positions = {}
        for p in account.get("positions") or []:
            if int(p.get("token_amount") or 0) > 0:
                account_positions[p["mint"]] = p
        # Forget positions the account no longer holds and we are not
        # waiting on (harness closes: complete / flatten / writeoff).
        for mint in list(self.positions):
            if mint not in account_positions and mint not in self.pending_sell:
                del self.positions[mint]

        touched = []
        seen = set()
        for ev in msg.get("events") or []:
            self.on_event(ev, slot)
            mint = ev.get("mint")
            if mint and mint not in seen:
                seen.add(mint)
                touched.append(mint)
        for mark in msg.get("marks") or []:
            c = self.coin(mark["mint"], mark.get("slot", slot))
            try:
                c.real_reserve = int(mark.get("real_quote_reserves") or 0)
            except ValueError:
                pass
            self.note_price(c, mark.get("slot", slot), self.price_of(
                mark.get("virtual_quote_reserves"),
                mark.get("virtual_token_reserves")))
        for fill in msg.get("fills") or []:
            self.on_fill(fill, slot)

        orders = self.exit_orders(slot, account_positions)
        open_count = len(account_positions) + len(self.pending_buy)
        if len(orders) < 16:
            orders.extend(self.entry_orders(slot, touched, open_count))
        if self.batch_count % 512 == 0:
            self.prune(slot)
        return {"type": "reply", "seq": msg.get("seq", 0),
                "orders": orders[:16]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "batch":
            reply = bot.handle_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
        # "hello" needs no reply.
    return 0


if __name__ == "__main__":
    sys.exit(main())
