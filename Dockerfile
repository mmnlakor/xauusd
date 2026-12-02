FROM debian:trixie-slim

# winehq-devel is used on purpose: Wine 11.0 (stable) makes MetaTrader 5 stop with
# "A debugger has been found running in your system".

ENV DEBIAN_FRONTEND=noninteractive \
    WINEPREFIX=/opt/wine \
    WINEARCH=win64 \
    WINEDEBUG=-all \
    DISPLAY=:99

RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg unzip xvfb xauth procps \
 && mkdir -p /etc/apt/keyrings \
 && curl -fsSL https://dl.winehq.org/wine-builds/winehq.key -o /etc/apt/keyrings/winehq-archive.key \
 && curl -fsSL https://dl.winehq.org/wine-builds/debian/dists/trixie/winehq-trixie.sources -o /etc/apt/sources.list.d/winehq.sources \
 && apt-get update \
 && apt-get install -y --install-recommends winehq-devel \
 && wine --version \
 && rm -rf /var/lib/apt/lists/*

# Windows Python (embeddable build) inside Wine
RUN curl -fsSL https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip -o /tmp/py.zip \
 && curl -fsSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py \
 && xvfb-run -a wineboot --init && wineserver -w \
 && mkdir -p /opt/wine/drive_c/Python \
 && unzip -q /tmp/py.zip -d /opt/wine/drive_c/Python \
 && sed -i 's/^#import site/import site/' /opt/wine/drive_c/Python/python311._pth \
 && echo 'Z:\app' >> /opt/wine/drive_c/Python/python311._pth \
 && xvfb-run -a wine 'C:\Python\python.exe' 'Z:\tmp\get-pip.py' --no-warn-script-location \
 && wineserver -w

COPY requirements.txt /tmp/requirements.txt
RUN xvfb-run -a wine 'C:\Python\python.exe' -m pip install --no-cache-dir -r 'Z:\tmp\requirements.txt' \
 && wineserver -w \
 && rm -f /tmp/py.zip /tmp/get-pip.py

# Used to send screenshots of the virtual screen for troubleshooting
RUN apt-get update \
 && apt-get install -y --no-install-recommends imagemagick \
 && rm -rf /var/lib/apt/lists/*

COPY app /app
COPY start.sh /start.sh
RUN sed -i 's/\r$//' /start.sh && chmod +x /start.sh

CMD ["/start.sh"]
