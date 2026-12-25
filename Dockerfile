FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --create-home --home-dir /home/age-new age-new \
    && mkdir -p \
        /var/lib/age-new/data \
        /var/lib/age-new/journal \
        /var/lib/age-new/backups \
        /var/lib/age-new/artifacts \
        /var/lib/age-new/artifact-backups \
        /var/lib/age-new/control \
    && chown -R 10001:10001 /var/lib/age-new

USER 10001:10001

EXPOSE 8766

CMD ["python", "-m", "age_new.browser_ingress"]
