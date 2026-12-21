FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-rus && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir numpy==2.5.3 onnx-asr==0.12.0 onnxruntime==1.30.0 sherpa-onnx==1.12.36
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 OMP_THREAD_LIMIT=1 HF_HUB_OFFLINE=1 HOME=/tmp PYTHONDONTWRITEBYTECODE=1
WORKDIR /voice-code
COPY *.py ./
RUN chmod 755 /voice-code && chmod 644 /voice-code/*.py
USER 1000:0
RUN python -c "import voice_job, acoustic28, voice_worker"
CMD ["python","voice_worker.py"]
