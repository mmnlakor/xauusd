#!/bin/bash
# Starts a virtual display, installs MT5 if needed, then runs the bot under Wine.
set -euo pipefail

log() { echo "[start $(date -u +%H:%M:%S)] $*"; }

# Telegram message sent directly from the shell, so it works even if Wine does not.
notify() {
    log "$*"
    if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
        curl -fsS -m 15 -o /dev/null "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
            --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=$*" 2>/dev/null \
            || log "Telegram message failed: check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
    else
        log "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set"
    fi
}

notify "Step 1/5: container started"

: "${MT5_LOGIN:?Set MT5_LOGIN in Railway variables}"
: "${MT5_PASSWORD:?Set MT5_PASSWORD in Railway variables}"
export MT5_SERVER="${MT5_SERVER:-Headway-Demo}"

MT5_DIR="$WINEPREFIX/drive_c/Program Files/MetaTrader 5"
SETUP_URL="${MT5_SETUP_URL:-https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe}"

mkdir -p /data
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1024x768x16 -nolisten tcp >/tmp/xvfb.log 2>&1 &
XVFB_PID=$!
sleep 3
if ! kill -0 "$XVFB_PID" 2>/dev/null; then
    notify "Virtual display failed to start"
    cat /tmp/xvfb.log
    exit 1
fi

# Very high open-file limits are a known cause of programs hanging in containers.
log "System: kernel $(uname -r), user $(id -u), CPUs $(nproc), open-file limit $(ulimit -n)"
ulimit -n 4096 || log "Could not lower the open-file limit"
log "Open-file limit now $(ulimit -n)"
# Stop Wine from waiting on its optional .NET / browser component pop-ups.
export WINEDLLOVERRIDES="mscoree,mshtml="

notify "Step 2/5: testing Wine (up to 5 minutes)"
log "Version: $(timeout 30 wine --version 2>&1 || echo 'no answer')"
if ! WINEDEBUG=err+all timeout -k 10 300 wine cmd /c ver >/tmp/wine.log 2>&1; then
    notify "Wine test failed. Send the deploy log."
    log "--- Wine output (last 40 lines) ---"
    tail -n 40 /tmp/wine.log || true
    log "--- Processes (state and wait point) ---"
    ps -eo pid,stat,pcpu,time,wchan:32,args | cut -c1-160 || true
    wineserver -k || true
    sleep 600
    exit 1
fi
log "Wine works"

log "Checking Windows Python"
if ! timeout -k 10 120 wine 'C:\Python\python.exe' -c "import MetaTrader5, certifi; print('Python OK')"; then
    notify "Windows Python check failed. Send the deploy log."
    sleep 60
    exit 1
fi

if [ ! -f "$MT5_DIR/terminal64.exe" ]; then
    notify "Step 3/5: installing MetaTrader 5 (up to 10 minutes)"
    curl -fsSL -m 300 "$SETUP_URL" -o /tmp/mt5setup.exe || { notify "MT5 download failed"; sleep 60; exit 1; }
    wine /tmp/mt5setup.exe /auto &
    for n in $(seq 1 120); do
        [ -f "$MT5_DIR/terminal64.exe" ] && break
        if (( n % 12 == 0 )); then log "Still installing ($((n * 5)) seconds)"; fi
        sleep 5
    done
    if [ ! -f "$MT5_DIR/terminal64.exe" ]; then
        notify "MT5 installation failed. Set MT5_SETUP_URL to your broker's MT5 installer."
        sleep 60
        exit 1
    fi
    sleep 30
    wineserver -k || true
    sleep 3
else
    log "Step 3/5: MetaTrader 5 already installed"
fi

# Terminal start-up file: log in and allow algorithmic trading.
umask 077
printf '[Common]\r\nLogin=%s\r\nPassword=%s\r\nServer=%s\r\nNewsEnable=0\r\n[Experts]\r\nAllowLiveTrading=1\r\nEnabled=1\r\nAccount=0\r\nProfile=0\r\n' \
    "$MT5_LOGIN" "$MT5_PASSWORD" "$MT5_SERVER" > /tmp/start.ini

notify "Step 4/5: starting the MT5 terminal"
wine "$MT5_DIR/terminal64.exe" /portable '/config:Z:\tmp\start.ini' >/dev/null 2>&1 &
sleep 40
rm -f /tmp/start.ini

notify "Step 5/5: starting the bot and logging in"
exec wine 'C:\Python\python.exe' -u 'Z:\app\bot.py'
