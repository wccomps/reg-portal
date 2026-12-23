# syntax=docker/dockerfile:1
# CCDC / CIRCUS registration portal: Django served by gunicorn, static files by whitenoise.

ARG PYTHON_VERSION=3.15

FROM python:${PYTHON_VERSION}-slim AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN python -m venv /venv
COPY requirements.txt /tmp/requirements.txt
RUN /venv/bin/pip install -r /tmp/requirements.txt

FROM python:${PYTHON_VERSION}-slim
ARG VERSION=dev
LABEL org.opencontainers.image.title="reg-portal" \
      org.opencontainers.image.description="Competition team registration portal (CCDC, CIRCUS)" \
      org.opencontainers.image.version="${VERSION}"

ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=registration.settings \
    STATIC_ROOT=/app/staticfiles \
    PRIVATE_MEDIA_ROOT=/data/private_media \
    DATABASE_URL=sqlite:////data/db.sqlite3 \
    PORTAL_VERSION=${VERSION}

RUN groupadd --system --gid 10001 portal \
 && useradd --system --uid 10001 --gid portal --home /app --shell /usr/sbin/nologin portal \
 && mkdir -p /data/private_media \
 && chown -R portal:portal /data

COPY --from=build /venv /venv
WORKDIR /app
COPY --chown=portal:portal . .
# Static files are collected into the image; the key is only for this step.
RUN DJANGO_SECRET_KEY=collectstatic-only python manage.py collectstatic --noinput -v0 \
 && chmod +x docker-entrypoint.sh

USER portal
VOLUME ["/data"]
EXPOSE 8000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["gunicorn"]
