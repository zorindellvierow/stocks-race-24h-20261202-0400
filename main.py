"""stocks-race-24h-20261202-0400: three-sleeve trend bot for four xStocks.

Sleeves (virtual capital split of the $1,000 start, one account):
  core (80%): slow momentum rotation. Every 60 bars, rank the four assets by
    trailing 240-bar return; hold the top 2 with return > +0.30%, each up to
    40% of sleeve equity. Scale in +10% of sleeve equity when a held asset's
    trailing 240-bar return passes +1.5% (once) / +2.5% (once, if it fell back).
  ema  (10%): EMA 60/480 cross per asset, 33% of sleeve equity per entry.
  mr   (10%): dip-buy mean reversion on the 10-bar return (< -0.40% in,
    > +0.30% or 120 bars out), only while the 240-bar trend is positive.

Everything is deterministic: no clock, no environment, no randomness. Sleeve
cash/positions are tracked from the fills the harness reports each batch and
reconciled against the account the harness sends, so a rejected order can
never corrupt the books. All buys respect the 50%-of-equity position cap on
the TOTAL position, the $1 minimum notional, and the 16-orders-per-reply cap.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]

# --- core rotation ---
CORE_SHARE = 0.80
ROT_L = 240          # trailing-return lookback, bars
ROT_R = 60           # rebalance cadence, bars
ROT_K = 2            # hold top-K
ROT_T = 0.003        # only buy a leader whose trailing return beats this
ROT_W = 0.40         # target weight of sleeve equity per holding
SCALEIN = ((0.015, 0.10), (0.025, 0.10))  # (trailing-return trigger, add weight)

# --- ema sleeve ---
EMA_SHARE = 0.10
EMA_FAST = 60
EMA_SLOW = 480
EMA_W = 0.33

# --- mean-reversion sleeve ---
MR_SHARE = 0.10
MR_M = 10            # dip lookback, bars
MR_X = -0.004        # buy when trailing M-bar return is below this
MR_Y = 0.003         # sell when trailing M-bar return is above this
MR_H = 120           # or after this many bars held
MR_W = 0.25

MAX_SLIP_BPS = 200
MIN_BUY_USDC = 1.0
MIN_SCALEIN_USDC = 5.0
MAX_ORDERS = 16
USDC = 1_000_000  # quote units per USDC


class Sleeve:
    """Virtual sub-account: cash (int quote units) and positions (raw qty)."""

    def __init__(self, cash):
        self.cash = cash
        self.pos = {s: 0 for s in SYMS}

    def equity(self, bot):
        total = self.cash
        for s in SYMS:
            if self.pos[s]:
                total += bot.value(s, self.pos[s])
        return total

    def value(self, bot, symbol):
        return bot.value(symbol, self.pos[symbol])


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in SYMS}      # float closes, one per batch
        self.ema_fast = {s: None for s in SYMS}  # incremental EMAs
        self.ema_slow = {s: None for s in SYMS}
        self.ema_fast_hist = {s: [] for s in SYMS}
        self.ema_slow_hist = {s: [] for s in SYMS}
        self.sleeves = {}
        self.counters = {"core": 0, "ema": 0, "mr": 0}
        self.mr_entry = {}
        self.price_scale = {}
        self.start_cash = 0

    # -- helpers ---------------------------------------------------------
    def close_float(self, symbol):
        bar = self._latest_bar(symbol)
        return None if bar is None else int(bar["c"]) / (10 ** self.price_scale[symbol])

    def _latest_bar(self, symbol):
        return self.state.latest.get(symbol)

    def value(self, symbol, qty):
        return self.state.value(symbol, qty)

    def trail_ret(self, symbol, lookback):
        hist = self.closes[symbol]
        k = len(hist) - 1
        if k < lookback or hist[k - lookback] <= 0:
            return None
        return hist[k] / hist[k - lookback] - 1.0

    def total_pos_value(self, symbol):
        total = 0
        for sl in self.sleeves.values():
            total += self.value(symbol, sl.pos[symbol])
        return total

    def cid(self, sleeve):
        self.counters[sleeve] += 1
        return "%s%d" % (sleeve[0], self.counters[sleeve])

    # -- harness callbacks ------------------------------------------------
    def on_hello(self, state):
        self.state = state
        for s in state.symbols.values():
            self.price_scale[s["symbol"]] = s["price_scale"]
        cap = int(state.hello["capital"]["quote_units"])
        self.start_cash = cap
        self.sleeves = {
            "core": Sleeve(int(cap * CORE_SHARE)),
            "ema": Sleeve(int(cap * EMA_SHARE)),
            "mr": Sleeve(cap - int(cap * CORE_SHARE) - int(cap * EMA_SHARE)),
        }

    def on_batch(self, state, batch):
        self.state = state
        self._apply_fills(batch.get("fills", []))
        self._reconcile()
        self._update_history(batch.get("bars", []))
        if state.warming_up:
            return []
        k = len(self.closes[SYMS[0]]) - 1
        orders = []
        planned = {s: self.total_pos_value(s) for s in SYMS}
        spent = 0  # buys issued this reply, quote units (must stay <= cash)
        orders += self._core_orders(k, planned, spent)
        spent = sum(o["notional_quote_units"] for o in orders if o["side"] == "buy")
        orders += self._ema_orders(k, planned, spent)
        spent = sum(o["notional_quote_units"] for o in orders if o["side"] == "buy")
        orders += self._mr_orders(k, planned, spent)
        return orders[:MAX_ORDERS]

    # -- books ------------------------------------------------------------
    def _apply_fills(self, fills):
        for f in fills:
            if f.get("status") != "filled":
                continue
            cid = f.get("client_id", "")
            sleeve = {"c": "core", "e": "ema", "m": "mr"}.get(cid[:1])
            if sleeve is None:
                continue
            sl = self.sleeves[sleeve]
            sym = f["symbol"]
            qty = int(f["qty"])
            if f["side"] == "buy":
                sl.cash -= int(f["notional_quote_units"]) + int(f["fee_quote_units"])
                sl.pos[sym] += qty
            else:
                sl.cash += int(f["notional_quote_units"]) - int(f["fee_quote_units"])
                sl.pos[sym] -= qty

    def _reconcile(self):
        # Sleeve books must sum to the account the harness reports; any drift
        # (e.g. a fee convention) is absorbed by the largest sleeve.
        core = self.sleeves["core"]
        cash_sum = sum(sl.cash for sl in self.sleeves.values())
        core.cash += self.state.cash - cash_sum
        for s in SYMS:
            total_qty = sum(sl.pos[s] for sl in self.sleeves.values())
            held = self.state.positions.get(s)
            want = held.qty if held is not None else 0
            core.pos[s] += want - total_qty

    def _update_history(self, bars):
        by_sym = {b["symbol"]: b for b in bars}
        for s in SYMS:
            bar = by_sym.get(s)
            if bar is not None:
                close = int(bar["c"]) / (10 ** self.price_scale[s])
                self.closes[s].append(close)
                af = 2.0 / (EMA_FAST + 1)
                asl = 2.0 / (EMA_SLOW + 1)
                self.ema_fast[s] = close if self.ema_fast[s] is None else af * close + (1 - af) * self.ema_fast[s]
                self.ema_slow[s] = close if self.ema_slow[s] is None else asl * close + (1 - asl) * self.ema_slow[s]
            else:
                self.closes[s].append(self.closes[s][-1] if self.closes[s] else 0.0)
            self.ema_fast_hist[s].append(self.ema_fast[s])
            self.ema_slow_hist[s].append(self.ema_slow[s])

    # -- order builders ----------------------------------------------------
    def _buy(self, sleeve, symbol, notional_usd, planned, spent):
        """A buy order in int quote units, or None if it breaks a cap."""
        sl = self.sleeves[sleeve]
        notional = int(notional_usd * USDC)
        if notional < int(MIN_BUY_USDC * USDC):
            return None
        if notional > sl.cash:
            notional = sl.cash
        if notional < int(MIN_BUY_USDC * USDC):
            return None
        room = self.state.equity // 2 - planned[symbol]
        if notional > room:
            notional = room
        if notional < int(MIN_BUY_USDC * USDC):
            return None
        if spent + notional > self.state.cash:
            notional = self.state.cash - spent
        if notional < int(MIN_BUY_USDC * USDC):
            return None
        planned[symbol] += notional
        return {"side": "buy", "client_id": self.cid(sleeve), "symbol": symbol,
                "notional_quote_units": notional, "max_slippage_bps": MAX_SLIP_BPS}

    def _sell_all(self, sleeve, symbol, planned):
        sl = self.sleeves[sleeve]
        qty = sl.pos[symbol]
        if qty <= 0:
            return None
        planned[symbol] -= self.value(symbol, qty)
        return {"side": "sell", "client_id": self.cid(sleeve), "symbol": symbol,
                "qty": qty, "max_slippage_bps": MAX_SLIP_BPS}

    def _core_orders(self, k, planned, spent):
        core = self.sleeves["core"]
        eq = core.equity(self)
        orders = []
        if k % ROT_R == 0 and k >= ROT_L:
            rets = {}
            for s in SYMS:
                r = self.trail_ret(s, ROT_L)
                if r is not None:
                    rets[s] = r
            ranked = sorted(rets.items(), key=lambda kv: -kv[1])
            targets = {s for s, r in ranked[:ROT_K] if r > ROT_T}
            for s in SYMS:
                if s not in targets and core.pos[s] > 0:
                    o = self._sell_all("core", s, planned)
                    if o is not None:
                        orders.append(o)
            for s in SYMS:
                if s not in targets:
                    continue
                cur = core.value(self, s)
                need_usd = (ROT_W * eq - cur) / USDC
                if need_usd > MIN_BUY_USDC:
                    o = self._buy("core", s, need_usd, planned, spent)
                    if o is not None:
                        orders.append(o)
                        spent += o["notional_quote_units"]
            return orders
        if k >= ROT_L:
            for s in SYMS:
                if core.pos[s] <= 0:
                    continue
                r = self.trail_ret(s, ROT_L)
                if r is None:
                    continue
                cur = core.value(self, s)
                for thr, add in SCALEIN:
                    if r > thr and ROT_W * eq <= cur < (ROT_W + add) * eq:
                        o = self._buy("core", s, add * eq / USDC, planned, spent)
                        if o is not None and o["notional_quote_units"] >= int(MIN_SCALEIN_USDC * USDC):
                            orders.append(o)
                            spent += o["notional_quote_units"]
                        break
        return orders

    def _ema_orders(self, k, planned, spent):
        ema = self.sleeves["ema"]
        if k < 1:
            return []
        eq = ema.equity(self)
        orders = []
        for s in SYMS:
            f = self.ema_fast_hist[s][k]
            sl = self.ema_slow_hist[s][k]
            fp = self.ema_fast_hist[s][k - 1]
            sp = self.ema_slow_hist[s][k - 1]
            if f is None or sl is None or fp is None or sp is None:
                continue
            holding = ema.pos[s] > 0
            if not holding and fp <= sp and f > sl:
                o = self._buy("ema", s, EMA_W * eq / USDC, planned, spent)
                if o is not None:
                    orders.append(o)
                    spent += o["notional_quote_units"]
            elif holding and fp >= sp and f < sl:
                o = self._sell_all("ema", s, planned)
                if o is not None:
                    orders.append(o)
        return orders

    def _mr_orders(self, k, planned, spent):
        mr = self.sleeves["mr"]
        eq = mr.equity(self)
        orders = []
        for s in SYMS:
            r = self.trail_ret(s, MR_M)
            if r is None:
                continue
            holding = mr.pos[s] > 0
            if k >= ROT_L:
                tr = self.trail_ret(s, ROT_L)
                if tr is not None and tr < 0:
                    if holding:
                        o = self._sell_all("mr", s, planned)
                        if o is not None:
                            orders.append(o)
                        self.mr_entry.pop(s, None)
                    continue
            if not holding and r < MR_X:
                o = self._buy("mr", s, MR_W * eq / USDC, planned, spent)
                if o is not None:
                    orders.append(o)
                    spent += o["notional_quote_units"]
                    self.mr_entry[s] = k
            elif holding:
                if r > MR_Y or (s in self.mr_entry and k - self.mr_entry[s] >= MR_H):
                    o = self._sell_all("mr", s, planned)
                    if o is not None:
                        orders.append(o)
                    self.mr_entry.pop(s, None)
        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


def on_hello(state):
    BOT.on_hello(state)


makefun_bars.run(on_batch, on_hello=on_hello)
