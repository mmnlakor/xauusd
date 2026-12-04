"""Main loop: closed chart bars -> strategy engine -> MT5 orders -> Telegram."""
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
PREFIX = "SC"  # order comment: SC<signal bar time>


def signal_id(comment):
    if comment.startswith(PREFIX) and comment[len(PREFIX):].isdigit():
        return int(comment[len(PREFIX):])
    return None


def side(direction):
    return "BUY" if direction == 1 else "SELL"


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M")


class Market:
    """One traded pair: its broker view, lot size and strategy engine."""

    def __init__(self, cfg, mt5, symbol, lot):
        self.cfg = copy.copy(cfg)
        self.cfg.symbol, self.cfg.lot = symbol, lot
        self.symbol, self.lot = symbol, lot
        self.broker = Broker(mt5, self.cfg)
        self.engine = None


class Bot:
    def __init__(self, cfg, broker, tg):
        self.cfg, self.broker, self.tg = cfg, broker, tg
        self.bar_sec, self.htf_sec = TIMEFRAMES[cfg.timeframe]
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

    def orders(self):
        return [o for mk in self.markets for o in mk.broker.orders()]

    def deals(self, since, until):
        found = [d for mk in self.markets for d in mk.broker.deals(since, until)]
        return sorted(found, key=lambda d: (d.time, d.ticket))

    def prepare(self):
        """After login: check every pair and warn about trades left on removed pairs."""
        for mk in self.markets:
            mk.broker.prepare()
        left = self.broker.unmanaged([mk.symbol for mk in self.markets])
        if left:
            self.tg.send("⚠️ Not managed because the pair is no longer listed:\n"
                         + "\n".join(f"{x.symbol} #{x.ticket}" for x in left))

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

    # ---------------- market data ----------------
    def rebuild(self, mk):
        """Replay history through the engine. Never places orders by itself."""
        bars = mk.broker.bars(1, self.cfg.history_bars)
        if len(bars) < 500:
            raise BrokerError(f"Only {len(bars)} {self.cfg.timeframe} bars available; waiting for history")
        engine = Engine(mk.broker.symbol().trade_tick_size, self.htf_sec)
        for b in bars:
            engine.process(b)
        mk.engine = engine
        log.info("%s: replayed %d bars up to %s", mk.symbol, len(bars), stamp(bars[-1].time))

    def update_bars(self, mk):
        """Feed new closed bars. Returns True if the engine changed."""
        if mk.engine is None:
            self.rebuild(mk)
            return True
        recent = mk.broker.bars(1, 50)
        last = mk.engine.bars[-1].time
        new = [b for b in recent if b.time > last]
        if not new:
            return False
        if recent[0].time > last or len(mk.engine.bars) > self.cfg.history_bars + 2000:
            self.rebuild(mk)
        else:
            for b in new:
                mk.engine.process(b)
        return True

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
                         f"Orders placed: {self.state['orders']}\n"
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
    def close_reversed(self, mk):
        """Close positions / cancel orders opposed by a newer accepted signal."""
        sig = mk.engine.last_signal
        if sig is None:
            return
        m = mk.broker.mt5
        for p in mk.broker.positions():
            sid = signal_id(p.comment)
            opened = sid if sid is not None else p.time - self.bar_sec
            direction = 1 if p.type == m.POSITION_TYPE_BUY else -1
            if direction != sig.direction and sig.id > opened:
                mk.broker.close(p)
                self.tg.broadcast(f"🔄 {mk.symbol} opposite signal: closed {side(direction)} #{p.ticket}")

    def cancel_stale(self, mk):
        live = mk.engine.live_ids()
        for o in mk.broker.orders():
            reason = None
            if self.state["paused"]:
                reason = "bot paused"
            elif self.state["loss_hit"]:
                reason = "daily loss limit"
            elif signal_id(o.comment) not in live:
                reason = "no longer valid (expired, TP1 reached first, or replaced)"
            if reason:
                mk.broker.cancel(o)
                self.tg.broadcast(f"⚪ {mk.symbol} pending order #{o.ticket} cancelled: {reason}")

    def break_even(self, mk):
        """After a closed bar touches TP1, move the stop to the entry price.
        Levels are derived from the broker position: TP = entry+3R, SL = entry-R."""
        m = mk.broker.mt5
        for p in mk.broker.positions():
            d = 1 if p.type == m.POSITION_TYPE_BUY else -1
            if not p.sl or not p.tp or d * (p.price_open - p.sl) <= 1e-9:
                continue  # already at break-even or levels removed manually
            tp1 = p.sl + (p.tp - p.sl) / 2  # SL + 2R = planned entry + 1R
            tr = mk.engine.trade
            if tr is not None and tr.id == signal_id(p.comment):
                entry_bar = mk.engine.bars[tr.bar].time
            else:
                entry_bar = p.time // self.bar_sec * self.bar_sec
            hit = any(b.time > entry_bar and (b.high >= tp1 if d == 1 else b.low <= tp1)
                      for b in mk.engine.bars[-1000:])
            if not hit:
                continue
            tick = mk.broker.tick()
            now_price = tick.bid if d == 1 else tick.ask
            if d * (now_price - p.price_open) <= 0:
                mk.broker.close(p)
                self.tg.broadcast(f"🛡️ {mk.symbol} TP1 was reached and price is back at entry: closed #{p.ticket}")
                continue
            info = mk.broker.symbol()
            if abs(now_price - p.price_open) <= info.trade_stops_level * info.point:
                continue  # too close for the broker; retried on the next loop
            mk.broker.set_stop(p, p.price_open)
            self.tg.broadcast(f"🛡️ {mk.symbol} TP1 reached: stop moved to break-even {p.price_open} (#{p.ticket})")

    def new_order(self, mk):
        sig = mk.engine.last_signal
        if sig is None or sig.id != mk.engine.bars[-1].time:
            return  # only a signal from the latest closed bar
        if sig.id <= self.state["signals"].get(mk.symbol, 0):
            return
        tick = mk.broker.tick()
        forming = mk.broker.bars(0, 1)[-1].time
        delay = tick.time - forming
        if forming <= sig.id or delay < -60:
            return  # market data not ready yet; retry
        comment = f"{PREFIX}{sig.id}"
        buy = mk.broker.mt5.POSITION_TYPE_BUY
        if any((1 if p.type == buy else -1) != sig.direction for p in mk.broker.positions()):
            return  # opposite trade must be closed first; retry
        if any(signal_id(o.comment) not in mk.engine.live_ids() for o in mk.broker.orders()):
            return  # outdated pending order must be cancelled first; retry
        skip = None
        if delay > self.cfg.max_signal_delay:
            skip = "signal is too old (bot started late or market was closed)"
        elif self.state["paused"]:
            skip = "bot is paused"
        elif self.state["loss_hit"]:
            skip = "daily loss limit"
        elif self.state["orders"] >= self.cfg.max_orders_day:
            skip = "daily order limit"
        elif len(self.positions()) + len(self.orders()) >= self.cfg.max_open:
            skip = "max open trades/orders"
        elif any((1 if p.type == mk.broker.mt5.POSITION_TYPE_BUY else -1) == sig.direction
                 for p in mk.broker.positions()):
            skip = "a trade in this direction is already open"
        elif mk.broker.orders():
            skip = "a pending order already exists"
        elif mk.broker.comment_used(comment, sig.id - 2 * DAY, tick.time + DAY):
            skip = "already sent"
        # mark first: an uncertain send must never be repeated
        self.state["signals"][mk.symbol] = sig.id
        self._save()
        if skip:
            self.tg.send(f"ℹ️ {mk.symbol} {side(sig.direction)} signal not traded: {skip}")
            return
        try:
            kind = mk.broker.place(sig.direction, sig.entry, sig.sl, sig.tp3,
                                     comment, sig.market)
        except BrokerError as e:
            self.tg.send(f"⚠️ {mk.symbol} {side(sig.direction)} order not placed: {e}")
            return
        self.state["orders"] += 1
        self._save()
        self.tg.broadcast(f"{'✅ Market order sent' if kind == 'market' else '🕓 Limit order placed'}: "
                     f"{side(sig.direction)} {mk.lot} {mk.symbol}\n"
                     f"Entry: {sig.entry}\nSL: {sig.sl}\nTP1: {sig.tp1}\nTP3 (final): {sig.tp3}")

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
                self.tg.broadcast(f"🟢 Trade OPENED: {side(1 if d.type == m.DEAL_TYPE_BUY else -1)} "
                             f"{d.volume} {d.symbol} @ {d.price} (#{d.position_id})")
            else:
                why = {m.DEAL_REASON_SL: "stop loss", m.DEAL_REASON_TP: "take profit"}.get(
                    d.reason, "closed")
                net = d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
                self.tg.broadcast(f"🏁 Trade CLOSED ({why}): {d.volume} {d.symbol} @ {d.price}\n"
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
            self.tg.send("⏸ Paused. Pending orders will be cancelled; open trades keep SL/TP.", chat)
        elif cmd == "/resume":
            self.state["paused"] = False
            self._save()
            self.tg.send("▶️ Resumed.", chat)
        elif cmd == "/closeall":
            self.state["paused"] = True
            self._save()
            failed = []
            for mk in self.markets:
                try:
                    for fn, items in ((mk.broker.cancel, mk.broker.orders()),
                                      (mk.broker.close, mk.broker.positions())):
                        for item in items:
                            try:
                                fn(item)
                            except BrokerError as e:
                                failed.append(f"{mk.symbol} #{item.ticket}: {e}")
                except BrokerError as e:
                    failed.append(f"{mk.symbol}: {e}")
            self.tg.send("⚠️ Close all, failures:\n" + "\n".join(failed) if failed else
                         "🧹 All bot orders and positions closed. Bot paused; send /resume.",
                         chat)
        elif cmd == "/status":
            acc = self.broker.account()
            lines = [f"{'PAUSED' if self.state['paused'] else 'RUNNING'} · {self.cfg.timeframe}",
                     f"Balance {acc.balance:.2f} · Equity {acc.equity:.2f} {acc.currency}",
                     f"Orders today: {self.state['orders']}/{self.cfg.max_orders_day}",
                     f"Daily loss limit hit: {'yes' if self.state['loss_hit'] else 'no'}"]
            for mk in self.markets:
                last = (f"last closed bar {stamp(mk.engine.bars[-1].time)} (server time)"
                        if mk.engine else "waiting for data")
                lines.append(f"{mk.symbol} {mk.lot} lot: {last}")
            lines += [f"{p.symbol} position #{p.ticket} @ {p.price_open} SL {p.sl} TP {p.tp} "
                      f"P/L {p.profit:.2f}" for p in self.positions()]
            lines += [f"{o.symbol} pending #{o.ticket} @ {o.price_open} SL {o.sl} TP {o.tp}"
                      for o in self.orders()]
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
                self.update_bars(mk)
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
            for action in (self.close_reversed, self.cancel_stale, self.break_even,
                           self.new_order):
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
    import MetaTrader5 as mt5

    tg = Telegram(cfg.tg_token, cfg.tg_chat, cfg.tg_viewers, cfg.tg_groups)
    broker = Broker(mt5, cfg)
    bot = Bot(cfg, broker, tg)
    connected, failures = False, 0
    while True:
        try:
            if not connected:
                broker.connect()
                bot.prepare()
                bot.reset()
                connected = True
                tg.send(f"🤖 Bot connected: {cfg.timeframe}\n"
                        + ", ".join(f"{s} lot {v}" for s, v in cfg.symbols)
                        + (" (PAUSED)" if bot.state["paused"] else ""))
            bot.step()
            failures = 0
        except SystemExit as e:
            tg.send(f"⛔ Bot stopped: {e}")
            raise
        except Exception as e:
            log.exception("Loop error")
            bot.error(str(e) or type(e).__name__)
            failures += 1
            if failures >= 5:
                connected, failures = False, 0
                mt5.shutdown()
                time.sleep(30)
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    main()
        
