FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN groupadd --system appgroup && useradd --system --gid appgroup --home /usr/src/app appuser

WORKDIR /usr/src/app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app.py gunicorn.conf.py ./
COPY backend ./backend

RUN chown -R appuser:appgroup /usr/src/app
USER appuser

EXPOSE 8000
CMD ["gunicorn", "app:create_app()", "-c", "gunicorn.conf.py"]
