# One image for every process role (ADR-0005): the command picks the role. Used by M8's
# CPU-isolated runs (decision log D-041), so each role can get its own cpuset.
FROM python:3.14-slim
WORKDIR /app
COPY infra/app/requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY alembic.ini ./
COPY migrations ./migrations
COPY src ./src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PROMETHEUS_MULTIPROC_DIR=/tmp/prom
RUN mkdir -p /tmp/prom
