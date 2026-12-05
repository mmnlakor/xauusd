"""Python port of "Self-Aware Trend System [WillyAlgoTrader]" v1.17.3 with its
DEFAULT inputs (Preset Auto), for trading decisions only.

Ported: Trend Quality Index (efficiency, ATR balance, structure, momentum),
adaptive bands (smoothed multipliers, asymmetric bands, ratchet with width
relaxation), trend flips, character-flip, pivot stop with ATR buffer and cap,
1R/2R/3R targets, break-even after TP1, flip exit, timeout, trend re-entry.

Left out because they are off by default or do not change orders: dashboard,
drawings, alerts, score and grade filters, dynamic TP, self-learning, legacy ER
band modulation, efficiency-weighted ATR, next-bar-open entry, slippage and fees.

Pure Python. Feed closed bars in time order. Bar times are broker server time in
epoch seconds. Events returned by process():
  {"kind": "entry",  "id", "bar_time", "direction", "entry", "sl", "tp", "reentry"}
  {"kind": "exit",   "id", "reason": "flip" | "timeout", "bar_time"}   (close all parts)
  {"kind": "closed", "id", "reason": "SL" | "BE" | "TP3" | "flip" | "timeout"}  (info)
"""
import math
from collections import namedtuple

Bar = namedtuple("Bar", "time open high low close")

NAN = float("nan")
DAY = 86400
TIMEFRAMES = {"M1": 60, "M3": 180, "M5": 300, "M15": 900, "M30": 1800,
              "H1": 3600, "H2": 7200, "H3": 10800, "H4": 14400}

# Preset "Auto": charts up to 5 minutes use Scalping, up to 240 minutes Default.
PRESETS = {
    "Scalping": {"atr": 10, "base": 1.5, "er": 14, "rsi": 9, "sl": 1.0},
    "Default": {"atr": 14, "base": 2.0, "er": 20, "rsi": 14, "sl": 1.5},
}

ATR_BASE_LEN = 100        # Adaptive Engine: ATR baseline length
STRUCT_LEN = 20           # Structure window
MOM_LEN = 10              # Momentum persistence window
PIVOT_LEN = 3             # Pivot strength (stop placement)
PIVOT_MAX_AGE = 100       # Maximum pivot age (bars)
W_ER, W_VOL, W_STRUCT, W_MOM = 0.35, 0.20, 0.25, 0.20   # TQI weights
Q_STRENGTH, Q_CURVE = 0.4, 1.5                           # Quality Influence / curve
MULT_SMOOTH = 0.15
RATCHET_RELAX = 0.5
ASYM_STRENGTH = 0.5
TQI_MULT_FLOOR, TQI_MULT_RANGE = 0.6, 0.8
ASYM_TIGHTEN_MAX, ASYM_WIDEN_MAX = 0.3, 0.4
CHAR_MIN_AGE, CHAR_HIGH, CHAR_LOW = 5, 0.55, 0.25        # Character-flip
SL_MAX_ATR = 4.0          # Max SL distance (xATR)
TP_R = (1.0, 2.0, 3.0)    # TP1, TP2, TP3 in R
MIN_RISK_TICKS = 2
TRADE_MAX_AGE = 100       # Trade timeout (bars)
REENTRY_LEN, REENTRY_COOLDOWN, MAX_REENTRIES = 10, 3, 1
ALLOW_REENTRY = True      # chosen by the owner
BREAKEVEN_AFTER_TP1 = True  # chosen by the owner


def preset_for(seconds):
    return "Scalping" if seconds <= 300 else "Default"


def _nan(x):
    return x != x


def _safe_div(num, den, fallback=0.0):
    if den != 0 and not _nan(num) and not _nan(den):
        return num / den
    return fallback


def _clamp(v, lo, hi):
    if _nan(v):
        return NAN
    return max(lo, min(hi, v))


