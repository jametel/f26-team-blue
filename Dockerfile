FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt requirements-audio.txt ./

RUN pip install --no-cache-dir -r requirements-audio.txt

COPY . .

CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]