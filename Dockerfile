FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 MCP_DATA_DIR=/data
WORKDIR /app

# Dependencies first (keep in step with pyproject.toml), so a code change only rebuilds the last layers.
# That matters on the 2 GB NAS, where a full pip install takes minutes.
RUN pip install --no-cache-dir "mcp==2.2.0" "httpx>=0.27" "uvicorn[standard]>=0.30" "pydantic-settings>=2.7" "python-multipart>=0.0.9"

COPY pyproject.toml ./
COPY mealie_mcp ./mealie_mcp
RUN pip install --no-cache-dir --no-deps . && mkdir -p /data
COPY tests ./tests

VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=8).status==200 else 1)"

CMD ["mealie-mcp"]
