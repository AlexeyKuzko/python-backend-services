FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY alembic.ini ./
COPY migrations migrations
COPY auth_service auth_service

FROM base AS tests
COPY requirements-test.txt .
RUN pip install --no-cache-dir -r requirements-test.txt
COPY tests tests
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--cov=auth_service", "--cov-report=term"]

FROM base AS app
COPY seed.py .
CMD ["uvicorn", "auth_service.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log"]
