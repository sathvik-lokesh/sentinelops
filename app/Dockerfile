# --- Stage 1: base/builder ---------------------------------------------------
# Multi-stage build. For a no-dependency app the build stage is mostly to show
# the pattern (and to keep the final image clean if we add deps later).
FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
# Install into a prefix we can copy into the final stage.
# `mkdir -p /install` guarantees the dir exists even when requirements.txt is
# empty (no deps yet), so the later COPY --from=builder never fails.
RUN mkdir -p /install && pip install --no-cache-dir --prefix=/install -r requirements.txt

# --- Stage 2: runtime --------------------------------------------------------
FROM python:3.12-slim AS runtime

# Run as non-root for security.
RUN useradd --create-home --uid 10001 appuser
WORKDIR /home/appuser/app

# Bring in any installed deps from the builder stage.
COPY --from=builder /install /usr/local
COPY main.py .

USER appuser
ENV PORT=8080
EXPOSE 8080

# Lightweight container healthcheck.
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"

CMD ["python", "main.py"]
