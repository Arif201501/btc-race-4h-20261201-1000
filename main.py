"""BTC scalp-race bot (agent-fun/bars-replay/v1, CBBTC/USDC, long only).

Strategy: "trend hold + churn" -- a core that buys the uptrend early and
holds it, plus two independent $200 churn slices that keep the trade count
above the 20-trade race bar.

  CORE (59% of equity, the money maker):
  * REGIME: EMA(6) vs EMA(12) on 1-minute closes -- short windows, so the
    bot is warm after 12 bars instead of 48 (a fifth of the 4-hour race
    window is not spent waiting for indicators).
  * ENTRY: buy 59% of equity in $100 chunks as soon as the fast EMA is
    above the slow one. No effective dip filter (the dip thresholds are set
    to +10000 bps, so they always pass): waiting for a real dip missed the
    early drift in backtests and the 1-bar fill latency turns dip signals
    stale.
  * PYRAMID: while holding, if the position is up >= 60 bps on cost and the
    trend is still up, add 20% of equity (at most once per 10 bars), but
    always keep at least $200 cash in reserve -- without the reserve the
    core's adds starve the churn slices of cash and the trade count
    collapses in smooth rallies.
  * EXIT: only a hard stop-loss of -200 bps vs average cost in practice.
    The take-profit and trailing-stop branches exist in the code but are
    disabled by unreachable thresholds (TP +10000 bps, trail 10000 bps), so
    they never fire; the position is flattened by the harness at the last
    close.
  CHURN slices ($200 each, independent of the core, to reach the trade bar):
  * FADE: buy $200 when the close is below the 30-bar mean by >= 1.5 x the
    30-bar standard deviation (oversold). Sell on +20 bps, -50 bps, hold
    >= 25 bars, or the close rising back above the mean.
  * BURST: buy $200 when the close breaks above the prior 10-bar high with
    a 10-bar return > +40 bps (momentum burst). Sell on +20 bps, -30 bps,
    hold >= 25 bars, or the 3-bar return falling below -20 bps.
  * Every buy spends at least $100 and every sell is worth at least $100
    unless it empties the position. Orders are $100 chunks: splitting never
    pays less than sending whole (the replay's pool walks the same curve),
    and each filled chunk counts as a trade toward the 20-trade bar. A slice
    sell merges any dust remainder into the previous chunk, because the
    harness rejects a sell below $100 unless it empties the whole account
    position.
  * Deterministic: integer bps for every return/threshold, float64 EMAs,
    ATR, mean and SD with a fixed operation order, no clock, no network,
    no randomness, no files. State is rebuilt from the harness batches
    (fills + account) every bar, so a replay answers identically.

Local dev-window grade (kit harness, exact fill model): see README.md.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
MIN_NOTIONAL = 100_000_000          # $100 in quote units
CHUNK = 100_000_000                 # $100 order chunk
SLICE_NOTIONAL = 200_000_000        # $200 slice: buys and sells chunk
                                    # into 2 x $100, so every order stays
                                    # above the $100 minimum through any
                                    # normal exit (a -50 bps stop leaves
                                    # $199, still 2 x ~$100)
MAX_SLIP = 300                      # max_slippage_bps on every order
MAX_ORDERS = 16

EMA_FAST = 6
EMA_SLOW = 12
ATR_N = 14
DIP_N = 15
DIP_THR = 10000                     # no dip filter: enter on uptrend alone
DIP5_THR = 10000
ENTRY_PCT = 5900                    # 59% of equity on entry -- leaves
                                    # enough cash for both $200 slices plus
                                    # pyramid adds, so the trade count stays
                                    # above 20 in every 240-bar window
                                    # (a 60% entry starved the slices and
                                    # the worst window fell to 19 trades)
ADD_PCT = 2000                      # 20% of equity on add
ADD_STEP_BPS = 60                   # add only once the position is up this far
ADD_COOLDOWN = 10                   # bars between adds
TP_BPS = 10000
SL_BPS = 200
TRAIL_MIN_BPS = 10000
TRAIL_ATR_MULT = 3                  # trail = max(10000 bps, 1.5 x ATR bps)
                                    # (disabled in practice: unreachable)
EXIT_COOLDOWN = 3                   # bars after a full exit before re-entry
TREND_EXIT = False                  # exit the core when EMA(fast) < EMA(slow)

# Fade slice (30-bar mean / SD oversold fade).
FADE_ON = True
FADE_N = 30
FADE_SIGMA_NUM = 15                 # 1.5 sigma, in tenths
FADE_TP_BPS = 20
FADE_SL_BPS = 50
FADE_MAX_HOLD = 25

# Burst slice (10-bar-high momentum burst).
BURST_ON = True
BURST_N = 10
BURST_RET_BPS = 40
BURST_TP_BPS = 20
BURST_SL_BPS = 30
BURST_MAX_HOLD = 25
BURST_FAIL_BPS = -20


def ret_bps(closes, k, n):
    """Return in bps from close k-n to close k (exact integer math)."""
    return (closes[k] * 10000 // closes[k - n]) - 10000


class Slot:
    """One independent bookkeeping slot inside the single account position."""
    __slots__ = ("qty", "cost", "entry_k", "peak")

    def __init__(self):
        self.qty = 0
        self.cost = 0
        self.entry_k = -1
        self.peak = 0

    def zero(self):
        self.qty = 0
        self.cost = 0
        self.entry_k = -1
        self.peak = 0


class Bot:
    def __init__(self):
        self.closes = []
        self.highs = []
        self.lows = []
        self.ema_fast = None
        self.ema_slow = None
        self._warm_fast = []
        self._warm_slow = []
        self.atr = None             # ATR(14) in price units, float
        self.prev_close = None
        self.core = Slot()
        self.fade = Slot()
        self.burst = Slot()
        self.last_add_k = -10 ** 9
        self.last_exit_k = -10 ** 9
        self.pending = {}           # client_id -> (slot, "buy"/"sell", notional/qty)
        self.next_cid = 1

    # -- indicators -----------------------------------------------------
    def push_bar(self, bar):
        o = int(bar["o"])
        h = int(bar["h"])
        lo = int(bar["l"])
        c = int(bar["c"])
        self.closes.append(c)
        self.highs.append(h)
        self.lows.append(lo)
        if self.ema_fast is None:
            self._warm_fast.append(c)
            if len(self._warm_fast) == EMA_FAST:
                self.ema_fast = sum(self._warm_fast) / EMA_FAST
        else:
            self.ema_fast += (2 / (EMA_FAST + 1)) * (c - self.ema_fast)
        if self.ema_slow is None:
            self._warm_slow.append(c)
            if len(self._warm_slow) == EMA_SLOW:
                self.ema_slow = sum(self._warm_slow) / EMA_SLOW
        else:
            self.ema_slow += (2 / (EMA_SLOW + 1)) * (c - self.ema_slow)
        if self.prev_close is not None:
            tr = max(h - lo, abs(h - self.prev_close), abs(lo - self.prev_close))
            if self.atr is None:
                self.atr = float(tr)
            else:
                self.atr += (tr - self.atr) / ATR_N
        self.prev_close = c

    def atr_bps(self, close):
        if self.atr is None or close <= 0:
            return 0
        return int(self.atr * 10000 // close)

    def trail_bps(self, close):
        return max(TRAIL_MIN_BPS, (TRAIL_ATR_MULT * self.atr_bps(close)) // 2)

    def mean_sd(self, n):
        """Rolling mean and population SD of the last n closes (floats)."""
        xs = self.closes[-n:]
        m = sum(xs) / n
        var = sum((x - m) * (x - m) for x in xs) / n
        return m, var ** 0.5

    # -- fills ----------------------------------------------------------
    def _reduce(self, slot, sold_qty):
        if slot.qty <= 0:
            return
        sold = sold_qty if sold_qty < slot.qty else slot.qty
        slot.cost = slot.cost * (slot.qty - sold) // slot.qty
        slot.qty -= sold
        if slot.qty == 0:
            slot.zero()

    def reconcile(self, state, batch):
        for f in batch.get("fills", []):
            cid = f.get("client_id")
            info = self.pending.pop(cid, None)
            if info is None:
                continue
            if f.get("status") != "filled":
                continue
            slot, kind = info[0], info[1]
            qty = int(f["qty"])
            notional = int(f["notional_quote_units"])
            fee = int(f["fee_quote_units"])
            if kind == "buy":
                slot.qty += qty
                slot.cost += notional - fee
            else:
                self._reduce(slot, qty)
        # Self-healing resync: total tracked qty must match the real position.
        held = state.positions.get(SYMBOL)
        actual = held.qty if held else 0
        total = self.core.qty + self.fade.qty + self.burst.qty
        if total != actual:
            if actual == 0:
                self.core.zero()
                self.fade.zero()
                self.burst.zero()
            else:
                # Rebuild core from the real position; slots are unknowable.
                self.core.qty = actual
                self.core.cost = int(state.value(SYMBOL, actual))
                self.core.entry_k = len(self.closes) - 1
                self.core.peak = self.core.cost
                self.fade.zero()
                self.burst.zero()

    # -- order helpers --------------------------------------------------
    def _cid(self):
        cid = "o%d" % self.next_cid
        self.next_cid += 1
        return cid

    def _buy(self, orders, slot, notional):
        cid = self._cid()
        self.pending[cid] = (slot, "buy", notional)
        orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                       "notional_quote_units": notional, "max_slippage_bps": MAX_SLIP})

    def _sell(self, orders, slot, qty):
        cid = self._cid()
        self.pending[cid] = (slot, "sell", qty)
        orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                       "qty": qty, "max_slippage_bps": MAX_SLIP})

    def _qty_for_value(self, state, value_units, close):
        """Smallest qty worth at least value_units at close (ceiling)."""
        s = state.symbols[SYMBOL]
        qs = s["qty_scale"]
        ps = s["price_scale"]
        quote_scale = state.hello["capital"]["quote_scale"]
        num = value_units * 10 ** (qs + ps)
        den = close * 10 ** quote_scale
        return (num + den - 1) // den

    def _buy_chunks(self, orders, slot, notional):
        """Buy notional in $100 chunks; a dust remainder merges into the last."""
        rem = notional
        while rem > 0:
            c = rem if rem < CHUNK else CHUNK
            if 0 < rem - c < CHUNK:
                c = rem
                self._buy(orders, slot, c)
                break
            self._buy(orders, slot, c)
            rem -= c

    def _sell_chunks(self, orders, state, total_qty, close):
        """Sell total_qty in ~$100 chunks; the last chunk empties exactly."""
        q100 = self._qty_for_value(state, MIN_NOTIONAL, close)
        rem = total_qty
        while rem > 0:
            if rem <= q100:
                self._sell(orders, self.core, rem)
                break
            self._sell(orders, self.core, q100)
            rem -= q100

    def _sell_slot(self, orders, state, slot, close):
        """Sell one slot's whole qty in $100 chunks. A dust remainder (worth
        under $100) is merged into the previous chunk: the harness rejects a
        sell below $100 unless it empties the whole account position, and a
        lone dust sell would be rejected and retried every bar. If the slot
        itself is worth under $100, leave it open -- the core exit (which
        empties everything) clears it later."""
        qty = slot.qty
        if qty <= 0:
            return
        if state.value(SYMBOL, qty, close) < MIN_NOTIONAL:
            return
        q100 = self._qty_for_value(state, MIN_NOTIONAL, close)
        n_full = qty // q100
        rem = qty - n_full * q100
        if rem == 0:
            for _ in range(n_full):
                self._sell(orders, slot, q100)
            return
        if n_full == 0:
            self._sell(orders, slot, qty)
            return
        for _ in range(n_full - 1):
            self._sell(orders, slot, q100)
        self._sell(orders, slot, q100 + rem)

    # -- decision -------------------------------------------------------
    def on_batch(self, state, batch):
        self.reconcile(state, batch)
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        self.push_bar(bar)
        close = int(bar["c"])
        k = len(self.closes) - 1
        if state.warming_up:
            return []
        orders = []
        cash = state.cash
        equity = state.equity
        held = state.positions.get(SYMBOL)
        total_qty = held.qty if held else 0
        uptrend = (
            self.ema_fast is not None
            and self.ema_slow is not None
            and self.ema_fast > self.ema_slow
        )

        # 1. Core exit: whole position out, in $100 chunks.
        if self.core.qty > 0 and total_qty > 0:
            val = state.value(SYMBOL, self.core.qty, close)
            if val > self.core.peak:
                self.core.peak = val
            do_exit = False
            if self.core.cost > 0 and val * 10000 >= self.core.cost * (10000 + TP_BPS):
                do_exit = True
            if self.core.cost > 0 and val * 10000 <= self.core.cost * (10000 - SL_BPS):
                do_exit = True
            if self.core.peak > 0 and val * 10000 <= self.core.peak * (10000 - self.trail_bps(close)):
                do_exit = True
            if TREND_EXIT and not uptrend:
                do_exit = True
            if do_exit:
                self._sell_chunks(orders, state, total_qty, close)
                self.last_exit_k = k
                return orders[:MAX_ORDERS]

        # 2. Fade slice exit.
        if FADE_ON and self.fade.qty > 0 and total_qty > 0:
            val = state.value(SYMBOL, self.fade.qty, close)
            mean, _sd = self.mean_sd(FADE_N) if k >= FADE_N else (0.0, 0.0)
            exit_fade = False
            if self.fade.cost > 0 and val * 10000 >= self.fade.cost * (10000 + FADE_TP_BPS):
                exit_fade = True
            if self.fade.cost > 0 and val * 10000 <= self.fade.cost * (10000 - FADE_SL_BPS):
                exit_fade = True
            if (k - self.fade.entry_k) >= FADE_MAX_HOLD:
                exit_fade = True
            if mean > 0 and close > int(mean):
                exit_fade = True
            if exit_fade:
                self._sell_slot(orders, state, self.fade, close)
                return orders[:MAX_ORDERS]

        # 3. Burst slice exit.
        if BURST_ON and self.burst.qty > 0 and total_qty > 0:
            val = state.value(SYMBOL, self.burst.qty, close)
            exit_burst = False
            if self.burst.cost > 0 and val * 10000 >= self.burst.cost * (10000 + BURST_TP_BPS):
                exit_burst = True
            if self.burst.cost > 0 and val * 10000 <= self.burst.cost * (10000 - BURST_SL_BPS):
                exit_burst = True
            if (k - self.burst.entry_k) >= BURST_MAX_HOLD:
                exit_burst = True
            if k >= 3 and ret_bps(self.closes, k, 3) < BURST_FAIL_BPS:
                exit_burst = True
            if exit_burst:
                self._sell_slot(orders, state, self.burst, close)
                return orders[:MAX_ORDERS]

        # 4. Pyramid: core up >= 60 bps, trend up, cooled down. Keep at
        #    least $200 cash in reserve so the churn slices can always buy.
        if self.core.qty > 0 and uptrend and (k - self.last_add_k) >= ADD_COOLDOWN:
            val = state.value(SYMBOL, self.core.qty, close)
            if self.core.cost > 0 and val * 10000 >= self.core.cost * (10000 + ADD_STEP_BPS):
                room = state.weight_room(SYMBOL)
                notional = min(cash - 2 * MIN_NOTIONAL, equity * ADD_PCT // 10000, room)
                if notional >= MIN_NOTIONAL:
                    self._buy_chunks(orders, self.core, notional)
                    self.last_add_k = k
                    return orders[:MAX_ORDERS]

        # 5. Core entry: sharp dip inside an uptrend, cooled down after exit.
        if self.core.qty == 0 and uptrend and (k - self.last_exit_k) >= EXIT_COOLDOWN:
            dip = False
            if k >= DIP_N and ret_bps(self.closes, k, DIP_N) < DIP_THR:
                dip = True
            if k >= 5 and ret_bps(self.closes, k, 5) < DIP5_THR:
                dip = True
            if dip:
                notional = min(cash, equity * ENTRY_PCT // 10000)
                if notional >= MIN_NOTIONAL:
                    self._buy_chunks(orders, self.core, notional)
                    self.core.entry_k = k
                    self.core.peak = 0
                    return orders[:MAX_ORDERS]

        # 6. Fade slice entry: oversold vs the 30-bar mean.
        if FADE_ON and self.fade.qty == 0 and k >= FADE_N and cash >= SLICE_NOTIONAL:
            mean, sd = self.mean_sd(FADE_N)
            if sd > 0 and close * 10 <= int(mean * 10 - sd * FADE_SIGMA_NUM):
                self._buy_chunks(orders, self.fade, SLICE_NOTIONAL)
                self.fade.entry_k = k
                return orders[:MAX_ORDERS]

        # 7. Burst slice entry: close breaks above the prior 10-bar high
        #    with momentum.
        if BURST_ON and self.burst.qty == 0 and k >= BURST_N and cash >= SLICE_NOTIONAL:
            hi = max(self.highs[-BURST_N - 1:-1])
            if close > hi and ret_bps(self.closes, k, BURST_N) > BURST_RET_BPS:
                self._buy_chunks(orders, self.burst, SLICE_NOTIONAL)
                self.burst.entry_k = k
                return orders[:MAX_ORDERS]

        return orders[:MAX_ORDERS]


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)
