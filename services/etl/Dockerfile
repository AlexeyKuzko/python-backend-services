FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/app

COPY requirements.txt .
RUN pip install --no-cache-dir --requirement requirements.txt

COPY config.py elastic.py main.py postgres.py retry.py state.py transform.py ./

CMD ["python", "main.py"]
