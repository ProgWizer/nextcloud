FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py moderation.py openai_pipeline.py workflow_store.py nextcloud_objects.py review_ui.py configure_access.py healthcheck.py smoke_nextcloud_integration.py test_moderation.py test_openai_pipeline.py test_workflow.py .

CMD ["python", "bot.py"]
