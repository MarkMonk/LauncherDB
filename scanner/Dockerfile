FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY launcherdb ./launcherdb

ARG GIT_SHA=
ENV GIT_SHA=$GIT_SHA

RUN useradd --create-home --uid 10001 scanner
USER scanner

CMD ["python", "-m", "launcherdb.main", "serve"]
