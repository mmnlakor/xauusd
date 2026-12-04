"""Thin wrapper around the official MetaTrader5 package."""
import logging
import time

from strategy import Bar

log = logging.getLogger("broker")


class BrokerError(Exception):
    pass


class Broker:
    def __init__(self, mt5, cfg):
        self.mt5 = mt5
        self.cfg = cfg

    def _need(self, value, what):
        if value is None:
            raise BrokerError(f"{what} failed: {self.mt5.last_error()}")
        return value

    # ---------------- connection ----------------
    def connect(self):
        m, c = self.mt5, self.cfg
        errors = []
        for server in (c.server, c.server_address):
            if not server:
                continue
            if m.initialize(c.terminal_path, login=c.login, password=c.password,
                            server=server, timeout=120000, portable=True):
                break
            errors.append(f"{server}: {m.last_error()}")
            m.shutdown()
            time.sleep(5)
        else:
            raise BrokerError("MT5 login failed. " + "; ".join(errors))

        acc = self._need(m.account_info(), "account_info")
        if acc.login != c.login:
            raise BrokerError("Terminal is logged in to a different account")
        if acc.trade_mode != m.ACCOUNT_TRADE_MODE_DEMO and not c.allow_live:
            raise SystemExit("This is not a demo account. Set ALLOW_LIVE=true to trade it.")
        self.prepare()

    def prepare(self):
        """Make this pair available and check its lot size."""
        m, c = self.mt5, self.cfg
        if not m.symbol_select(c.symbol, True):
            names = [s.name for s in (m.symbols_get(group=f"*{c.symbol[:3]}*") or [])]
            raise BrokerError(f"Symbol {c.symbol} not found. Similar symbols: {names[:20]}")
        info = self.symbol()
        steps = c.lot / info.volume_step
        if c.lot < info.volume_min or c.lot > info.volume_max or abs(steps - round(steps)) > 1e-6:
            raise SystemExit(f"{c.symbol} lot {c.lot} invalid: min {info.volume_min}, "
                             f"max {info.volume_max}, step {info.volume_step}")

    def check_alive(self):
        t = self._need(self.mt5.terminal_info(), "terminal_info")
        if not t.connected:
            raise BrokerError("Terminal is not connected to the broker")
        return t

    # ---------------- data ----------------
    def account(self):
        return self._need(self.mt5.account_info(), "account_info")

    def symbol(self):
        return self._need(self.mt5.symbol_info(self.cfg.symbol), "symbol_info")

    def tick(self):
        tick = self._need(self.mt5.symbol_info_tick(self.cfg.symbol), "symbol_info_tick")
        if tick.bid <= 0 or tick.ask <= 0:
            raise BrokerError(f"No price yet for {self.cfg.symbol}")
        return tick

    def bars(self, start, count):
        rates = self._need(self.mt5.copy_rates_from_pos(
            self.cfg.symbol, getattr(self.mt5, "TIMEFRAME_" + self.cfg.timeframe),
            start, count), "copy_rates_from_pos")
        return [Bar(int(r["time"]), float(r["open"]), float(r["high"]),
                    float(r["low"]), float(r["close"])) for r in rates]

    def positions(self):
        res = self._need(self.mt5.positions_get(symbol=self.cfg.symbol), "positions_get")
        return [p for p in res if p.magic == self.cfg.magic]

    def orders(self):
        res = self._need(self.mt5.orders_get(symbol=self.cfg.symbol), "orders_get")
        return [o for o in res if o.magic == self.cfg.magic]

    def deals(self, since, until):
        """All deals belonging to positions that this bot opened."""
        res = self._need(self.mt5.history_deals_get(int(since), int(until)),
                         "history_deals_get")
        mine = {d.position_id for d in res
                if d.magic == self.cfg.magic and d.symbol == self.cfg.symbol}
        mine |= {p.identifier for p in self.positions()}
        return [d for d in res if d.position_id in mine]

    def comment_used(self, comment, since, until):
        if any(x.comment == comment for x in list(self.orders()) + list(self.positions())):
            return True
        res = self._need(self.mt5.history_orders_get(int(since), int(until)),
                         "history_orders_get")
        return any(o.comment == comment and o.magic == self.cfg.magic
                   and o.symbol == self.cfg.symbol for o in res)

    def unmanaged(self, symbols):
        """This bot's open positions and orders on pairs that are no longer listed."""
        items = list(self._need(self.mt5.positions_get(), "positions_get"))
        items += list(self._need(self.mt5.orders_get(), "orders_get"))
        return [x for x in items if x.magic == self.cfg.magic and x.symbol not in symbols]

    # ---------------- trading ----------------
    def _filling(self):
        mode = self.symbol().filling_mode
        if mode & 1:
            return self.mt5.ORDER_FILLING_FOK
        if mode & 2:
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, request):
        res = self._need(self.mt5.order_send(request), "order_send")
        ok = (self.mt5.TRADE_RETCODE_DONE, self.mt5.TRADE_RETCODE_PLACED,
              self.mt5.TRADE_RETCODE_DONE_PARTIAL)
        if res.retcode not in ok:
            raise BrokerError(f"Order rejected: {res.retcode} {res.comment}")
        return res

    def _price(self, value):
        return round(value, self.symbol().digits)

    def place(self, direction, entry, sl, tp, comment, market):
        """Place the signal. Uses a limit order when the price allows it,
        otherwise a market order. Returns 'market' or 'limit'."""
        m, info, tick = self.mt5, self.symbol(), self.tick()
        price = tick.ask if direction == 1 else tick.bid
        exit_price = tick.bid if direction == 1 else tick.ask
        if direction * (exit_price - sl) <= 0 or direction * (tp - price) <= 0:
            raise BrokerError("Price already beyond stop or target; signal skipped")
        # price at or through the entry: a limit would fill at once, so use market
        use_market = market or direction * (price - entry) <= 0
        request = {
            "symbol": self.cfg.symbol, "volume": self.cfg.lot,
            "sl": self._price(sl), "tp": self._price(tp),
            "magic": self.cfg.magic, "comment": comment,
            "type_time": m.ORDER_TIME_GTC,
        }
        if use_market:
            request.update(action=m.TRADE_ACTION_DEAL, price=price,
                           type=m.ORDER_TYPE_BUY if direction == 1 else m.ORDER_TYPE_SELL,
                           deviation=self.cfg.deviation, type_filling=self._filling())
        else:
            if abs(price - entry) < info.trade_stops_level * info.point:
                raise BrokerError("Entry too close to market for the broker; signal skipped")
            request.update(action=m.TRADE_ACTION_PENDING, price=self._price(entry),
                           type=m.ORDER_TYPE_BUY_LIMIT if direction == 1 else m.ORDER_TYPE_SELL_LIMIT,
                           type_filling=m.ORDER_FILLING_RETURN)
        self._send(request)
        return "market" if use_market else "limit"

    def cancel(self, order):
        self._send({"action": self.mt5.TRADE_ACTION_REMOVE, "order": order.ticket})

    def close(self, position):
        m, tick = self.mt5, self.tick()
        is_buy = position.type == m.POSITION_TYPE_BUY
        self._send({
            "action": m.TRADE_ACTION_DEAL, "symbol": position.symbol,
            "position": position.ticket, "volume": position.volume,
            "type": m.ORDER_TYPE_SELL if is_buy else m.ORDER_TYPE_BUY,
            "price": tick.bid if is_buy else tick.ask,
            "deviation": self.cfg.deviation, "magic": self.cfg.magic,
            "comment": "bot close", "type_time": m.ORDER_TIME_GTC,
            "type_filling": self._filling(),
        })

    def set_stop(self, position, sl):
        self._send({"action": self.mt5.TRADE_ACTION_SLTP, "symbol": position.symbol,
                    "position": position.ticket, "sl": self._price(sl), "tp": position.tp})
        
