FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/app

COPY requirements.txt .
RUN pip install --no-cache-dir --requirement requirements.txt

COPY src ./src
WORKDIR /opt/app/src

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--backlog", "10000"]

FROM base AS tests

WORKDIR /opt/app
COPY tests/functional/requirements.txt tests/functional/requirements.txt
RUN pip install --no-cache-dir --requirement tests/functional/requirements.txt
COPY tests ./tests
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "asyncio_default_fixture_loop_scope=session", "tests/functional/src"]

FROM base AS app
