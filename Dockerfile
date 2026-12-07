FROM python:3.13-slim

WORKDIR /app

# Pinned to the versions running in production as of 2026-12-07. Bump them
# here deliberately: with the Kaniko layer cache, this layer is only rebuilt
# when this command changes (or the base image does), so unpinned names would
# silently stay at whatever version was cached.
RUN pip install --no-cache-dir \
    gradio==6.33.0 \
    openai==3.65.0 \
    openai-agents==0.26.2 \
    pypdf==7.3.0 \
    requests==2.34.2

COPY jobfit/ jobfit/
COPY worker/ worker/
COPY web/ web/

ENV DB_PATH=/data/jobfit.db
VOLUME ["/data"]

EXPOSE 7860

# Overridden by k8s: CronJob runs `python -m worker.main`,
# Deployment runs `python -m web.app`.
CMD ["python", "-m", "web.app"]
