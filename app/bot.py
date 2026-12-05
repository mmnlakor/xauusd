"""Main loop: closed chart bars -> strategy engine -> MT5 orders -> Telegram.

Every signal opens PARTS market positions on the pair with the same stop loss
and take profits at 1R, 2R and 3R. Position comments: SC<signal bar time>-<part>.
When part 1 closes at TP1, the stops of the other parts move to their entry."""
import copy
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone

# The embedded Windows Python does not add the script's folder to the import path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
from broker import Broker, BrokerError
from strategy import DAY, TIMEFRAMES, Engine
from telegram import Telegram

log = logging.getLogger("bot")
PREFIX = "SC"
PARTS = (1, 2, 3)
TP_NAMES = ("TP1 (1R)", "TP2 (2R)", "TP3 (3R)")


def part_comment(sid, part):
    return f"{PREFIX}{sid}-{part}"


def parse_comment(comment):
    """'SC<signal time>-<part>' -> (signal time, part). None for anything else
    (for example positions opened by the old version)."""
    if not comment.startswith(PREFIX):
        return None
    left, sep, right = comment[len(PREFIX):].partition("-")
    if sep and left.isdigit() and right.isdigit() and int(right) in PARTS:
        return int(left), int(right)
    return None


def side(direction):
    return "BUY" if direction == 1 else "SELL"


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M")


class Market:
    """One traded pair: its broker view, lot per position and strategy engine."""

    def __init__(self, cfg, mt5, symbol, lot):
        self.cfg = copy.copy(cfg)
        self.cfg.symbol, self.cfg.lot = symbol, lot
        self.symbol, self.lot = symbol, lot
        self.broker = Broker(mt5, self.cfg)
        self.engine = None
        self.last_time = 0          # newest closed bar the engine has processed
        self.pending_exits = {}     # signal id -> reason; every part must close
        self.pending_entry = None   # newest entry event, waiting to be sent


