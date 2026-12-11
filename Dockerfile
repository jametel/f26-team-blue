FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./

RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Static files are collected at build time; a placeholder key is enough for this step.
RUN SECRET_KEY=build-only python manage.py collectstatic --noinput

# Railway sets PORT; local docker-compose overrides this command with runserver.
CMD ["sh", "-c", "exec gunicorn Rhythmiq.wsgi --bind 0.0.0.0:${PORT:-8000} --workers 2 --threads 4 --timeout 60"]
