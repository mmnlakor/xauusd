"""Settings, read from environment (Railway) variables."""
import os
from dataclasses import dataclass


def _get(name, default=None, required=False):
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if required:
        raise SystemExit(f"Missing required variable: {name}")
    return default


def _bool(name, default=False):
    return _get(name, "true" if default else "false").lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    login: int
    password: str
    server: str
    server_address: str
    tg_token: str
    tg_chat: str
    tg_viewers: list
    tg_groups: list
    symbol: str
    lot: float
    magic: int
    max_open: int
    max_orders_day: int
    daily_loss_pct: float
    max_signal_delay: int
    deviation: int
    allow_live: bool
    poll_seconds: int
    history_bars: int
    state_file: str
    terminal_path: str


def _ids(name):
    """Comma-separated Telegram IDs."""
    ids = [x.strip() for x in _get(name, "").split(",") if x.strip()]
    for x in ids:
        if not x.lstrip("-").isdigit():
            raise SystemExit(f"{name} must be numbers separated by commas, got: {x}")
    return ids


def load():
    login = _get("MT5_LOGIN", required=True)
    if not login.isdigit():
        raise SystemExit("MT5_LOGIN must contain digits only")
    return Config(
        login=int(login),
        password=_get("MT5_PASSWORD", required=True),
        server=_get("MT5_SERVER", "Headway-Demo"),
        server_address=_get("MT5_SERVER_ADDRESS", "mt5.demo.trade-hw.online"),
        tg_token=_get("TELEGRAM_BOT_TOKEN", required=True),
        tg_chat=_get("TELEGRAM_CHAT_ID", required=True),
        tg_viewers=_ids("TELEGRAM_VIEWER_IDS"),
        tg_groups=_ids("TELEGRAM_GROUP_IDS"),
        symbol=_get("SYMBOL", "XAUUSD"),
        lot=float(_get("LOT_SIZE", "0.01")),
        magic=int(_get("MAGIC", "7712025")),
        max_open=int(_get("MAX_OPEN", "3")),
        max_orders_day=int(_get("MAX_ORDERS_PER_DAY", "10")),
        daily_loss_pct=float(_get("DAILY_LOSS_PCT", "3")),
        max_signal_delay=int(_get("MAX_SIGNAL_DELAY_SEC", "600")),
        deviation=int(_get("DEVIATION_POINTS", "50")),
        allow_live=_bool("ALLOW_LIVE"),
        poll_seconds=int(_get("POLL_SECONDS", "5")),
        history_bars=int(_get("HISTORY_BARS", "5000")),
        state_file=_get("STATE_FILE", r"Z:\data\state.json"),
        terminal_path=_get("MT5_TERMINAL_PATH",
                           r"C:\Program Files\MetaTrader 5\terminal64.exe"),
    )
    
