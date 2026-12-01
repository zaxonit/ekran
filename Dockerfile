FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system --gid 10001 screentime \
    && useradd --system --uid 10001 --gid screentime --home-dir /app screentime \
    && mkdir -p /app/data \
    && chown screentime:screentime /app/data

# Copy only application files: never copy .env, local databases, or backups.
COPY app.py models.py openchore_client.py home_assistant_client.py worker.py ./
COPY templates/ ./templates/
COPY static/ ./static/
COPY docs/ ./docs/

USER 10001:10001
EXPOSE 5055
CMD ["gunicorn", "--bind", "0.0.0.0:5055", "--workers", "2", "--threads", "2", "--access-logfile", "-", "--error-logfile", "-", "app:create_app()"]