class Bot:
    def __init__(self, cfg, broker, tg):
        self.cfg, self.broker, self.tg = cfg, broker, tg
        self.bar_sec = TIMEFRAMES[cfg.timeframe]
        self.markets = [Market(cfg, broker.mt5, s, lot) for s, lot in cfg.symbols]
        self.state = {"paused": False, "day": 0, "orders": 0, "loss_hit": False,
                      "seen": None, "signals": {}}
        self._last_errors = {}
        self._load()
        old = self.state.pop("last_signal", None)  # state saved by the one-pair version
        if old:
            self.state["signals"].setdefault(cfg.symbols[0][0], old)

    def reset(self):
        for mk in self.markets:
            mk.engine = None

    def positions(self):
        return [p for mk in self.markets for p in mk.broker.positions()]

    def groups(self, mk):
        """Open positions of one pair: ({signal id: {part: position}}, legacy positions)."""
        found, legacy = {}, []
        for p in mk.broker.positions():
            parsed = parse_comment(p.comment)
            if parsed is None:
                legacy.append(p)
            else:
                found.setdefault(parsed[0], {})[parsed[1]] = p
        return found, legacy

    def open_signals(self):
        return sum(len(self.groups(mk)[0]) for mk in self.markets)

    def deals(self, since, until):
        found = [d for mk in self.markets for d in mk.broker.deals(since, until)]
        return sorted(found, key=lambda d: (d.time, d.ticket))

    def prepare(self):
        """After login: check every pair and warn about trades the bot does not manage."""
        for mk in self.markets:
            mk.broker.prepare()
        left = self.broker.unmanaged([mk.symbol for mk in self.markets])
        if left:
            self.tg.send("⚠️ Not managed because the pair is no longer listed:\n"
                         + "\n".join(f"{x.symbol} #{x.ticket}" for x in left))
        legacy = [p for mk in self.markets for p in self.groups(mk)[1]]
        if legacy:
            self.tg.send("⚠️ Not managed (opened by the old version, no part numbers):\n"
                         + "\n".join(f"{x.symbol} #{x.ticket}" for x in legacy))

    # ---------------- persistence ----------------
    def _load(self):
        try:
            with open(self.cfg.state_file, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("Could not read state, starting paused: %s", e)
            self.state["paused"] = True

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file) or ".", exist_ok=True)
            tmp = self.cfg.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.cfg.state_file)
        except OSError as e:
            log.error("Could not save state: %s", e)

    def _mark(self, mk, sid):
        self.state["signals"][mk.symbol] = sid
        self._save()

    # ---------------- market data ----------------
    def rebuild(self, mk):
        """Replay history through the engine. Returns the events of the replay.
        Never places orders by itself; the caller decides what is still current."""
        bars = mk.broker.bars(1, self.cfg.history_bars)
        if len(bars) < 500:
            raise BrokerError(f"Only {len(bars)} {self.cfg.timeframe} bars available; waiting for history")
        engine = Engine(mk.broker.symbol().trade_tick_size, self.bar_sec)
        events = []
        for b in bars:
            events += engine.process(b)
        mk.engine = engine
        mk.last_time = bars[-1].time
        log.info("%s: replayed %d bars up to %s", mk.symbol, len(bars), stamp(bars[-1].time))
        return events

    def update_bars(self, mk):
        """Feed newly closed bars to the engine. Returns the engine events."""
        if mk.engine is None:
            return self.rebuild(mk)
        recent = mk.broker.bars(1, 50)
        new = [b for b in recent if b.time > mk.last_time]
        if not new:
            return []
        if recent[0].time > mk.last_time:  # bars missing from history: replay everything
            return self.rebuild(mk)
        events = []
        for b in new:
            events += mk.engine.process(b)
        mk.last_time = new[-1].time
        return events

    def queue(self, mk, events):
        """Keep exits until every part is closed, and the newest entry until it is
        sent or becomes stale. Older events are history and are never acted on."""
        for e in events:
            if e["kind"] == "exit":
                mk.pending_exits[e["id"]] = e["reason"]
            elif e["kind"] == "entry" and e["bar_time"] == mk.last_time:
                mk.pending_entry = e

    # ---------------- risk ----------------
    def roll_day(self, now):
        day = now // DAY
        if day == self.state["day"]:
            return
        old = self.state["day"]
        if old:
            deals = self.deals(old * DAY - 30 * DAY, now + DAY)
            today = [d for d in deals if old * DAY <= d.time < (old + 1) * DAY]
            closed = [d for d in today if d.entry != self.broker.mt5.DEAL_ENTRY_IN]
            pnl = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in today)
            self.tg.broadcast(f"📊 Daily summary {stamp(old * DAY)[:10]}\n"
                              f"Positions opened: {self.state['orders']}\n"
                              f"Closing deals: {len(closed)}\nRealised P/L: {pnl:.2f}",
                              owner_extra=f"\nBalance: {self.broker.account().balance:.2f}")
        self.state.update(day=day, orders=0, loss_hit=False)
        self._save()

    def check_daily_loss(self, now):
        if self.state["loss_hit"]:
            return
        start = now // DAY * DAY
        deals = self.deals(start - 30 * DAY, now + DAY)
        realised = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
                       for d in deals if d.time >= start)
        floating = sum(p.profit + p.swap for p in self.positions())
        base = self.broker.account().balance - realised
        if base > 0 and realised + floating <= -base * self.cfg.daily_loss_pct / 100:
            self.state["loss_hit"] = True
            self._save()
            self.tg.send(f"⛔ Daily loss limit reached ({realised + floating:.2f}). "
                         "No new orders today. Open positions keep their SL/TP.")

    # ---------------- order logic ----------------
    def close_signal(self, mk, sid, reason):
        items = self.groups(mk)[0].get(sid, {})
        for p in items.values():
            mk.broker.close(p)
        if items:
            self.tg.broadcast(f"🔄 {mk.symbol} {reason}: closed {len(items)} position(s) "
                              f"of signal {stamp(sid)}")

    def close_pending(self, mk):
        """Close every part of a signal whose engine trade has ended (flip or timeout)."""
        if not mk.pending_exits:
            return
        found = self.groups(mk)[0]
        for sid, reason in list(mk.pending_exits.items()):
            if sid in found:
                self.close_signal(mk, sid, f"signal ended ({reason})")
            del mk.pending_exits[sid]

    def break_even(self, mk):
        """Part 1 is gone (its TP1 filled): move the stop of the other parts to entry."""
        m = mk.broker.mt5
        found = self.groups(mk)[0]
        for sid, parts in found.items():
            if 1 in parts:
                continue
            for part, p in sorted(parts.items()):
                d = 1 if p.type == m.POSITION_TYPE_BUY else -1
                if p.sl and d * (p.sl - p.price_open) >= 0:
                    continue  # already at break-even or better
                tick = mk.broker.tick()
                now_price = tick.bid if d == 1 else tick.ask
                if d * (now_price - p.price_open) <= 0:
                    mk.broker.close(p)
                    self.tg.broadcast(f"🛡️ {mk.symbol} TP1 reached and price is back at entry: "
                                      f"closed part {part} (#{p.ticket})")
                    continue
                info = mk.broker.symbol()
                if abs(now_price - p.price_open) <= info.trade_stops_level * info.point:
                    continue  # too close for the broker; retried on the next loop
                mk.broker.set_stop(p, p.price_open)
                self.tg.broadcast(f"🛡️ {mk.symbol} TP1 reached: part {part} stop moved to "
                                  f"entry {p.price_open} (#{p.ticket})")

    def new_order(self, mk):
        sig = mk.pending_entry
        if sig is None:
            return
        sid, direction = sig["id"], sig["direction"]
        if sid <= self.state["signals"].get(mk.symbol, 0):
            mk.pending_entry = None
            return
        if sig["bar_time"] != mk.last_time:
            mk.pending_entry = None
            self._mark(mk, sid)
            self.tg.send(f"ℹ️ {mk.symbol} {side(direction)} signal not traded: a newer bar has closed")
            return
        tick = mk.broker.tick()
        forming = mk.broker.bars(0, 1)[-1].time
        delay = tick.time - forming
        if forming <= sid or delay < -60:
            return  # market data not ready yet; retry
        if self.groups(mk)[0]:
            return  # the previous trade is still closing; retry while the signal is current
        skip = None
        if delay > self.cfg.max_signal_delay:
            skip = "signal is too old (bot started late or market was closed)"
        elif self.state["paused"]:
            skip = "bot is paused"
        elif self.state["loss_hit"]:
            skip = "daily loss limit"
        elif self.state["orders"] + len(PARTS) > self.cfg.max_orders_day:
            skip = "daily position limit (each signal uses 3 positions)"
        elif self.open_signals() >= self.cfg.max_open:
            skip = "max open trades"
        elif mk.broker.comment_used(part_comment(sid, 1), sid - 2 * DAY, tick.time + DAY):
            skip = "already sent"
        # mark first: an uncertain send must never be repeated
        mk.pending_entry = None
        self._mark(mk, sid)
        if skip:
            self.tg.send(f"ℹ️ {mk.symbol} {side(direction)} signal not traded: {skip}")
            return
        placed, error = 0, None
        for part in PARTS:
            try:
                mk.broker.place_market(direction, sig["sl"], sig["tp"][part - 1],
                                       part_comment(sid, part))
            except BrokerError as e:
                error = f"part {part}: {e}"
                break
            placed += 1
            self.state["orders"] += 1
            self._save()
        if error:
            # a signal needs all its parts, otherwise the break-even rule would misread it
            if placed:
                self.close_signal(mk, sid, "incomplete signal rolled back")
            self.tg.send(f"⚠️ {mk.symbol} {side(direction)} signal not placed ({error})")
            return
        self.tg.broadcast(f"✅ {side(direction)} {placed} positions x {mk.lot} lot {mk.symbol} "
                          f"(signal {stamp(sid)})\n"
                          f"Entry ~ {sig['entry']}  SL {sig['sl']}\n"
                          + "\n".join(f"{TP_NAMES[i]}: {tp}" for i, tp in enumerate(sig["tp"]))
                          + "\nAfter TP1 the other parts' stops move to entry.")

    # ---------------- trade alerts ----------------
    def report_deals(self, now):
        m = self.broker.mt5
        deals = self.deals(now - 30 * DAY, now + DAY)
        if self.state["seen"] is None:  # first ever start: do not replay history
            self.state["seen"] = [d.ticket for d in deals]
            self._save()
            return
        seen = set(self.state["seen"])
        fresh = [d for d in sorted(deals, key=lambda x: (x.time, x.ticket))
                 if d.ticket not in seen]
        for d in fresh:
            if d.entry == m.DEAL_ENTRY_IN:
                self.tg.broadcast(f"🟢 Position OPENED: {side(1 if d.type == m.DEAL_TYPE_BUY else -1)} "
                                  f"{d.volume} {d.symbol} @ {d.price} (#{d.position_id})")
            else:
                why = {m.DEAL_REASON_SL: "stop loss", m.DEAL_REASON_TP: "take profit"}.get(
                    d.reason, "closed")
                net = d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
                self.tg.broadcast(f"🏁 Position CLOSED ({why}): {d.volume} {d.symbol} @ {d.price}\n"
                                  f"P/L: {net:.2f}  (#{d.position_id})")
        if fresh:
            self.state["seen"] = [d.ticket for d in deals]
            self._save()

    # ---------------- commands ----------------
    def command(self, cmd, chat=None, owner=True):
        if not owner and cmd in ("/pause", "/resume", "/closeall"):
            self.tg.send("⛔ Only the owner can use that command.", chat)
        elif cmd == "/pause":
            self.state["paused"] = True
            self._save()
            self.tg.send("⏸ Paused. Open trades keep SL/TP; no new signals are traded.", chat)
        elif cmd == "/resume":
            self.state["paused"] = False
            self._save()
            self.tg.send("▶️ Resumed.", chat)
        elif cmd == "/closeall":
            self.state["paused"] = True
            self._save()
            failed = []
            for mk in self.markets:
                mk.pending_entry = None
                mk.pending_exits.clear()
                try:
                    items = [(mk.broker.cancel, o) for o in mk.broker.orders()]
                    items += [(mk.broker.close, p) for p in mk.broker.positions()]
                except BrokerError as e:
                    failed.append(f"{mk.symbol}: {e}")
                    continue
                for fn, item in items:
                    try:
                        fn(item)
                    except BrokerError as e:
                        failed.append(f"{mk.symbol} #{item.ticket}: {e}")
            self.tg.send("⚠️ Close all, failures:\n" + "\n".join(failed) if failed else
                         "🧹 All bot positions closed. Bot paused; send /resume.", chat)
        elif cmd == "/status":
            acc = self.broker.account()
            lines = [f"{'PAUSED' if self.state['paused'] else 'RUNNING'} · {self.cfg.timeframe}",
                     f"Balance {acc.balance:.2f} · Equity {acc.equity:.2f} {acc.currency}",
                     f"Positions opened today: {self.state['orders']}/{self.cfg.max_orders_day}",
                     f"Open signals: {self.open_signals()}/{self.cfg.max_open}",
                     f"Daily loss limit hit: {'yes' if self.state['loss_hit'] else 'no'}"]
            for mk in self.markets:
                last = (f"last closed bar {stamp(mk.engine.bars[-1].time)} (server time)"
                        if mk.engine else "waiting for data")
                lines.append(f"{mk.symbol} {mk.lot} lot per position: {last}")
                found, legacy = self.groups(mk)
                for sid in sorted(found):
                    parts = found[sid]
                    first = parts[min(parts)]
                    d = "BUY" if first.type == mk.broker.mt5.POSITION_TYPE_BUY else "SELL"
                    pnl = sum(p.profit for p in parts.values())
                    lines.append(f"{mk.symbol} {d} signal {stamp(sid)}: parts "
                                 f"{', '.join(str(x) for x in sorted(parts))} · SL {first.sl} · "
                                 f"P/L {pnl:.2f}")
                lines += [f"{p.symbol} #{p.ticket} from old version (not managed) P/L {p.profit:.2f}"
                          for p in legacy]
            self.tg.send("\n".join(lines), chat)
        else:
            self.tg.send("Commands: " + ("/status /pause /resume /closeall /id" if owner
                                         else "/status /help /id"), chat)

    # ---------------- loop ----------------
    def step(self):
        self.tg.flush()
        terminal = self.broker.check_alive()
        if not terminal.trade_allowed:
            raise BrokerError("Algo trading is disabled in the MT5 terminal")
        # a problem with one pair must not stop the others
        ready, times = [], []
        for mk in self.markets:
            try:
                self.queue(mk, self.update_bars(mk))
                times.append(mk.broker.tick().time)
                ready.append(mk)
            except BrokerError as e:
                self.error(f"{mk.symbol}: {e}")
        if not ready:
            raise BrokerError("No pair has market data")
        now = max(times)  # newest server time: some markets may be closed
        self.roll_day(now)
        for cmd, chat, owner in self.tg.commands():
            self.command(cmd, chat, owner)
        self.report_deals(now)
        self.check_daily_loss(now)
        # each action is isolated so one rejected request cannot block the others
        for mk in ready:
            for action in (self.close_pending, self.break_even, self.new_order):
                try:
                    action(mk)
                except BrokerError as e:
                    self.error(f"{mk.symbol} {action.__name__}: {e}")
        self.report_deals(now)

    def error(self, text):
        log.error(text)
        if time.time() - self._last_errors.get(text, 0) > 900:
            self._last_errors[text] = time.time()
            self.tg.send(f"⚠️ {text}")


def main():
    # Wine's console defaults to cp1252, which cannot print the emoji used in alerts.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
 
