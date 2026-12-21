FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates && rm -rf /var/lib/apt/lists/*
COPY tgbot/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tgbot/ /app/
COPY purge/*.py /app/
COPY moderator-web/ /dashboard/
COPY deploy/bootstrap.py /app/
COPY tests/smoke.py /checks/
RUN python core_dependencies.py && python /checks/smoke.py
CMD ["python","bot.py"]
