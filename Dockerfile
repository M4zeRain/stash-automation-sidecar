FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.source="https://github.com/M4zeRain/stash-automation-sidecar" \
      org.opencontainers.image.description="Watches media folders for Stash, queues scans, and generates subtitles" \
      org.opencontainers.image.licenses="0BSD"

WORKDIR /app

RUN set -eu; \
    snapshot=20261217T200000Z; \
    sources=/tmp/debian-snapshot.list; \
    options="check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.gpg"; \
    printf '%s\n' \
        "deb [$options] https://snapshot.debian.org/archive/debian/$snapshot/ trixie main" \
        "deb [$options] https://snapshot.debian.org/archive/debian/$snapshot/ trixie-updates main" \
        "deb [$options] https://snapshot.debian.org/archive/debian-security/$snapshot/ trixie-security main" \
        > "$sources"; \
    set -- -o "Dir::Etc::sourcelist=$sources" -o Dir::Etc::sourceparts=-; \
    apt-get "$@" --error-on=any update; \
    apt-get "$@" install -y --no-install-recommends ffmpeg iso-codes; \
    rm -rf /var/lib/apt/lists/* "$sources"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip check

COPY --chmod=0644 automation.py directory_cleanup.py directory_reports.py folder_review.py healthcheck.py stash_tasks.py status_api.py subgen_client.py subtitle_files.py subtitle_language.py subtitle_maintenance.py subtitle_moves.py subtitle_queue.py subtitle_regenerate.py subtitle_requests.py subtitle_requeue.py subtitle_retry.py subtitle_speech.py subtitle_status.py subtitle_tracks.py subtitle_worker.py .

HEALTHCHECK --interval=30s --timeout=5s --start-period=2m --retries=3 \
    CMD ["python", "/app/healthcheck.py"]

CMD ["python", "-u", "/app/automation.py"]
