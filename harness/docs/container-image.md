# The container image

Tests and checks of the generated project run in a container, offline by default
(`sandbox.network: offline`). The default image is not on any registry; build it once, from the
root of the harness repository:

```
docker build -t harness.invalid/devcontainer:latest harness/docker/devcontainer
```

This needs BuildKit (the `docker buildx` plugin, part of current Docker installations).
`.invalid` is a reserved top-level domain, so no registry can ever serve this name: without
your local build, nothing is fetched. Build it before any image that starts `FROM` it.

**Upgrading:** the image used to be called `harness/devcontainer`, a Docker Hub name this
project does not own. A config that still names it is refused. Set
`sandbox.container_image` to the new name, then build as above, or keep your local build with
`docker tag harness/devcontainer:latest harness.invalid/devcontainer:latest`. Change `FROM`
lines in your own Dockerfiles too.

It contains Python 3.12 with pytest, ruff and pyright (the default checks), git, and Node
with Claude Code (for `sandbox.agent_in_container: true`). `PYTHONPATH` is
`/workspace/src:/workspace`, so a `src/` layout is importable without installing it.

Behind a proxy with its own certificate authority, add
`--build-arg HTTPS_PROXY --secret id=ca,src=/path/to/ca.pem`.

## The project's own dependencies

The container has no network while tests run, so dependencies must be in the image. Put a
`Dockerfile` next to the project:

```dockerfile
FROM harness.invalid/devcontainer:latest
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
```

```
docker build -t my-project-dev .
```

and name it in `harness.config.yaml`:

```yaml
sandbox:
  container_image: my-project-dev
```

Rebuild it when the dependencies change.

The project itself is importable but not installed: tests that need its console scripts or
`importlib.metadata` need it installed in the image too.

## Other languages

Set `sandbox.container_image` to any image that has the tools of the declared checks and the
project's dependencies, for example one built `FROM node:22` or `FROM golang:1.23`. The
project folder is mounted over `/workspace`, so install dependencies outside it: for Node
in `/node_modules` (`WORKDIR /`, copy `package.json`, `npm install`), which Node finds from
`/workspace`; for Go, download the modules into the image's module cache. A configured image that is not local is pulled before the
run; the default image is only ever built locally. `sandbox.agent_in_container` additionally
needs `claude` in the image.

## Users and file ownership

Commands run with your own user and group id (`sandbox.user: host`), with `HOME=/tmp`, so
files the tests create belong to you. An image therefore must not rely on running as root.
With rootless Docker, set `sandbox.user: image` (the harness says so at start).

Upgrading an existing project: this now also applies to your own `container_image`. If its
tools live under `/root`, set `sandbox.user: image`. Files that earlier runs left in the
project owned by root need a `sudo chown -R $USER .` once.
