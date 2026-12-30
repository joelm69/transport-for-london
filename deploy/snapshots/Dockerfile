# Image for the tfl-snapshots Cloud Run service (scripts/snapshot_service.py). Built by deploy.sh
# from a context holding only the files below, never the whole repository (.env, data/).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN pip install --no-cache-dir google-cloud-storage==3.4.0

COPY src src
COPY config config
COPY scripts/snapshot_service.py scripts/snapshot_service.py

# The TfL key arrives as TFL_API_KEY from Secret Manager; no credentials in the image.
USER nobody
CMD ["python", "scripts/snapshot_service.py"]
