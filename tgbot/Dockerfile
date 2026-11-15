FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chmod=0644 *.py ./

COPY moderation_policy.md deck-people.json ./
COPY --chmod=0644 zoom-app/index.html zoom-app/app.js ./zoom-app/
COPY --chmod=0644 miniapp/index.html miniapp/app.js miniapp/app.css ./miniapp/
RUN chmod 0755 ./zoom-app ./miniapp

CMD ["python", "bot.py"]
