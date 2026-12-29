FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir psutil

WORKDIR /app
COPY theonefile-networkening.html /app/theonefile-networkening.html
COPY deck/collector.py /app/collector.py
COPY deck/server.py /app/server.py
COPY deck/static /app/static

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    BIND_HOST=0.0.0.0 \
    BIND_PORT=8787 \
    ONEFILE_PATH=/app/theonefile-networkening.html

VOLUME ["/data"]
EXPOSE 8787
CMD ["python3", "/app/server.py"]