def _map_clamp(v, in_lo, in_hi, out_lo, out_hi):
    t = _clamp(_safe_div(v - in_lo, in_hi - in_lo, 0.0), 0.0, 1.0)
    return out_lo + t * (out_hi - out_lo)


def _pmax(*xs):
    return NAN if any(_nan(x) for x in xs) else max(xs)


def _pmin(*xs):
    return NAN if any(_nan(x) for x in xs) else min(xs)


def _nz(x, fallback=0.0):
    return fallback if _nan(x) else x


def _half_away(x):
    return math.copysign(math.floor(abs(x) + 0.5), x)


def _round_tick(price, tick):
    """Nearest tick, halves away from zero (Pine math.round_to_mintick)."""
    return round(_half_away(price / tick) * tick, 10)


def _down_tick(value, tick):
    """Pine roundDownTick: exact ticks stay, others round toward zero-floor."""
    t = value / tick
    nearest = _half_away(t)
    k = nearest if abs(t - nearest) < 1e-6 else math.floor(t)
    return round(k * tick, 10)


def _up_tick(value, tick):
    t = value / tick
    nearest = _half_away(t)
    k = nearest if abs(t - nearest) < 1e-6 else math.ceil(t)
    return round(k * tick, 10)


class Trade:
    def __init__(self, sid, side, entry, sl, tps, bar, reentry):
        self.id = sid
        self.side = side
        self.entry = entry
        self.sl = sl
        self.tp1, self.tp2, self.tp3 = tps
        self.bar = bar
        self.reentry = reentry
        self.hit1 = self.hit2 = self.hit3 = False
        self.be = False


