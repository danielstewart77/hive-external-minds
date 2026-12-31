FROM ubuntu:24.04

WORKDIR /usr/src/app

# System deps + GitHub CLI (Node.js is installed from NodeSource below).
# zstd reads a dsh session log when the harness's own reader is absent.
# jq is what the per-turn memory hooks parse every event and transcript with;
# without it they read nothing and exit as a turn with no content.
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3-venv python3-dev gcc g++ make libpq-dev curl \
    ca-certificates gnupg zstd jq \
    ffmpeg git tmux \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
       > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

RUN ln -sf /usr/bin/python3 /usr/bin/python

# Node.js 22 from NodeSource, not Ubuntu 24.04's apt nodejs (18.19). dsh
# imports `parseEnv` from `node:util`, which node 18 does not export, so its
# launcher dies on its first import; its manifest asks for ^22.19 || >=24.
# Claude Code and Codex both run on 22, so one node serves every harness.
RUN mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Non-root user — UID 1000 matches typical host user for bind-mount perms
# Ubuntu 24.04 ships with uid 1000 as 'ubuntu', so rename it
RUN usermod -l hivemind -d /home/hivemind -m ubuntu \
    && groupmod -n hivemind ubuntu \
    && mkdir -p /home/hivemind/.claude /home/hivemind/.cache \
    && chown -R hivemind:hivemind /home/hivemind

# Claude Code CLI — baked into the image's default (root-owned) global npm
# dir; rebuild the image to update.
RUN npm install -g @anthropic-ai/claude-code

# Codex CLI — installs to a hivemind-owned prefix instead of npm's default
# root-owned global dir, so `npm install -g @openai/codex` also works at
# runtime as the non-root hivemind user (codex's own updater, or a manual
# update typed into the terminal). A docker-compose volume can also be
# mounted at this exact path to share one codex install across every
# codex-harness container on a host — Docker seeds a fresh named volume
# from whatever's already here in the image, so this RUN doubles as the
# fallback baseline if that volume is ever stale or missing.
ENV NPM_CONFIG_PREFIX=/home/hivemind/.npm-global
ENV PATH="/home/hivemind/.npm-global/bin:${PATH}"
RUN npm install -g @openai/codex \
    && chown -R hivemind:hivemind /home/hivemind/.npm-global

# dsh — not an npm package: the harness tree is cloned and built in place,
# and its launcher and log reader run from that tree. A host that keeps its
# own working copy can bind-mount it over /opt/dsh instead. DSH_REF pins a
# commit or tag for a reproducible image.
ARG DSH_REF=master
RUN git clone https://github.com/danielstewart77/hive-harness-dsh.git /opt/dsh \
    && cd /opt/dsh && git checkout "$DSH_REF" \
    && corepack enable \
    && pnpm install --frozen-lockfile \
    && npm run build:lib \
    && chown -R hivemind:hivemind /opt/dsh
ENV DSH_BIN=/opt/dsh/apps/cli/lib/bin.js \
    DSH_READ_LOG_CLI=/opt/dsh/packages/session/session-persistence-jsonl/lib/read-log-cli.js

# Operator pattern: the host root is bind-mounted at /host (see
# docker-compose.yml), and every host path in an operator mind's config and
# hooks is written as the real host path under the operator's home — so that
# home has to resolve through the mount. Pass it as the HOST_HOME build
# argument (the operator's home directory on the host); with none given no
# link is made. The target doesn't exist at build time, only at runtime once
# /host is mounted; a symlink doesn't care.
ARG HOST_HOME=
RUN if [ -n "$HOST_HOME" ]; then ln -sfn "/host$HOST_HOME" "$HOST_HOME"; fi

# Python venv + deps — installed to /opt/venv so bind mounts don't clobber it
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --upgrade pip "setuptools<81" wheel
COPY requirements.txt .
RUN /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# Playwright browsers (installed as root before USER switch, shared path)
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers
RUN /opt/venv/bin/playwright install --with-deps chromium

# App code (overridden by bind mount in dev, baked in for production)
COPY . .

RUN mkdir -p /usr/src/app/data \
    && chown -R hivemind:hivemind /usr/src/app

USER hivemind

# The mind server binds MIND_SERVER_PORT from .env; 8421 is the default.
EXPOSE 8421
CMD ["/opt/venv/bin/python3", "launch_mind_server_and_bots.py"]
