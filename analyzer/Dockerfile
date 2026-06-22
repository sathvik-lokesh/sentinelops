# --- Stage 1: builder --------------------------------------------------------
# Same multi-stage pattern as the target app. `mkdir -p /install` keeps the
# COPY --from working even while requirements.txt has no deps yet.
FROM python:3.12-slim AS builder

WORKDIR /build
COPY requirements.txt .
RUN mkdir -p /install && pip install --no-cache-dir --prefix=/install -r requirements.txt

# --- Stage 2: runtime --------------------------------------------------------
FROM python:3.12-slim AS runtime

RUN useradd --create-home --uid 10002 analyzer
WORKDIR /home/analyzer/app

COPY --from=builder /install /usr/local
COPY *.py .

USER analyzer
# PYTHONUNBUFFERED so verdict logs stream live to `kubectl logs`.
ENV PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"

CMD ["python", "main.py"]
