FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
ENV DSTACK_SERVER_LOG_FORMAT=json

WORKDIR /dstack-server

RUN apt-get update && apt-get install -y \
    curl \
    git \
    sqlite3 \
    tini \
    && rm -rf /var/lib/apt/lists/*

RUN if [ $(uname -m) = "aarch64" ]; then ARCH="arm64"; else ARCH="x86_64"; fi && \
    curl https://github.com/benbjohnson/litestream/releases/download/v0.5.9/litestream-0.5.9-linux-$ARCH.deb -O -L && \
    dpkg -i litestream-0.5.9-linux-$ARCH.deb

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /uvx /usr/local/bin/

COPY pyproject.toml README.md ./
COPY src src
COPY skills skills
# Install dstack outside /root so that the image can also run as a non-root user.
ENV UV_TOOL_DIR=/opt/uv/tools UV_TOOL_BIN_DIR=/usr/local/bin
RUN uv tool install ".[all]"

# Non-root user for `docker run --user 1000:1000` or `runAsUser: 1000`.
# The server needs a passwd entry for its user, e.g. for `ssh`.
# ~/.dstack is created upfront so that a volume mounted at ~/.dstack/server
# does not make Docker create ~/.dstack owned by root.
RUN useradd --create-home --uid 1000 dstack \
    && mkdir -p /home/dstack/.dstack/server \
    && chown -R dstack:dstack /home/dstack/.dstack

COPY docker/server/entrypoint.sh entrypoint.sh
RUN chmod 777 entrypoint.sh

EXPOSE 3000

ENTRYPOINT ["/usr/bin/tini", "--", "./entrypoint.sh"]
