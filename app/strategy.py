"""Python port of the signal and trade engine of
"HTF Sweep CISD Setups [WillyAlgoTrader]" v1.7.1, with its DEFAULT settings.

Only the parts that affect orders with default inputs are ported:
sweep triggers, LTF pivot breaker, "Breaker Close" limit entry, structure stop
at the sweep extreme, 1R/2R/3R targets, break-even after TP1, order expiry,
reversal on opposite signal. Drawings, dashboard and disabled filters are omitted.

Pure Python: no MetaTrader dependency. Feed closed bars in time order.
Bar times are broker server time in epoch seconds.
"""
from collections import namedtuple
from dataclasses import dataclass, field

Bar = namedtuple("Bar", "time open high low close")
Signal = namedtuple("Signal", "id direction market entry sl tp1 tp2 tp3")

# Indicator defaults
PIVOT_LEN = 3
MAX_WAIT = 36
PRE_BARS = 30
MAX_CTX_AGE = 120
LIQ_LOOKBACK = 10
PEND_EXPIRY = 60
ATR_LEN = 14
MIN_RISK_ATR = 0.25
MAX_RISK_ATR = 3.0
DISP_ATR = 0.5
TP1_R, TP2_R, TP3_R = 1.0, 2.0, 3.0
WARMUP_BARS = 50
MAX_REPLAY = 450
DAY = 86400
WEEK = 7 * DAY

# chart timeframe -> (bar seconds, higher timeframe seconds), as the indicator's
# "Auto Paired HTF" setting pairs them
TIMEFRAMES = {
    "M1": (60, 900), "M3": (180, 1800), "M5": (300, 3600), "M15": (900, 14400),
    "M30": (1800, DAY), "H1": (3600, DAY), "H2": (7200, WEEK), "H3": (10800, WEEK),
    "H4": (14400, WEEK),
}


