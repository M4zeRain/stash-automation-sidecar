FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg iso-codes \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip check

COPY --chmod=0644 automation.py directory_cleanup.py directory_reports.py healthcheck.py subgen_client.py subtitle_files.py subtitle_maintenance.py subtitle_queue.py subtitle_requeue.py subtitle_tracks.py subtitle_worker.py .

HEALTHCHECK --interval=30s --timeout=5s --start-period=2m --retries=3 \
    CMD ["python", "/app/healthcheck.py"]

CMD ["python", "-u", "/app/automation.py"]
