FROM debian:trixie-slim AS tools
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl xz-utils zstd tzdata
WORKDIR /tools
RUN test "$(dpkg --print-architecture)" = amd64 && \
    curl -fLSs --retry 3 -o ab.tar.zst https://github.com/alexheretic/ab-av1/releases/download/v0.12.0/ab-av1-v0.12.0-x86_64-unknown-linux-musl.tar.zst && \
    echo "166eaac62b1dc680279c9962cc789eb9b280480ae33314b9b009044b4c9f9f1d  ab.tar.zst" | sha256sum -c - && \
    tar -xf ab.tar.zst ab-av1
ARG FFMPEG_RELEASE=https://github.com/QuickFatHedgehog/FFmpeg-Builds-SVT-AV1-HDR/releases/download/latest
ARG FFMPEG_ARCHIVE=ffmpeg-n9.1-latest-linux64-gpl-9.1.tar.xz
RUN curl -fLSs --retry 3 -o checksums.sha256 "$FFMPEG_RELEASE/checksums.sha256" && \
    curl -fLSs --retry 3 -o "$FFMPEG_ARCHIVE" "$FFMPEG_RELEASE/$FFMPEG_ARCHIVE" && \
    awk -v archive="$FFMPEG_ARCHIVE" '$2 == archive {print}' checksums.sha256 | sha256sum -c - && \
    tar -xf "$FFMPEG_ARCHIVE" --strip-components=2 --wildcards '*/bin/ffmpeg' '*/bin/ffprobe'

FROM python:3.15-slim-trixie AS python-base

FROM python-base AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
WORKDIR /build
COPY pyproject.toml uv.lock ./
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --locked --no-dev --no-cache --no-python-downloads

FROM python-base
COPY --from=dependencies /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY --from=tools /usr/share/zoneinfo/ /usr/share/zoneinfo/
COPY --from=tools /tools/ffmpeg /tools/ffprobe /tools/ab-av1 /usr/local/bin/
WORKDIR /app
COPY rabbit/ rabbit/
COPY LICENSE THIRD_PARTY_NOTICES.md /usr/local/share/doc/rabbit/
COPY config.toml config.local.example.toml ./
# NAS checkouts can restrict reads to the owner and group. Compose uses a custom UID.
RUN chmod -R a+rX /app
USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
RUN python -c "import granian; from rabbit import media, web; media.check_tools(True)"
EXPOSE 8080
ENTRYPOINT ["python", "-m", "rabbit"]
