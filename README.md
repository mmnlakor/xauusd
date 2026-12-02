# XAUUSD H1 bot: HTF Sweep CISD (MT5 + Wine + Railway + Telegram)

**Status:** the strategy and order logic were tested against a simulated MT5.
The Docker/Wine build, a real Headway login and Telegram have NOT been tested.
Use a demo account.

## 1. Telegram
1. In Telegram open @BotFather, send /newbot, copy the token.
2. Send any message to your new bot.
3. Open https://api.telegram.org/bot<TOKEN>/getUpdates and copy "chat":{"id":...}.

## 2. GitHub
Unzip, then upload the CONTENTS of the folder to a **private** repository
(Dockerfile must be at the top level; keep the app folder).
.gitignore, .gitattributes and .env.example are hidden files and optional to upload.

## 3. Railway
1. New Project > Deploy from GitHub repo.
2. Variables: add everything listed below.
3. Add a Volume to the service with mount path /data (keeps pause state and alert history).
4. Keep exactly 1 replica, and do not enable app sleeping. No public domain is needed.

| Variable | Value |
|---|---|
| MT5_LOGIN | account number |
| MT5_PASSWORD | trading (master) password |
| MT5_SERVER | Headway-Demo |
| MT5_SERVER_ADDRESS | mt5.demo.trade-hw.online |
| TELEGRAM_BOT_TOKEN | from BotFather |
| TELEGRAM_CHAT_ID | your chat id |
| SYMBOL | XAUUSD (exactly as in Market Watch) |
| LOT_SIZE | 0.01 |

Optional: MAX_OPEN=3, MAX_ORDERS_PER_DAY=10, DAILY_LOSS_PCT=3, ALLOW_LIVE=false,
MAX_SIGNAL_DELAY_SEC=600, MT5_SETUP_URL (Headway's own MT5 installer link).

## 4. Check it works
Success = Telegram message "Bot connected". Then send /status.

| Log / message | What to do |
|---|---|
| MT5 login failed | Check login/password/server. Set MT5_SETUP_URL to Headway's MT5 installer. |
| MT5 installation failed | Same: set MT5_SETUP_URL, redeploy. |
| Symbol not found | Copy a name from the list in the message into SYMBOL. |
| Algo trading is disabled | Send the deploy log for a fix. |
| Build fails | Send the build log for a fix. |

## Commands
/status, /pause (also cancels pending orders), /resume, /closeall (closes and pauses).

## Strategy (indicator v1.7.1 defaults)
- H1 chart, Daily higher timeframe. Acts only on closed candles.
- Sweep of previous / untaken (10 days) daily high or low, then a displacement
  close through a pivot (3) breaker.
- Limit entry at the breaker candle close (market if already through it).
- SL at sweep extreme; risk must be 0.25-3 ATR(14). Final TP = 3R.
- Stop to entry after an H1 candle that touched TP1 (1R) closes.
- Pending order cancelled after 60 bars, if TP1 comes first, or on opposite signal.
- Opposite signal closes the open trade.

## Known differences from TradingView
- Broker data, server time (daily candle boundaries) and spread differ.
- Real limit orders fill on bid/ask; the indicator uses chart prices.
- Pending-order cancellation and break-even need the bot to be running.
  SL and final TP sit on the broker's server.
- Signals older than 10 minutes (restart, outage) are not traded.
- After a restart the strategy state is rebuilt from the last 5000 H1 bars.
- Equal highs/lows in pivot detection may in rare cases differ from Pine.
