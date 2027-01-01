FROM python:3.12-slim

WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
COPY app/ ./app/
COPY agent/ ./agent/
COPY mcp-servers/ ./mcp-servers/
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -e ".[twin]"

COPY alembic.ini .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
