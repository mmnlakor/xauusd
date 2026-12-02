#!/bin/bash
# Starts a virtual display, installs MT5 if needed, then runs the bot under Wine.
set -euo pipefail

: "${MT5_LOGIN:?Set MT5_LOGIN in Railway variables}"
: "${MT5_PASSWORD:?Set MT5_PASSWORD in Railway variables}"
export MT5_SERVER="${MT5_SERVER:-Headway-Demo}"

MT5_DIR="$WINEPREFIX/drive_c/Program Files/MetaTrader 5"
SETUP_URL="${MT5_SETUP_URL:-https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe}"

mkdir -p /data
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1024x768x16 -nolisten tcp >/dev/null 2>&1 &
sleep 3
wineboot -u >/dev/null 2>&1 || true

if [ ! -f "$MT5_DIR/terminal64.exe" ]; then
    echo "Installing MetaTrader 5 (can take several minutes)..."
    curl -fsSL "$SETUP_URL" -o /tmp/mt5setup.exe
    wine /tmp/mt5setup.exe /auto &
    for _ in $(seq 1 120); do
        [ -f "$MT5_DIR/terminal64.exe" ] && break
        sleep 5
    done
    if [ ! -f "$MT5_DIR/terminal64.exe" ]; then
        echo "MT5 installation failed. Set MT5_SETUP_URL to your broker's MT5 installer."
        exit 1
    fi
    sleep 30
    wineserver -k || true
    sleep 3
fi

# Terminal start-up file: log in and allow algorithmic trading.
umask 077
printf '[Common]\r\nLogin=%s\r\nPassword=%s\r\nServer=%s\r\nNewsEnable=0\r\n[Experts]\r\nAllowLiveTrading=1\r\nEnabled=1\r\nAccount=0\r\nProfile=0\r\n' \
    "$MT5_LOGIN" "$MT5_PASSWORD" "$MT5_SERVER" > /tmp/start.ini

wine "$MT5_DIR/terminal64.exe" /portable '/config:Z:\tmp\start.ini' >/dev/null 2>&1 &
sleep 40
rm -f /tmp/start.ini

exec wine 'C:\Python\python.exe' -u 'Z:\app\bot.py'
