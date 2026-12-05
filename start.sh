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

SETUP_URL="${MT5_SETUP_URL:-https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe}"

# Picture of the virtual screen, sent to Telegram, to show what the installer is doing.
screenshot() {
    import -window root /tmp/screen.png >/dev/null 2>&1 || { log "Screenshot failed"; return 0; }
    if [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ]; then
        curl -fsS -m 30 -o /dev/null "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendPhoto" \
            -F "chat_id=${TELEGRAM_CHAT_ID}" -F "photo=@/tmp/screen.png" --form-string "caption=$*" 2>/dev/null \
            || log "Could not send screenshot"
    fi
}

mkdir -p /data
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1024x768x24 -nolisten tcp >/tmp/xvfb.log 2>&1 &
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

# A broker installer may use its own folder, so search for the terminal.
find_terminal() {
    find "$WINEPREFIX/drive_c/Program Files" -maxdepth 2 -iname terminal64.exe -print -quit 2>/dev/null || true
}

if [ -z "$(find_terminal)" ]; then
    notify "Step 3/5: installing MetaTrader 5 (up to 20 minutes)"
    # The installer needs the components that were switched off for the Wine test.
    unset WINEDLLOVERRIDES
    # Remove the registered Windows debugger, another reported trigger of MT5's debugger check.
    for key in 'HKLM\Software\Microsoft\Windows NT\CurrentVersion\AeDebug' \
               'HKLM\Software\Wow6432Node\Microsoft\Windows NT\CurrentVersion\AeDebug'; do
        timeout 60 wine reg delete "$key" /v Debugger /f >/dev/null 2>&1 || true
    done
    log "Setting Windows version to Windows 10"
    timeout -k 10 120 wine winecfg -v=win10 >/tmp/winecfg.log 2>&1 || log "winecfg did not finish"

    log "Installing Microsoft WebView2 (used by the MT5 installer and terminal)"
    WEBVIEW_URL="https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/c1336fd6-a2eb-4669-9b03-949fc70ace0e/MicrosoftEdgeWebview2Setup.exe"
    if curl -fsSL -m 300 "$WEBVIEW_URL" -o /tmp/webview2.exe; then
        timeout -k 10 360 wine /tmp/webview2.exe /silent /install >/tmp/webview2.log 2>&1 \
            || log "WebView2 did not finish cleanly (exit $?); continuing"
    else
        log "WebView2 download failed; continuing"
    fi

    curl -fsSL -m 300 "$SETUP_URL" -o /tmp/mt5setup.exe || { notify "MT5 download failed"; sleep 600; exit 1; }
    log "Installer downloaded: $(stat -c %s /tmp/mt5setup.exe) bytes"
    wine /tmp/mt5setup.exe /auto >/tmp/mt5setup.log 2>&1 &
    for n in $(seq 1 180); do
        [ -n "$(find_terminal)" ] && break
        if (( n % 12 == 0 )); then log "Still installing ($((n * 5)) seconds)"; fi
        if (( n == 12 || n % 36 == 0 )); then screenshot "Installer after $((n * 5 / 60)) minutes"; fi
        sleep 5
    done
    if [ -z "$(find_terminal)" ]; then
        notify "MT5 installation failed. Send the deploy log and the last screenshot."
        screenshot "Installer at failure"
        log "--- Installer output (last 30 lines) ---"
        tail -n 30 /tmp/mt5setup.log | cut -c1-200 || true
        log "--- Program folders ---"
        ls "$WINEPREFIX/drive_c/Program Files" "$WINEPREFIX/drive_c/Program Files (x86)" || true
        log "--- Windows processes ---"
        ps -eo stat,pcpu,time,args | grep -i '\.exe' | grep -v grep | cut -c1-160 || true
        wineserver -k || true
        sleep 600
        exit 1
    fi
    log "MetaTrader 5 files found; letting the installer finish"
    sleep 60
    wineserver -k || true
    sleep 3
else
    log "Step 3/5: MetaTrader 5 already installed"
fi

TERMINAL="$(find_terminal)"
log "Terminal: $TERMINAL"
export MT5_TERMINAL_PATH="C:\\Program Files\\$(basename "$(dirname "$TERMINAL")")\\terminal64.exe"

# Terminal start-up file: log in and allow algorithmic trading.
umask 077
printf '[Common]\r\nLogin=%s\r\nPassword=%s\r\nServer=%s\r\nNewsEnable=0\r\n[Experts]\r\nAllowLiveTrading=1\r\nEnabled=1\r\nAccount=0\r\nProfile=0\r\n' \
    "$MT5_LOGIN" "$MT5_PASSWORD" "$MT5_SERVER" > /tmp/start.ini

notify "Step 4/5: starting the MT5 terminal"
wine "$TERMINAL" /portable '/config:Z:\tmp\start.ini' >/dev/null 2>&1 &
sleep 40
rm -f /tmp/start.ini
screenshot "MT5 terminal started"
log "Container /app listing: $(ls -la /app 2>&1 | tr '\n' ' ')"
log "Container /app/app listing: $(ls -la /app/app 2>&1 | tr '\n' ' ')"
wine 'C:\Python\python.exe' -u -c "import os; print('bot.py exists:', os.path.exists(r'Z:\app\bot.py'), flush=True)" 2>&1 | tee -a /data/bot.log
wine 'C:\Python\python.exe' -u -c "import sys; sys.path.insert(0, r'Z:\app'); import bot, config; print('import OK', flush=True); print('config OK', config.load().symbols, flush=True)" 2>&1 | tee -a /data/bot.log

notify "Step 5/5: starting the bot and logging in"
set +e
wine 'C:\Python\python.exe' -u 'Z:\app\bot.py' 2>&1 | tee /data/bot.log
RC=${PIPESTATUS[0]}
notify "Bot exited with code $RC. Last lines: $(tail -n 15 /data/bot.log | tail -c 1500)"
sleep 600
exit "$RC"
