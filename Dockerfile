FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY pyproject.toml README.md ./
COPY src ./src
COPY data ./data
COPY alembic.ini ./
# Editable install keeps the bundled data/ folder next to the code.
RUN pip install --no-cache-dir -e ".[postgres]"

# Web service by default. Run a second container with `real-agent worker` and
# RUN_WORKER_IN_PROCESS=false for production.
EXPOSE 8000
CMD ["sh", "-c", "real-agent serve --host 0.0.0.0 --port ${PORT:-8000}"]
