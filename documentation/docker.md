# Docker

The container image, the local development containers and the Swarm commands. Form: reference. Overview: [README → Deployment](../README.md#deployment). Open deployment work is listed in [README → Roadmap](../README.md#phase-6-deployment-hardening) (Phase 6) and in [known issues](../README.md#known-issues) 19 and 20.

## Development containers

`compose.dev.yaml` starts Postgres and Redis for local development and nothing else. It binds both to `127.0.0.1`, uses the public development credentials that match the `Settings` defaults, and pins both images by tag and digest (`tests/unit/core/test_dev_compose_parity.py` keeps the test containers on the same pins).

```bash
docker compose -f compose.dev.yaml up -d --wait     # start and wait for the healthchecks
docker compose -f compose.dev.yaml down             # stop, keep the data
docker compose -f compose.dev.yaml down -v          # stop and delete the data
```

A throwaway project with other ports leaves your own data alone:

```bash
DEV_POSTGRES_PORT=55433 DEV_REDIS_PORT=56380 docker compose -p scratch -f compose.dev.yaml up -d --wait
docker compose -p scratch -f compose.dev.yaml down -v
```

Never use this file or its credentials outside a developer machine.

## Image

```bash
docker build -t api:latest .
```

The `Dockerfile` uses digest-pinned `python:3.14-slim` and `ghcr.io/astral-sh/uv:0.13.8` images:

1. The builder copies `uv` from its pinned image, compiles bytecode and uses BuildKit cache mounts while running `uv sync --frozen --no-dev --no-install-project`, then copies `src/` and runs `uv sync --frozen --no-dev --no-editable`. The package and its metadata (`APP_VERSION`) are installed in the virtualenv.
2. The runtime uses the same pinned Python base, copies the virtualenv and application code as root-owned files, and runs as the non-root `appuser` (UID/GID 10001). Python bytecode writes are disabled at runtime. `.dockerignore` excludes `.env*`, `.git`, `documentation/`, `deployment/`, `scripts/`, caches and build output; `tests/` is not excluded, so it is in the image.

The entry point is `python run.py`, so the container needs `ENVIRONMENT` in its environment. The port is 8000. The `HEALTHCHECK` calls `GET /health` every 30 seconds.

Checked on 2026-12-20 with a throwaway tag (removed afterwards): the image builds for `linux/amd64`; `docker run --rm -e ENVIRONMENT=unittest <image> --help` prints the launcher's help; the image runs as UID/GID 10001.

A container gets its settings as environment variables. Outside `dev` and `unittest` the [startup guard](environment.md#startup-guard) needs a real `JWT_SECRET_KEY` and an `https` `FRONTEND_URL`. A full `docker run` against a database is untested here.

The image build is hardened, but the deployment is not production-ready yet: the Swarm service still needs a read-only root file system with the required `tmpfs` mounts, dropped capabilities, `no-new-privileges`, resource limits and a rollback-safe update policy ([Roadmap I3](roadmap.md#i3-application-stack)).

## Swarm

`deployment/docker/api/docker-compose.yml` is the production stack: Traefik, Postgres, Redis, a one-shot `migrate` service, the API replicas, the taskiq workers and one scheduler. The taskiq dashboard was removed on 2026-12-22; the admin's Jobs pages replace it. The workers run `taskiq worker app.worker:broker`, the scheduler `taskiq scheduler app.worker:scheduler --skip-first-run`, and the API the image's entry point. `deployment/` is git-ignored in this repository.

```bash
docker swarm init                                              # once
docker network create -d overlay --attachable monitoring
docker build -t api:latest .
docker stack deploy -c deployment/docker/api/docker-compose.yml --with-registry-auth prod
docker stack rm prod
```

These commands are **untested** here, and agents never run them. Export `JWT_SECRET_KEY` first: `docker stack deploy` does not read `.env`, and the stack fails the deploy without the value. The stack file does not set `FRONTEND_URL`, `CORS_ORIGINS` or `FORWARDED_ALLOW_IPS`; with `ENVIRONMENT=prod` the startup guard stops the API until `FRONTEND_URL` is a real `https` URL and `CORS_ORIGINS` lists only `https` origins, and the cookie, CORS and proxy-header behaviour need the real values (deploy round).

Monitoring has its own stack in `deployment/docker/monitoring/` ([monitoring.md](monitoring.md)).