class Engine:
    def __init__(self, tick_size, seconds=3600):
        if tick_size <= 0:
            raise ValueError("tick_size must be positive")
        p = PRESETS[preset_for(seconds)]
        self.tick = tick_size
        self.atr_len = p["atr"]
        self.base_mult = p["base"]
        self.er_len = p["er"]
        self.sl_mult = p["sl"]
        # Pine warmupBars: no signals before this bar index
        self.warm = max(50, self.atr_len + ATR_BASE_LEN - 2, p["rsi"] + 1,
                        self.er_len, MOM_LEN, STRUCT_LEN)
        self.bars = []
        self.atr = []
        self._tr_sum = 0.0
        self.act = []
        self.pas = []
        self.lower_core, self.upper_core = [], []
        self.lower_band, self.upper_band = [], []
        self.lower_aw, self.upper_aw = [], []
        self.trend = []
        self.trend_start = 0
        self.reentries = 0
        self.last_ph = None   # (price, bar index) of the latest confirmed pivot high
        self.last_pl = None
        self.trade = None
        self.last_exit_bar = None

    # ------------------------------------------------------------------ helpers
    def _atr(self, i):
        b = self.bars[i]
        if i == 0:
            tr = b.high - b.low
        else:
            pc = self.bars[i - 1].close
            tr = max(b.high - b.low, abs(b.high - pc), abs(b.low - pc))
        n = self.atr_len
        if i < n:
            self._tr_sum += tr
            value = self._tr_sum / n if i == n - 1 else NAN
        else:
            value = (self.atr[i - 1] * (n - 1) + tr) / n
        self.atr.append(value)
        return value

    def _atr_baseline(self, i):
        n = ATR_BASE_LEN
        if i < n - 1:
            return NAN
        window = self.atr[i - n + 1:i + 1]
        if any(_nan(x) for x in window):
            return NAN
        return sum(window) / n

    def _levels(self, i, direction, valid_low, valid_high):
        b = self.bars[i]
        tick = self.tick
        atr = self.atr[i]
        entry = _round_tick(b.close, tick)
        buffer = self.sl_mult * atr
        cap = max(SL_MAX_ATR, self.sl_mult) * atr
        if direction == 1:
            base = self.last_pl[0] if valid_low else b.low
            raw = max(min(base - buffer, entry - buffer), entry - cap)
            stop = _down_tick(raw, tick)
        else:
            base = self.last_ph[0] if valid_high else b.high
            raw = min(max(base + buffer, entry + buffer), entry + cap)
            stop = _up_tick(raw, tick)
        risk = direction * (entry - stop)
        d1 = max(tick, _down_tick(risk * TP_R[0], tick))
        d2 = max(d1, _down_tick(risk * TP_R[1], tick))
        d3 = max(d2, _down_tick(risk * TP_R[2], tick))
        tps = tuple(_round_tick(entry + direction * d, tick) for d in (d1, d2, d3))
        tol = tick * 1e-6
        stop_live = direction * (b.close - stop) > tol
        ok = (stop_live and risk >= MIN_RISK_TICKS * tick - tol
              and direction * (tps[0] - entry) >= tick - tol)
        return (entry, stop, tps) if ok else None

    def _finish(self, i, t, reason, events):
        self.trade = None
        self.last_exit_bar = i
        events.append({"kind": "closed", "id": t.id, "reason": reason})

    def _settle(self, i, b, trend, events):
        """Manage the open trade on closed bar i. Returns True if it closed."""
        t = self.trade
        if t is None or i <= t.bar:
            return False
        d = t.side

        def touched(level):
            return b.high >= level if d == 1 else b.low <= level

        stop_hit = b.low <= t.sl if d == 1 else b.high >= t.sl
        if stop_hit:
            self._finish(i, t, "BE" if t.be else "SL", events)
            return True
        tp1_now = (not t.hit1) and touched(t.tp1)
        if tp1_now:
            t.hit1 = True
        if (not t.hit2) and touched(t.tp2):
            t.hit2 = True
        if (not t.hit3) and touched(t.tp3):
            t.hit3 = True
            self._finish(i, t, "TP3", events)
            return True
        opposite = d != trend
        if opposite or i - t.bar >= TRADE_MAX_AGE:
            reason = "flip" if opposite else "timeout"
            events.append({"kind": "exit", "id": t.id, "reason": reason, "bar_time": b.time})
            self._finish(i, t, reason, events)
            return True
        if tp1_now and BREAKEVEN_AFTER_TP1:
            t.sl = t.entry
            t.be = True
        return False

    # ------------------------------------------------------------------ main
    def process(self, bar):
        """Process one closed bar. Returns a list of events (see module doc)."""
        if self.bars and bar.time <= self.bars[-1].time:
            raise ValueError("bars must be strictly increasing in time")
        self.bars.append(bar)
        i = len(self.bars) - 1
        b = bar
        close = b.close
        bars = self.bars
        events = []

        atr = self._atr(i)
        base = self._atr_baseline(i)
        vol_ratio = _safe_div(atr, base, 1.0)

        # Efficiency ratio of the closing price
        n = self.er_len
        er = 0.0
        if i >= n:
            change = abs(close - bars[i - n].close)
            volat = sum(abs(bars[j].close - bars[j - 1].close) for j in range(i - n + 1, i + 1))
            er = _safe_div(change, volat, 0.0)
        er = _clamp(er, 0.0, 1.0)

        # ATR balance: best at normal to moderately high volatility
        if vol_ratio < 1.0:
            vol_bal = _map_clamp(vol_ratio, 0.5, 1.0, 0.0, 1.0)
        else:
            vol_bal = _map_clamp(vol_ratio, 1.3, 2.2, 1.0, 0.0)

        # Structure: where the close sits in the last STRUCT_LEN bars
        pos = 0.5
        if i >= STRUCT_LEN - 1:
            window = bars[i - STRUCT_LEN + 1:i + 1]
            hi = max(x.high for x in window)
            lo = min(x.low for x in window)
            pos = _safe_div(close - lo, hi - lo, 0.5)
        struct = _clamp(abs(pos - 0.5) * 2.0, 0.0, 1.0)

        # Momentum persistence: share of up / down closes in the window
        up = down = 0
        if i >= MOM_LEN - 1:
            for j in range(max(1, i - MOM_LEN + 1), i + 1):
                dlt = bars[j].close - bars[j - 1].close
                if dlt > 0:
                    up += 1
                elif dlt < 0:
                    down += 1
        win = close - bars[i - MOM_LEN].close if i >= MOM_LEN else NAN
        mom = up / MOM_LEN if win > 0 else (down / MOM_LEN if win < 0 else 0.0)

        w_sum = W_ER + W_VOL + W_STRUCT + W_MOM
        tqi = _clamp((er * W_ER + vol_bal * W_VOL + struct * W_STRUCT + mom * W_MOM) / w_sum,
                     0.0, 1.0)

        # Directional quality of the up and down side (used for character-flip)
        dir_sum = W_ER + W_STRUCT + W_MOM
        up_struct = _clamp(pos, 0.0, 1.0) * W_STRUCT + up / MOM_LEN * W_MOM
        down_struct = _clamp(1.0 - pos, 0.0, 1.0) * W_STRUCT + down / MOM_LEN * W_MOM
        net = close - bars[i - self.er_len].close if i >= self.er_len else NAN
        up_q = _clamp(((er if net > 0 else 0.0) * W_ER + up_struct) / dir_sum, 0.0, 1.0)
        down_q = _clamp(((er if net < 0 else 0.0) * W_ER + down_struct) / dir_sum, 0.0, 1.0)

        # Adaptive multipliers
        qdev = (1.0 - tqi) ** Q_CURVE
        tqi_mult = 1.0 - Q_STRENGTH + Q_STRENGTH * (TQI_MULT_FLOOR + TQI_MULT_RANGE * qdev)
        sym = self.base_mult * tqi_mult
        act_raw = sym * (1.0 - ASYM_STRENGTH * tqi * ASYM_TIGHTEN_MAX)
        pas_raw = sym * (1.0 + ASYM_STRENGTH * tqi * ASYM_WIDEN_MAX)
        if i == 0:
            act_m, pas_m = act_raw, pas_raw
        else:
            act_m = self.act[i - 1] * (1 - MULT_SMOOTH) + act_raw * MULT_SMOOTH
            pas_m = self.pas[i - 1] * (1 - MULT_SMOOTH) + pas_raw * MULT_SMOOTH
        self.act.append(act_m)
        self.pas.append(pas_m)

        # Adaptive SuperTrend with ratchet
        prev = self.trend[i - 1] if i >= 1 else 1
        lower_mult = act_m if prev == 1 else pas_m
        upper_mult = pas_m if prev == 1 else act_m
        lower_w = lower_mult * atr
        upper_w = upper_mult * atr
        lower_raw = close - lower_w
        upper_raw = close + upper_w
        lower_live = i >= 2 and self.trend[i - 1] == 1 and self.trend[i - 2] == 1
        upper_live = i >= 2 and self.trend[i - 1] == -1 and self.trend[i - 2] == -1
        if i >= 1:
            pclose = bars[i - 1].close
            pl_core, pu_core = self.lower_core[i - 1], self.upper_core[i - 1]
            pl_band, pu_band = self.lower_band[i - 1], self.upper_band[i - 1]
            lower_hold = (not _nan(pl_core)) and (not _nan(pl_band)) \
                and pclose > pl_band and lower_raw <= pl_core
            upper_hold = (not _nan(pu_core)) and (not _nan(pu_band)) \
                and pclose < pu_band and upper_raw >= pu_core
        else:
            pl_core = pu_core = NAN
            lower_hold = upper_hold = False
        lower_core = pl_core if lower_hold else lower_raw
        upper_core = pu_core if upper_hold else upper_raw
        lower_aw = self.lower_aw[i - 1] if (lower_hold and lower_live) else lower_w
        upper_aw = self.upper_aw[i - 1] if (upper_hold and upper_live) else upper_w
        lower_relax = RATCHET_RELAX * max(0.0, _nz(lower_w - lower_aw)) if lower_live else 0.0
        upper_relax = RATCHET_RELAX * max(0.0, _nz(upper_w - upper_aw)) if upper_live else 0.0
        lower_band = _pmax(lower_raw, lower_core - lower_relax)
        upper_band = _pmin(upper_raw, upper_core + upper_relax)
        self.lower_core.append(lower_core)
        self.upper_core.append(upper_core)
        self.lower_aw.append(lower_aw)
        self.upper_aw.append(upper_aw)
        self.lower_band.append(lower_band)
        self.upper_band.append(upper_band)

        price_up = prev == -1 and i >= 1 and close > self.upper_band[i - 1]
        price_down = prev == 1 and i >= 1 and close < self.lower_band[i - 1]

        age = i - self.trend_start
        trend_side = up_q if prev == 1 else down_q
        counter_side = down_q if prev == 1 else up_q
        base_ok = age >= CHAR_MIN_AGE and counter_side > CHAR_HIGH and trend_side < CHAR_LOW
        char_down = base_ok and prev == 1 and i >= CHAR_MIN_AGE \
            and close < bars[i - CHAR_MIN_AGE].close
        char_up = base_ok and prev == -1 and i >= CHAR_MIN_AGE \
            and close > bars[i - CHAR_MIN_AGE].close

        if price_up or char_up:
            trend = 1
        elif price_down or char_down:
            trend = -1
        else:
            trend = prev
        self.trend.append(trend)
        if trend != prev:
            self.trend_start = i
            self.reentries = 0
        flip_up = trend == 1 and prev == -1
        flip_down = trend == -1 and prev == 1

        # Pivots: a bar is a pivot once PIVOT_LEN bars after it have formed
        c_idx = i - PIVOT_LEN
        if c_idx - PIVOT_LEN >= 0:
            window = bars[c_idx - PIVOT_LEN:i + 1]
            center = bars[c_idx]
            if center.high >= max(x.high for x in window):
                self.last_ph = (center.high, c_idx)
            if center.low <= min(x.low for x in window):
                self.last_pl = (center.low, c_idx)
        valid_low = (self.last_pl is not None and i - self.last_pl[1] <= PIVOT_MAX_AGE
                     and self.last_pl[0] < close)
        valid_high = (self.last_ph is not None and i - self.last_ph[1] <= PIVOT_MAX_AGE
                      and self.last_ph[0] > close)

        warmed = i >= self.warm and not _nan(base) and atr > 0 and base > 0

        # 1) Manage the open trade on this bar (its own stop/targets/flip/timeout)
        closed_now = self._settle(i, b, trend, events)

        # 2) New entries: flip signal, or trend re-entry
        flip_any = flip_up or flip_down
        re_ready = (ALLOW_REENTRY and warmed and self.trade is None and not closed_now
                    and not flip_any and self.last_exit_bar is not None
                    and self.last_exit_bar > self.trend_start
                    and i - self.last_exit_bar >= REENTRY_COOLDOWN
                    and self.reentries < MAX_REENTRIES)
        if i >= REENTRY_LEN:
            prior = bars[i - REENTRY_LEN:i]
            re_high = max(x.high for x in prior)
            re_low = min(x.low for x in prior)
        else:
            re_high = re_low = NAN
        re_buy = re_ready and trend == 1 and close > re_high
        re_sell = re_ready and trend == -1 and close < re_low

        direction = 0
        if (flip_up and warmed) or re_buy:
            direction = 1
        elif (flip_down and warmed) or re_sell:
            direction = -1
        if direction and self.trade is None:
            is_re = re_buy or re_sell
            levels = self._levels(i, direction, valid_low, valid_high)
            if levels is not None:
                entry, stop, tps = levels
                self.trade = Trade(b.time, direction, entry, stop, tps, i, is_re)
                if is_re:
                    self.reentries += 1
                events.append({"kind": "entry", "id": b.time, "bar_time": b.time,
                               "direction": direction, "entry": entry, "sl": stop,
                               "tp": tps, "reentry": is_re})
        return events
    
