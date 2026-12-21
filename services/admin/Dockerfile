FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY example example
COPY movies movies
COPY manage.py seed.py .
CMD ["python", "-m", "django", "runserver", "0.0.0.0:8000", "--noreload", "--insecure"]
