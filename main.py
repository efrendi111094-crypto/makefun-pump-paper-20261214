#!/usr/bin/env python3
"""Sabar Sprint: a patient confirmation bot for the pump.fun 6-hour paper replay.

Wire protocol (agent-fun/replay/v2): the harness sends one JSON object per
line on stdin -- a ``hello`` (capital, caps, fees), then ``batch`` messages
(each with a ``seq``, a ``slot``, chain ``events``, curve ``marks``, our
``fills`` and the ``account``), then ``done``.  For every batch we answer
exactly one line on stdout: ``{"type":"reply","seq":<seq>,"orders":[...]}``.
Nothing else is ever printed to stdout.  Standard library only, no network,
no clock, no randomness: the same input always yields the same orders.

Strategy in one paragraph: never snipe a fresh mint (the order cap is a
fraction of the real reserve, so a newborn coin cannot even take a guardrail
sized buy, and most die in their first minute).  Instead wait until a coin
has *proven* demand -- real reserve in a sane band, many distinct buyers,
buy volume dominating sell volume, reserve still growing over the last
~150 slots, price near its recent peak but not parabolic, no single whale
and no creator dumping -- then buy a small fixed stake (0.04 SOL, 0.06 on a
strong score).  Exits are mechanical: sell half at +45%, the rest at +110%,
a trailing exit once a winner rolls over, a hard -20% stop, and time stops
so capital is recycled into the next proven coin.  One round trip per coin,
at most 48 buys, a loss-streak brake, and a hard equity floor keep a bad
window from becoming a disaster, while a late-window pacing rule makes sure
the 20-coin guardrail is met with minimum-size buys if quality flow is thin.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000

# --- sizing -------------------------------------------------------------
BASE_STAKE = 40_000_000          # 0.040 SOL per ordinary entry
STRONG_STAKE = 60_000_000        # 0.060 SOL when the score is strong
MIN_STAKE = 12_000_000           # 0.012 SOL: above the 0.01 round-trip floor
CAP_USE_BPS = 9_000              # never ask for more than 90% of the size cap
BUY_SLIPPAGE_BPS = 1_200         # 12%: latency is 2 slots, pumps move fast
SELL_SLIPPAGE_BPS = 2_500        # exits must fill; certainty beats price
MAX_BUYS_TOTAL = 48              # hard ceiling on entries for the window
MAX_BUYS_PER_BATCH = 2
TARGET_DISTINCT = 24             # guardrail is 20; keep a small buffer

# --- entry filters ------------------------------------------------------
MIN_REAL = 3_500_000_000         # 3.5 SOL real reserve: demand proven, cap usable
MAX_REAL = 45_000_000_000        # 45 SOL: too late, most of the curve is done
MIN_AGE_SLOTS = 30               # let the first sniper churn settle
MAX_AGE_SLOTS = 1_800            # ~12 min: an old coin that only now moves is bait
MIN_TRADES = 25
MIN_BUYERS = 12                  # distinct buyer wallets
MIN_BUY_SHARE = 0.62             # buys / all trades
MIN_VOL_RATIO = 1.8              # buy SOL / sell SOL
MAX_WHALE_SHARE = 0.35           # largest single buyer / buy volume
MAX_CREATOR_SELL = 300_000_000   # creator sold > 0.3 SOL: walk away
LOOKBACK_SLOTS = 150             # momentum window (~1 minute)
MIN_GROWTH = 1_000_000_000       # real reserve +1.0 SOL over the window
MIN_RISE = 0.06                  # price +6% over the window ...
MAX_RISE = 0.55                  # ... but not +55%: that top is not ours to buy
MAX_OFF_PEAK = 0.08              # price within 8% of its recent peak
STRONG_SCORE = 7.0

# --- exits --------------------------------------------------------------
TAKE_HALF_AT = 0.45              # sell half at +45%
TAKE_REST_AT = 1.10              # sell the rest at +110%
TRAIL_ARM = 0.25                 # trailing exit arms at +25% ...
TRAIL_DROP = 0.18                # ... and fires 18% below the peak price
STOP_LOSS = -0.20
TIME_STOP_SLOTS = 4_500          # ~30 min held with < +10%: recycle capital
TIME_STOP_MIN_GAIN = 0.10
HARD_TIME_SLOTS = 12_000         # ~80 min: out regardless, winner or not
DUMP_DROP = 0.12                 # -12% inside 100 slots: momentum is dead
DUMP_WINDOW = 100

# --- risk brakes --------------------------------------------------------
EST_WINDOW_SLOTS = 54_000        # 6 hours at ~0.4 s per slot (soft pacing)
NO_BUY_AFTER = 0.94              # fraction of the estimated window
FLATTEN_AFTER = 0.975
EQUITY_SOFT_FLOOR = 0.92         # below 92% of capital: minimum stakes only
EQUITY_HARD_FLOOR = 0.80         # below 80%: no new buys at all
STREAK_TIGHTEN = 3               # 3 losing exits in a row: halve + tighten
STREAK_PAUSE = 5                 # 5 in a row: pause entries ...
PAUSE_SLOTS = 1_500              # ... for ~10 minutes


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Everything remembered about one mint, pruned when it goes quiet."""

    __slots__ = (
        "mint", "created_slot", "first_slot", "last_slot", "creator",
        "virtual_quote", "virtual_token", "real_quote", "complete",
        "trades", "buys", "sells", "buy_vol", "sell_vol", "buyers",
        "buyer_vol", "creator_sell_vol", "samples", "peak_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_slot = slot
        self.last_slot = slot
        self.creator = None
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.complete = False
        self.trades = 0
        self.buys = 0
        self.sells = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = set()
        self.buyer_vol = {}
        self.creator_sell_vol = 0
        self.samples = deque(maxlen=48)   # (slot, real_quote, price)
        self.peak_price = 0.0

    def price(self):
        """Lamports per token unit from the virtual reserves (0 if unknown)."""
        if self.virtual_token > 0 and self.virtual_quote > 0:
            return self.virtual_quote / self.virtual_token
        return 0.0

    def note_sample(self, slot):
        price = self.price()
        if price <= 0:
            return
        if price > self.peak_price:
            self.peak_price = price
        if self.samples and slot - self.samples[-1][0] < 8:
            self.samples[-1] = (slot, self.real_quote, price)
        else:
            self.samples.append((slot, self.real_quote, price))

    def sample_at(self, slot):
        """Oldest sample at or before ``slot`` still remembered, else None."""
        found = None
        for sample in self.samples:
            if sample[0] <= slot:
                found = sample
            else:
                break
        return found


class Position:
    """Our stake in one coin, as tracked from fills plus the account."""

    __slots__ = ("mint", "entry_slot", "tokens", "cost", "peak_price",
                 "sold_half", "exit_sent_slot")

    def __init__(self, mint, slot):
        self.mint = mint
        self.entry_slot = slot
        self.tokens = 0
        self.cost = 0
        self.peak_price = 0.0
        self.sold_half = False
        self.exit_sent_slot = -10 ** 9


class Bot:
    def __init__(self, hello):
        self.capital = as_int(hello.get("capital", {}).get("lamports"), 10 * SOL)
        caps = hello.get("caps", {})
        self.max_open = as_int(caps.get("max_open_positions"), 5)
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16)
        self.cap_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        fees = hello.get("fees", {})
        self.tx_fee = (as_int(fees.get("base_fee_lamports"), 5_000)
                       + as_int(fees.get("priority_fee_lamports"), 100_000))
        self.coins = {}
        self.positions = {}          # mint -> Position (held or buy pending)
        self.pending = {}            # client_id -> order dict we sent
        self.traded = set()          # mints already bought: never rebuy
        self.cash = self.capital
        self.first_slot = None
        self.slot = 0
        self.buys_sent = 0
        self.order_seq = 0
        self.loss_streak = 0
        self.pause_until_slot = -1
        self.tighten_until_slot = -1
        self.realized = 0            # lamports, from sell fills vs cost share
        self.market_buys = deque(maxlen=2_000)   # 1 buy / 0 sell, all coins

    # -- bookkeeping ------------------------------------------------------
    def coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def progress(self):
        if self.first_slot is None:
            return 0.0
        return max(0.0, (self.slot - self.first_slot) / EST_WINDOW_SLOTS)

    def equity_estimate(self):
        total = self.cash
        for mint, pos in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None and pos.tokens > 0 and coin.price() > 0:
                total += int(pos.tokens * coin.price())
            else:
                total += pos.cost
        return total

    def open_count(self):
        return len(self.positions)

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["amount"]
        return free

    # -- input folding ----------------------------------------------------
    def fold_event(self, event):
        kind = event.get("event")
        mint = event.get("mint")
        if not isinstance(mint, str):
            return
        slot = as_int(event.get("slot"), self.slot)
        coin = self.coin(mint, slot)
        coin.last_slot = max(coin.last_slot, slot)
        if kind == "CreateEvent":
            coin.created_slot = slot
            coin.creator = event.get("creator") or event.get("user")
            coin.virtual_quote = as_int(event.get("virtual_quote_reserves"))
            coin.virtual_token = as_int(event.get("virtual_token_reserves"))
            coin.real_quote = 0
            coin.note_sample(slot)
        elif kind == "TradeEvent":
            coin.virtual_quote = as_int(event.get("virtual_quote_reserves"),
                                        coin.virtual_quote)
            coin.virtual_token = as_int(event.get("virtual_token_reserves"),
                                        coin.virtual_token)
            coin.real_quote = as_int(event.get("real_quote_reserves"),
                                     coin.real_quote)
            amount = as_int(event.get("sol_amount")) or as_int(
                event.get("quote_amount"))
            user = event.get("user")
            coin.trades += 1
            if event.get("is_buy"):
                coin.buys += 1
                coin.buy_vol += amount
                self.market_buys.append(1)
                if isinstance(user, str) and len(coin.buyers) < 400:
                    coin.buyers.add(user)
                    coin.buyer_vol[user] = coin.buyer_vol.get(user, 0) + amount
            else:
                coin.sells += 1
                coin.sell_vol += amount
                self.market_buys.append(0)
                if user is not None and user == coin.creator:
                    coin.creator_sell_vol += amount
            coin.note_sample(slot)
        elif kind == "CompleteEvent":
            coin.complete = True

    def fold_mark(self, mark):
        mint = mark.get("mint")
        if not isinstance(mint, str):
            return
        slot = as_int(mark.get("slot"), self.slot)
        coin = self.coin(mint, slot)
        coin.virtual_quote = as_int(mark.get("virtual_quote_reserves"),
                                    coin.virtual_quote)
        coin.virtual_token = as_int(mark.get("virtual_token_reserves"),
                                    coin.virtual_token)
        coin.real_quote = as_int(mark.get("real_quote_reserves"),
                                 coin.real_quote)
        coin.note_sample(slot)

    def fold_fill(self, fill):
        client_id = fill.get("client_id")
        order = self.pending.pop(client_id, None)
        mint = fill.get("mint")
        if not isinstance(mint, str):
            return
        filled = fill.get("status") == "filled"
        side = fill.get("side")
        quote = as_int(fill.get("quote_lamports"))
        tokens = as_int(fill.get("token_amount"))
        if side == "buy":
            if filled and tokens > 0:
                pos = self.positions.get(mint) or Position(mint, self.slot)
                pos.tokens += tokens
                pos.cost += quote if quote > 0 else (order["amount"] if order else 0)
                coin = self.coins.get(mint)
                if coin is not None and coin.price() > pos.peak_price:
                    pos.peak_price = coin.price()
                self.positions[mint] = pos
            elif mint in self.positions and self.positions[mint].tokens == 0:
                # rejected buy: free the slot, but never retry this coin
                del self.positions[mint]
        elif side == "sell" and filled and not str(client_id).startswith("_"):
            pos = self.positions.get(mint)
            if pos is not None and pos.tokens > 0 and tokens > 0:
                share = min(1.0, tokens / pos.tokens)
                cost_share = int(pos.cost * share)
                pnl = quote - cost_share
                self.realized += pnl
                if share > 0.9:      # a full exit settles the streak
                    if pnl < 0:
                        self.loss_streak += 1
                        if self.loss_streak >= STREAK_PAUSE:
                            self.pause_until_slot = self.slot + PAUSE_SLOTS
                            self.loss_streak = 0
                        elif self.loss_streak >= STREAK_TIGHTEN:
                            self.tighten_until_slot = self.slot + 2_000
                    else:
                        self.loss_streak = 0
                pos.tokens = max(0, pos.tokens - tokens)
                pos.cost = max(0, pos.cost - cost_share)
                if pos.tokens == 0:
                    self.positions.pop(mint, None)

    def fold_account(self, account):
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        seen = set()
        for entry in account.get("positions", []) or []:
            mint = entry.get("mint")
            tokens = as_int(entry.get("token_amount"))
            if not isinstance(mint, str) or tokens <= 0:
                continue
            seen.add(mint)
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, self.slot)
                self.positions[mint] = pos
            pos.tokens = tokens
            cost = as_int(entry.get("cost_lamports"))
            if cost > 0:
                pos.cost = cost
        # drop tracked positions the account no longer holds (and no buy in
        # flight explains), e.g. after a curve completion close
        pending_buys = {o["mint"] for o in self.pending.values()
                        if o["side"] == "buy"}
        for mint in list(self.positions):
            if mint not in seen and mint not in pending_buys \
                    and self.positions[mint].tokens > 0:
                del self.positions[mint]

    def prune(self):
        if len(self.coins) < 4_000:
            return
        for mint in list(self.coins):
            coin = self.coins[mint]
            if mint not in self.positions \
                    and self.slot - coin.last_slot > 6_000:
                del self.coins[mint]

    # -- entry scoring ------------------------------------------------------
    def market_regime_ok(self):
        """False when the whole tape is sell-dominated: demand more proof."""
        if len(self.market_buys) < 400:
            return True
        return sum(self.market_buys) / len(self.market_buys) >= 0.45

    def score_coin(self, coin, relaxed):
        """Return a score > 0 for a buyable coin, else None."""
        if coin.complete or coin.mint in self.traded \
                or coin.mint in self.positions:
            return None
        born = coin.created_slot if coin.created_slot is not None \
            else coin.first_slot
        age = self.slot - born
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return None
        if coin.created_slot is None and age < 60:
            return None     # first seen mid-flight: watch it a little longer
        min_real = MIN_REAL // 2 if relaxed else MIN_REAL
        if not (min_real <= coin.real_quote <= MAX_REAL):
            return None
        if coin.trades < (15 if relaxed else MIN_TRADES):
            return None
        if len(coin.buyers) < (8 if relaxed else MIN_BUYERS):
            return None
        if coin.buys + coin.sells == 0:
            return None
        buy_share = coin.buys / (coin.buys + coin.sells)
        if buy_share < (0.55 if relaxed else MIN_BUY_SHARE):
            return None
        vol_ratio = coin.buy_vol / max(1, coin.sell_vol)
        if vol_ratio < (1.3 if relaxed else MIN_VOL_RATIO):
            return None
        if coin.creator_sell_vol > MAX_CREATOR_SELL:
            return None
        if coin.buy_vol > 0 and coin.buyer_vol:
            whale = max(coin.buyer_vol.values()) / coin.buy_vol
            if whale > MAX_WHALE_SHARE:
                return None
        price = coin.price()
        if price <= 0 or coin.peak_price <= 0:
            return None
        if price < coin.peak_price * (1.0 - MAX_OFF_PEAK):
            return None     # already rolling over: do not catch it
        past = coin.sample_at(self.slot - LOOKBACK_SLOTS)
        if past is None or past[0] < self.slot - 2 * LOOKBACK_SLOTS:
            return None     # not enough (or too stale) history to judge
        growth = coin.real_quote - past[1]
        rise = price / past[2] - 1.0 if past[2] > 0 else 0.0
        if growth < (MIN_GROWTH // 2 if relaxed else MIN_GROWTH):
            return None
        if rise < MIN_RISE or rise > MAX_RISE:
            return None     # flat is dead; parabolic is a top, not an entry
        score = 0.0
        score += min(3.0, growth / SOL)                    # reserve velocity
        score += min(2.0, len(coin.buyers) / 15.0)         # breadth of demand
        score += min(2.0, vol_ratio / 2.0)                 # buy dominance
        score += min(1.5, rise * 4.0)                      # clean uptrend
        score += 1.0 if 5 * SOL <= coin.real_quote <= 20 * SOL else 0.0
        return score

    def plan_buys(self, orders):
        if self.buys_sent >= MAX_BUYS_TOTAL:
            return
        if self.slot < self.pause_until_slot:
            return
        progress = self.progress()
        if progress > NO_BUY_AFTER:
            return
        equity = self.equity_estimate()
        if equity < self.capital * EQUITY_HARD_FLOOR:
            return
        distinct_done = len(self.traded)
        # pacing: if the guardrail count is behind schedule late in the
        # window, accept weaker proof at minimum size rather than miss it
        behind = distinct_done < TARGET_DISTINCT and progress > 0.55
        relaxed = behind and progress > 0.7
        tightened = self.slot < self.tighten_until_slot
        if tightened and not behind:
            relaxed = False
        regime_ok = self.market_regime_ok()
        candidates = []
        for coin in self.coins.values():
            score = self.score_coin(coin, relaxed)
            if score is None:
                continue
            if tightened and score < STRONG_SCORE:
                continue
            if not regime_ok and score < STRONG_SCORE and not relaxed:
                continue     # sell-dominated tape: only the strongest pass
            candidates.append((score, coin))
        candidates.sort(key=lambda item: (-item[0], item[1].mint))
        free = self.free_cash()
        room = self.max_open - self.open_count()
        sent = 0
        for score, coin in candidates:
            if sent >= MAX_BUYS_PER_BATCH or room <= 0:
                break
            if len(orders) >= self.max_orders:
                break
            cap = coin.real_quote * self.cap_bps // 10_000
            cap = cap * CAP_USE_BPS // 10_000
            if equity < self.capital * EQUITY_SOFT_FLOOR or relaxed:
                stake = MIN_STAKE
            elif score >= STRONG_SCORE:
                stake = STRONG_STAKE
            else:
                stake = BASE_STAKE
            if tightened:
                stake = max(MIN_STAKE, stake // 2)
            amount = min(stake, cap)
            if amount < MIN_STAKE:
                continue     # cap too small for a guardrail-sized round trip
            if free < amount + self.tx_fee:
                continue
            self.order_seq += 1
            client_id = "b%d" % self.order_seq
            orders.append({
                "side": "buy", "client_id": client_id, "mint": coin.mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending[client_id] = {"side": "buy", "mint": coin.mint,
                                       "amount": amount}
            self.positions[coin.mint] = Position(coin.mint, self.slot)
            self.traded.add(coin.mint)
            self.buys_sent += 1
            free -= amount + self.tx_fee
            room -= 1
            sent += 1

    # -- exits --------------------------------------------------------------
    def plan_sells(self, orders):
        flatten = self.progress() > FLATTEN_AFTER
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            pos = self.positions[mint]
            if pos.tokens <= 0:
                continue
            coin = self.coins.get(mint)
            if coin is not None and coin.complete:
                continue     # the harness closes completed curves itself
            if any(o["mint"] == mint and o["side"] == "sell"
                   for o in self.pending.values()):
                continue     # one exit in flight per coin is enough
            price = coin.price() if coin is not None else 0.0
            if price > pos.peak_price:
                pos.peak_price = price
            value = pos.tokens * price if price > 0 else 0.0
            gain = value / pos.cost - 1.0 if pos.cost > 0 and value > 0 else 0.0
            held = self.slot - pos.entry_slot
            fraction = 0.0
            if flatten:
                fraction = 1.0
            elif gain <= STOP_LOSS:
                fraction = 1.0
            elif gain >= TAKE_REST_AT:
                fraction = 1.0
            elif gain >= TAKE_HALF_AT and not pos.sold_half:
                fraction = 0.5
            elif pos.peak_price > 0 and gain >= TRAIL_ARM and price > 0 \
                    and price < pos.peak_price * (1.0 - TRAIL_DROP):
                fraction = 1.0
            elif held >= HARD_TIME_SLOTS:
                fraction = 1.0
            elif held >= TIME_STOP_SLOTS and gain < TIME_STOP_MIN_GAIN:
                fraction = 1.0
            elif coin is not None and price > 0:
                past = coin.sample_at(self.slot - DUMP_WINDOW)
                if past is not None and past[2] > 0 \
                        and price < past[2] * (1.0 - DUMP_DROP) \
                        and gain < TAKE_HALF_AT:
                    fraction = 1.0   # dumping now: leave before the stop
            if fraction <= 0.0:
                continue
            tokens = pos.tokens if fraction >= 1.0 \
                else max(1, pos.tokens // 2)
            self.order_seq += 1
            client_id = "s%d" % self.order_seq
            orders.append({
                "side": "sell", "client_id": client_id, "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            self.pending[client_id] = {"side": "sell", "mint": mint,
                                       "amount": tokens}
            pos.exit_sent_slot = self.slot
            if fraction < 1.0:
                pos.sold_half = True

    # -- one batch ------------------------------------------------------------
    def on_batch(self, batch):
        self.slot = as_int(batch.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills", []) or []:
            self.fold_fill(fill)
        account = batch.get("account")
        if isinstance(account, dict):
            self.fold_account(account)
        for mark in batch.get("marks", []) or []:
            self.fold_mark(mark)
        for event in batch.get("events", []) or []:
            self.fold_event(event)
        self.prune()
        orders = []
        self.plan_sells(orders)      # exits first: free slots and cash
        self.plan_buys(orders)
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            seq = message.get("seq", 0)
            if not isinstance(seq, int):
                seq = 0
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(message)
                except Exception:   # never crash: an empty reply is legal
                    orders = []
            if not isinstance(orders, list):
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
