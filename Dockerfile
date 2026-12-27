# Stages:
#   alass                  builds the alass sync tool from source (crates.io)
#   app                    the app
#   test                   app + pytest, runs the test suite
#   docs                   builds the documentation site
#   runtime (last stage)   what a plain `docker build` produces and CI publishes.
#                          Must stay last: Docker builds the last stage by default.
FROM rust:1-slim-trixie AS alass
RUN cargo install alass-cli --version 2.0.0 --locked --root /opt/alass


FROM python:3.12-slim-trixie AS app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# System tools are added by the chunk that first needs them (BUILD_PLAN.md).
# mkvtoolnix: track inspection (mkvmerge -J). ffmpeg: ffprobe event counts,
# later track extraction and audio sync. unar: unpacks zip, rar (incl. RAR5)
# and 7z subtitle archives. rsync: the copy queue to /movies.
RUN apt-get update \
    && apt-get install -y --no-install-recommends mkvtoolnix ffmpeg unar rsync \
    && rm -rf /var/lib/apt/lists/*

# alass: subtitle sync (SPEC §5 Step 5). ffsubsync comes from requirements.txt.
COPY --from=alass /opt/alass/bin/alass-cli /usr/local/bin/alass

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY subflux /app/subflux
COPY docker/entrypoint.sh /entrypoint.sh

ENV MEDIA_DIR=/unforged \
    SUBS_DIR=/subs \
    SUBS_OUT_DIR=/subs-out \
    MOVIES_DIR=/movies \
    DASHBOARD_PORT=8687 \
    TZ=Europe/Athens \
    PUID=99 \
    PGID=100 \
    UMASK=0000

EXPOSE 8687

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "subflux"]


FROM app AS test
# 7zip: tests build 7z archives (the app itself only unpacks, with unar)
RUN apt-get update \
    && apt-get install -y --no-install-recommends 7zip \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-dev.txt /app/requirements-dev.txt
RUN pip install --no-cache-dir -r /app/requirements-dev.txt
COPY tests /app/tests
COPY samples /app/samples
ENTRYPOINT []
CMD ["python", "-m", "pytest", "-q", "/app/tests"]


FROM python:3.12-slim-trixie AS docs
WORKDIR /src
COPY requirements-docs.txt /src/requirements-docs.txt
RUN pip install --no-cache-dir -r /src/requirements-docs.txt
COPY mkdocs.yml /src/mkdocs.yml
COPY docs /src/docs
RUN mkdocs build --strict --site-dir /site


FROM app AS runtime
