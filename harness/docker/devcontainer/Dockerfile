# The default image of `sandbox.container_image` (PBH-41). Build it with
#
#   docker build -t harness.invalid/devcontainer:latest harness/docker/devcontainer
#
# It holds the tools of the default checks (pytest, ruff, pyright), git, and
# Node with Claude Code for `sandbox.agent_in_container`. See
# docs/container-image.md for project dependencies and other languages.

FROM node:22-bookworm-slim AS node

FROM python:3.12-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules

# `ca` is an optional build secret for networks with their own certificate
# authority (`--secret id=ca,src=...`); without it nothing changes.
RUN --mount=type=secret,id=ca,required=false \
    set -e; \
    if [ -f /run/secrets/ca ]; then \
      export PIP_CERT=/run/secrets/ca NODE_EXTRA_CA_CERTS=/run/secrets/ca; \
    fi; \
    ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm; \
    python -m venv /opt/tools; \
    /opt/tools/bin/pip install --no-cache-dir pytest ruff; \
    npm install -g pyright @anthropic-ai/claude-code; \
    npm cache clean --force

# The tools venv comes first: what a derived image installs with `pip` lands
# there. A `src/` layout is importable without installing the project.
# The harness runs containers as the host user, who has no home directory in
# the image, hence HOME=/tmp.
ENV PATH=/opt/tools/bin:$PATH \
    PYTHONPATH=/workspace/src:/workspace \
    HOME=/tmp
WORKDIR /workspace
