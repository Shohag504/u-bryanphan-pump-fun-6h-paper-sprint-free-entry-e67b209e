"""FreshCatch: an honest-launch scalper for the Pump.fun 6H Paper Sprint.

Idea
----
Most pump.fun launches lose money: the creator (or a bundled cluster) dumps on
late buyers. The coins that pay are the ones that launch honestly — the creator
puts real SOL of their own in, a handful of unrelated wallets pile in with them,
and nobody sells in the opening slots. This bot watches every coin's opening
tape from its CreateEvent and buys only launches that read honest, then lets
winners run under a trailing stop while cutting losers fast.

How it works
------------
* Tape. For every mint the bot records, from the batch events in order: the
  creator's own buys inside the first 3 slots after creation, the set of
  distinct non-creator buyers, every sell (and whether the creator sold), the
  create price and the latest price (virtual SOL reserves over virtual token
  reserves). Nothing is read from the clock, the environment or randomness;
  iteration follows first-seen order, so two runs agree byte for byte.
* Entry. A coin may be bought while it is at most MAX_AGE slots old, once its
  tape qualifies: creator bought between DEV_BUY_LO and DEV_BUY_HI in the
  first 3 slots, at least MIN_BUYERS distinct non-creator buyers, zero sells
  so far, and the creator has not sold. One buy per coin, sized at the size
  cap (1% of real SOL reserves) up to STAKE_TARGET, and only when the cap
  allows at least MIN_BUY. No scale-ins: buying more of a coin that already
  ran costs more in fees and slippage than it earns, so each coin gets a
  single entry.
* Exits. A position is sold in full when any of these fires: the position is
  worth TAKE_PROFIT over its cost, worth STOP_LOSS under its cost, it has
  risen at least TRAIL_ARM over cost and then fallen TRAIL from its best
  value, it has been held longer than MAX_HOLD slots, the creator sells while
  it is held, or no trade has hit the coin for STALE_SLOTS slots. Values are
  net of the sell fees (protocol + creator bps) and one tx fee, so the
  thresholds compare what a sell would actually bank against what was paid.
* Limits. At most 5 open positions, at most 16 orders per batch, never more
  than the free cash minus tx fees. One buy per coin per batch at most; a
  coin that fails the tape for good (creator sold, any sell, creator buy
  outside the window once the first 3 slots are over) is dropped and never
  reconsidered.

Run it as the grader does: ``PYTHONHASHSEED=0 python3 -P -s main.py``.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -----------------------------------------------------------------
STAKE_TARGET = LAMPORTS_PER_SOL // 10        # 0.10 SOL total per coin
MIN_BUY = LAMPORTS_PER_SOL // 100            # 0.01 SOL: smallest buy worth a tx fee

# --- entry tape --------------------------------------------------------------
DEV_BUY_LO = LAMPORTS_PER_SOL // 10           # creator's own buys, first 3 slots
DEV_BUY_HI = LAMPORTS_PER_SOL                 # 0.10 .. 1.00 SOL
DEV_BUY_SLOTS = 3
MIN_BUYERS = 5                                # distinct non-creator buyers
MAX_AGE = 20                                  # slots after create to still enter
MIN_AGE = 1

# --- exits (bps of cost / value) ----------------------------------------------
TAKE_PROFIT_BPS = 3500                        # +35%: bank the run before it fades
STOP_LOSS_BPS = 1200                          # -12%
TRAIL_ARM_BPS = 1500                          # trailing arms at +15% over cost
TRAIL_BPS = 800                               # exit on an 8% fall from the best
MAX_HOLD = 150                                # slots
STALE_SLOTS = 60                              # no trade for this long: leave
SLIPPAGE_BPS = 1000                           # 10% slippage allowed on every order

SELL_FEE_BPS = 95 + 30                        # protocol + creator bps on a sell


class Tape:
    """The opening tape of one mint, built from the batch events in order."""

    __slots__ = (
        "mint", "creator", "created_slot", "create_price",
        "dev_buy", "buyers", "sells", "dev_sold",
        "last_trade_slot", "last_price", "decided",
    )

    def __init__(self, mint, creator, created_slot, create_price):
        self.mint = mint
        self.creator = creator
        self.created_slot = created_slot
        self.create_price = create_price
        self.dev_buy = 0
        self.buyers = set()
        self.sells = 0
        self.dev_sold = False
        self.last_trade_slot = created_slot
        self.last_price = create_price
        self.decided = False  # True once the tape has failed for good

    def on_trade(self, event, slot):
        """Fold one TradeEvent into the tape (age is capped by the caller)."""
        age = slot - self.created_slot
        is_buy = event["is_buy"]
        user = event["user"]
        sol = int(event["sol_amount"])
        if is_buy:
            if user == self.creator:
                if age <= DEV_BUY_SLOTS:
                    self.dev_buy += sol
            else:
                self.buyers.add(user)
        else:
            self.sells += sol
            if user == self.creator:
                self.dev_sold = True
        self.last_trade_slot = slot
        self.last_price = price_of(event)

    def qualifies(self, slot):
        """True when the tape so far reads honest (and the coin is young enough).

        The creator-buy window is checked at every age: a coin whose creator
        has not yet put in at least DEV_BUY_LO simply waits (the creator may
        still buy inside the first DEV_BUY_SLOTS slots), while one whose
        creator already bought more than DEV_BUY_HI can never come back.
        """
        age = slot - self.created_slot
        if age < MIN_AGE or age > MAX_AGE:
            return False
        if self.dev_sold or self.sells > 0:
            return False
        if not (DEV_BUY_LO <= self.dev_buy <= DEV_BUY_HI):
            return False
        if len(self.buyers) < MIN_BUYERS:
            return False
        return True

    def failed_for_good(self, slot):
        """True when no later batch can make this tape qualify."""
        if self.dev_sold or self.sells > 0:
            return True
        if slot - self.created_slot > DEV_BUY_SLOTS and not (
            DEV_BUY_LO <= self.dev_buy <= DEV_BUY_HI
        ):
            return True
        return False


class Position:
    """Bookkeeping for one held coin (the harness owns the tokens)."""

    __slots__ = ("mint", "entry_slot", "entry_price", "best_price")

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.best_price = price


def price_of(event_or_curve):
    """SOL per token from virtual reserves (float; ratios only, never money)."""
    if isinstance(event_or_curve, dict):
        sol = int(event_or_curve["virtual_sol_reserves"])
        tok = int(event_or_curve["virtual_token_reserves"])
    else:
        sol = event_or_curve.virtual_quote_reserves
        tok = event_or_curve.virtual_token_reserves
    if tok <= 0:
        return 0.0
    return sol / tok


def curve_price(state, mint):
    """Latest price of a mint from the state curves, or 0.0 when unknown."""
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def net_value(state, mint, tokens, price):
    """What selling `tokens` at `price` would bank, after sell fees and one tx."""
    gross = tokens * price
    fee = gross * SELL_FEE_BPS / makefun_bot.BPS
    return gross - fee - state.tx_fee_lamports()


tapes = {}       # mint -> Tape, in first-seen order
positions = {}   # mint -> Position, for coins currently held


def on_batch(state, batch):
    slot = batch["slot"]
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()

    # -- fold the batch's events into the tapes (in order) -------------------
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(
                    mint, e["creator"], e["slot"],
                    price_of(e),
                )
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is not None:
                tape.on_trade(e, e["slot"])
        else:  # CompleteEvent: the curve is done, drop the tape
            tapes.pop(mint, None)
            positions.pop(mint, None)

    # -- forget bookkeeping for positions the harness has already closed ------
    # (but never for a coin whose buy is still in flight: its fill has not
    # landed yet, so it is not in state.positions either)
    pending_buy_mints = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
    }
    for mint in list(positions):
        if mint not in state.positions and mint not in pending_buy_mints:
            positions.pop(mint, None)

    orders = []
    free = state.free_cash_lamports()
    open_slots = caps["max_open_positions"] - state.committed_position_count()

    def can_order(amount):
        return (
            len(orders) < caps["max_orders_per_batch"]
            and free >= amount + tx
        )

    # -- exits first: sell anything that has hit a rule -----------------------
    for mint in list(state.positions):
        holding = state.positions[mint]
        pos = positions.get(mint)
        price = curve_price(state, mint)
        if price <= 0.0 or holding.token_amount <= 0:
            continue
        if pos is None:
            # A holding with no bookkeeping (e.g. the harness flattened a
            # partial): track it from here at the current price.
            pos = Position(mint, slot, price)
            positions[mint] = pos
        if price > pos.best_price:
            pos.best_price = price
        value = net_value(state, mint, holding.token_amount, price)
        cost = holding.cost_lamports
        if cost <= 0:
            continue
        best_value = net_value(state, mint, holding.token_amount, pos.best_price)
        tape = tapes.get(mint)
        sell = False
        if value >= cost * (1 + TAKE_PROFIT_BPS / makefun_bot.BPS):
            sell = True
        elif value <= cost * (1 - STOP_LOSS_BPS / makefun_bot.BPS):
            sell = True
        elif (
            best_value >= cost * (1 + TRAIL_ARM_BPS / makefun_bot.BPS)
            and value <= best_value * (1 - TRAIL_BPS / makefun_bot.BPS)
        ):
            sell = True
        elif slot - pos.entry_slot > MAX_HOLD:
            sell = True
        elif tape is not None and tape.dev_sold:
            sell = True
        elif tape is not None and slot - tape.last_trade_slot > STALE_SLOTS:
            sell = True
        if sell and can_order(0):
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            free -= tx
            positions.pop(mint, None)

    # -- entries: one buy per coin, no scale-ins -------------------------------
    pending_buys = pending_buy_mints
    for mint, tape in list(tapes.items()):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            tapes.pop(mint, None)
            continue
        if tape.decided:
            continue
        age = slot - tape.created_slot
        if age > MAX_AGE:
            tape.decided = True
            continue
        if tape.failed_for_good(slot):
            tape.decided = True
            continue
        if mint in pending_buys or mint in positions:
            continue
        price = curve_price(state, mint)
        if price <= 0.0:
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY:
            continue
        # The tape must qualify and a slot must be free.
        if not tape.qualifies(slot):
            continue
        if open_slots <= 0:
            continue
        amount = min(cap, STAKE_TARGET)
        if not can_order(amount):
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        free -= amount + tx
        open_slots -= 1
        positions[mint] = Position(mint, slot, price)
        pending_buys.add(mint)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
