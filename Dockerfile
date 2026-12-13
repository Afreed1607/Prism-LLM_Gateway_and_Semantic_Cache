# Prism gateway image. The same image also runs the mock providers
# (docker-compose overrides the command), so dev, CI and demo share one build.

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first: this layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 prism
COPY --chown=prism:prism prism ./prism
COPY --chown=prism:prism config ./config
COPY --chown=prism:prism data ./data
COPY --chown=prism:prism scripts ./scripts
RUN mkdir -p /app/var && chown prism:prism /app/var

USER prism
EXPOSE 8080
VOLUME ["/app/var"]

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)"

CMD ["python", "-m", "prism"]
