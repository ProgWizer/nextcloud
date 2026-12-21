FROM mcr.microsoft.com/playwright/python:v1.64.1-noble

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN python -m pip install --no-cache-dir playwright==1.64.1 \
    && python -c "import urllib.request; urllib.request.urlretrieve('https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb', '/tmp/chrome.deb')" \
    && apt-get update \
    && apt-get install -y --no-install-recommends /tmp/chrome.deb ffmpeg xvfb xauth pulseaudio pulseaudio-utils \
    && rm -f /tmp/chrome.deb \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /recorder
COPY telemost_connection.py telemost_bridge.py telemost_browser.py telemost_speaking.py telemost_worker.py telemost_audio.py ./
COPY start.sh /recorder/start.sh
RUN chmod 755 /recorder && chmod 644 /recorder/*.py /recorder/start.sh
ENV PYTHONPATH=/recorder HOME=/tmp XDG_RUNTIME_DIR=/tmp/pulse-runtime
USER 1000:1000
RUN python -c "import telemost_worker, playwright"
ENTRYPOINT ["/bin/sh","/recorder/start.sh"]
