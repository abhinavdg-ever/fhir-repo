# Document Intelligence API (port 8001), with Tesseract.
#   built by docker compose from the repo root: docker compose up -d --build
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY document_intelligence_api/requirements.txt document_intelligence_api/requirements.txt
RUN pip install -r document_intelligence_api/requirements.txt
COPY document_intelligence_api ./document_intelligence_api
RUN useradd --create-home --uid 10001 app
USER app
ENV DOCINTEL_HOST=0.0.0.0 DOCINTEL_PORT=8001
EXPOSE 8001
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "document_intelligence_api"]