def htf_key(t, htf_sec):
    """Identifies the higher-timeframe candle containing server time t."""
    if htf_sec == WEEK:
        return (t // DAY + 3) // 7  # weeks start on Monday (1970-01-01 was Thursday)
    return t // htf_sec


@dataclass
class HtfBar:
    h: float
    l: float
    b: int
    hb: int
    lb: int


@dataclass
class Liq:
    p: float
    b: int
    idx: int


@dataclass
class Trig:
    on: bool = False
    lvl: float = 0.0
    lvl_bar: int = 0
    anchor: int = 0

    def put(self, lvl, lvl_bar, anchor, direction):
        if not self.on or (lvl < self.lvl if direction == 1 else lvl > self.lvl):
            self.lvl, self.lvl_bar = lvl, lvl_bar
        self.anchor = min(self.anchor, anchor) if self.on else anchor
        self.on = True


@dataclass
class Ctx:
    """Works in 'bullish space': for shorts all prices are negated."""
    d: int
    active: bool = False
    trig_bar: int = 0
    created_bar: int = 0
    level: float = 0.0
    anchor: int = 0
    ext: float = None
    ext_bar: int = None
    brk: bool = False
    brk_x_bar: int = None
    br_bot: float = None
    br_close: float = None
    pivots: list = field(default_factory=list)  # (price, bar, low, close)

    def add_pivot(self, p, b, lw, cl):
        self.pivots.append((p, b, lw, cl))
        if len(self.pivots) > 40:
            self.pivots.pop(0)

    def begin(self, level, anchor, bi):
        self.active = True
        self.trig_bar = self.created_bar = bi
        self.level, self.anchor = level, anchor
        self.ext = self.ext_bar = None
        self.brk = False

    def advance(self, bi, o, h, l, c, count, atr):
        displaced = c - o >= DISP_ATR * atr
        if count and (self.ext is None or l < self.ext):
            self.ext, self.ext_bar = l, bi
            self.brk = False
        if not (count and self.ext_bar is not None and bi >= self.ext_bar):
            return
        if self.brk and c < self.br_bot:
            self.brk = False
        if not self.brk:
            for price, pb, lw, cl in reversed(self.pivots):
                if pb < self.ext_bar and pb + PIVOT_LEN <= bi:
                    if c > price and displaced:
                        self.brk = True
                        self.brk_x_bar = bi
                        self.br_bot = lw
                        self.br_close = cl
                    break


@dataclass
class Position:
    id: int
    d: int
    entry: float
    sl: float
    tp1: float
    tp3: float
    bar: int
    hit1: bool = False


@dataclass
class Pending:
    id: int
    d: int
    entry: float
    sl: float
    tp1: float
    tp2: float
    tp3: float
    bar: int


class Engine:
    def __init__(self, tick_size, htf_sec=DAY):
        if tick_size <= 0:
            raise ValueError("tick_size must be positive")
        self.tick = tick_size
        self.htf_sec = htf_sec
        self.bars = []
        self.atr = []          # ATR per bar, 0.0 while warming up
        self._tr_sum = 0.0
        self.bull = Ctx(1)
        self.bear = Ctx(-1)
        self.htfs = []
        self.cur = None
        self.htf_first_done = False
        self.htf_count = 0
        self.liq_h = []
        self.liq_l = []
        self.b_prev_done = False
        self.s_prev_done = False
        self.trade = None
        self.pending = None
        self.last_signal = None  # most recent accepted Signal

    # ---------------- helpers ----------------
    def _round(self, x):
        n = int(abs(x) / self.tick + 0.5)
        return round(n * self.tick * (1 if x >= 0 else -1), 10)

    def _update_atr(self, i):
        b = self.bars[i]
        if i == 0:
            tr = b.high - b.low
        else:
            pc = self.bars[i - 1].close
            tr = max(b.high - b.low, abs(b.high - pc), abs(b.low - pc))
        if i < ATR_LEN:
            self._tr_sum += tr
            self.atr.append(self._tr_sum / ATR_LEN if i == ATR_LEN - 1 else 0.0)
        else:
            self.atr.append((self.atr[i - 1] * (ATR_LEN - 1) + tr) / ATR_LEN)

    def _pivots(self, i):
        p = i - PIVOT_LEN
        if p - PIVOT_LEN < 0:
            return
        left = self.bars[p - PIVOT_LEN:p]
        right = self.bars[p + 1:i + 1]
        mid = self.bars[p]
        if all(x.high <= mid.high for x in left) and all(x.high < mid.high for x in right):
            self.bull.add_pivot(mid.high, p, mid.low, mid.close)
        if all(x.low >= mid.low for x in left) and all(x.low > mid.low for x in right):
            self.bear.add_pivot(-mid.low, p, -mid.high, -mid.close)

    def _htf(self, i, bt, st):
        b = self.bars[i]
        new_htf = i > 0 and (htf_key(b.time, self.htf_sec)
                             != htf_key(self.bars[i - 1].time, self.htf_sec))
        if new_htf or self.cur is None:
            if self.cur is not None and self.htf_first_done:
                self.htfs.append(self.cur)
                del self.htfs[:-300]
                self.htf_count += 1
                self.liq_h.append(Liq(self.cur.h, self.cur.hb, self.htf_count))
                self.liq_l.append(Liq(self.cur.l, self.cur.lb, self.htf_count))
            if self.cur is not None:
                self.htf_first_done = True
            self.cur = HtfBar(b.high, b.low, i, i, i)
            self.b_prev_done = self.s_prev_done = False
        else:
            if b.high > self.cur.h:
                self.cur.h, self.cur.hb = b.high, i
            if b.low < self.cur.l:
                self.cur.l, self.cur.lb = b.low, i

        if self.htfs:
            p = self.htfs[-1]
            if not self.b_prev_done and b.low < p.l:
                bt.put(p.l, p.lb, i, 1)
                self.b_prev_done = True
            if not self.s_prev_done and b.high > p.h:
                st.put(p.h, p.hb, i, -1)
                self.s_prev_done = True

        swept_l = self._scan(self.liq_l, b, False)
        swept_h = self._scan(self.liq_h, b, True)
        if swept_l:
            bt.put(swept_l.p, swept_l.b, i, 1)
        if swept_h:
            st.put(swept_h.p, swept_h.b, i, -1)

    def _scan(self, arr, b, is_high):
        swept = None
        for j in range(len(arr) - 1, -1, -1):
            q = arr[j]
            if self.htf_count - q.idx >= LIQ_LOOKBACK:
                del arr[j]
            elif (b.high > q.p) if is_high else (b.low < q.p):
                if swept is None or ((q.p > swept.p) if is_high else (q.p < swept.p)):
                    swept = q
                del arr[j]
        return swept

    def _run_ctx(self, t, trig, i):
        started = False
        if trig.on:
            lvl = t.d * trig.lvl
            if not t.active:
                t.begin(lvl, trig.anchor, i)
                started = True
            else:
                t.trig_bar = i
                if lvl < t.level:
                    t.level = lvl
        if t.active:
            n = 0
            if started:
                n = max(0, min(max(i - t.anchor, 0) + PRE_BARS, MAX_REPLAY, i - 2))
            for k in range(i - n, i + 1):
                b = self.bars[k]
                if t.d == 1:
                    t.advance(k, b.open, b.high, b.low, b.close, k >= t.anchor, self.atr[k])
                else:
                    t.advance(k, -b.open, -b.low, -b.high, -b.close, k >= t.anchor, self.atr[k])
        if t.active and (i - t.trig_bar > MAX_WAIT or i - t.created_bar > MAX_CTX_AGE):
            t.active = False

    # ---------------- trade management ----------------
    def _manage(self, i):
        b = self.bars[i]
        tr = self.trade
        if tr is None or i <= tr.bar:
            return
        d = tr.d
        sl = tr.sl
        sl_hit = b.low <= sl if d == 1 else b.high >= sl
        tp1_hit = b.high >= tr.tp1 if d == 1 else b.low <= tr.tp1
        tp3_hit = b.high >= tr.tp3 if d == 1 else b.low <= tr.tp3
        gap_sl = b.open <= sl if d == 1 else b.open >= sl
        sl_first = sl_hit and gap_sl            # "Optimistic" intrabar model
        tp1_first = tp1_hit and not tr.hit1 and not sl_first
        if tp1_first:
            tr.hit1 = True
            tr.sl = tr.entry                    # break-even, active from next bar
        beyond = b.close <= sl if d == 1 else b.close >= sl
        tp3_close = tp3_hit and not sl_first
        sl_close = sl_hit and not tp3_close and (sl_first or not tp1_first or beyond)
        if tp3_close or sl_close:
            self.trade = None

    def _pending(self, i):
        p = self.pending
        if p is None or self.trade is not None or i <= p.bar:
            return
        b = self.bars[i]
        d = p.d
        if i - p.bar > PEND_EXPIRY:
            self.pending = None
            return
        touched = b.low <= p.entry if d == 1 else b.high >= p.entry
        if touched:
            fill = min(b.open, p.entry) if d == 1 else max(b.open, p.entry)
            self.pending = None
            gap_stop = d * (fill - p.sl) <= 0
            stop_close = b.close <= p.sl if d == 1 else b.close >= p.sl
            if not (gap_stop or stop_close):
                self.trade = Position(p.id, d, fill, p.sl, p.tp1, p.tp3, i)
        elif (b.high >= p.tp1 if d == 1 else b.low <= p.tp1):
            self.pending = None

    # ---------------- setup ----------------
    def _try_setup(self, t, i):
        if not t.active or i < WARMUP_BARS or not t.brk or t.ext is None:
            return None
        d = t.d
        e, s = t.br_close, t.ext
        b = self.bars[i]
        close = d * b.close
        # skip if price already returned to the entry after the breaker formed
        back = min(i - t.brk_x_bar - 1, 400)
        for k in range(1, back + 1):
            x = self.bars[i - k]
            if (x.low if d == 1 else -x.high) <= e:
                return None
        if not (e > s and close > s):
            return None
        market = close <= e
        en = close if market else e
        risk = en - s
        atr = self.atr[i]
        if not (risk > 0 and close > s) or atr <= 0:
            return None
        if risk / atr < MIN_RISK_ATR or risk / atr > MAX_RISK_ATR:
            return None
        levels = [en, s, en + risk * TP1_R, en + risk * TP2_R, en + risk * TP3_R]
        en, sl, tp1, tp2, tp3 = [d * self._round(d * v) for v in levels]
        if not (sl < en < tp1 < tp2 < tp3):
            return None
        filled_opposite = bool(self.trade and self.trade.d == -d and self.trade.bar == i)
        accepted = (not filled_opposite
                    and not (self.trade and self.trade.d == d)
                    and not (self.pending and self.pending.d == d))
        t.active = False
        sig = Signal(b.time, d, market, d * en, d * sl, d * tp1, d * tp2, d * tp3)
        return sig if accepted else None

    # ---------------- main entry ----------------
    def process(self, bar):
        """Process one closed bar. Returns an accepted Signal or None."""
        if self.bars and bar.time <= self.bars[-1].time:
            raise ValueError("bars must be strictly increasing in time")
        self.bars.append(bar)
        i = len(self.bars) - 1
        self._update_atr(i)
        self._pivots(i)

        bt, st = Trig(), Trig()
        self._htf(i, bt, st)
        self._run_ctx(self.bull, bt, i)
        self._run_ctx(self.bear, st, i)

        self._manage(i)
        self._pending(i)

        a = self._try_setup(self.bull, i)
        b = self._try_setup(self.bear, i)
        if a and b:            # "Skip both"
            return None
        sig = a or b
        if sig is None:
            return None

        if self.trade and self.trade.d == -sig.direction:
            self.trade = None
        if self.pending and self.pending.d == -sig.direction:
            self.pending = None
        if self.trade is None:
            if sig.market:
                self.trade = Position(sig.id, sig.direction, sig.entry, sig.sl,
                                      sig.tp1, sig.tp3, i)
            else:
                self.pending = Pending(sig.id, sig.direction, sig.entry, sig.sl,
                                       sig.tp1, sig.tp2, sig.tp3, i)
        self.last_signal = sig
        return sig

    def live_ids(self):
        """Signal ids whose broker limit order is still allowed to exist."""
        return {x.id for x in (self.pending, self.trade) if x is not None}
        
