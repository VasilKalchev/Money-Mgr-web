# Docker packaging

This is becoming a self-hosted docker project, packaged the linuxserver.io
way: `/config` volume, `PUID`/`PGID`/`UMASK`/`TZ`, `FILE__` secrets and a
startup banner, all in `docker/entrypoint.sh` (starts as root, chowns
`/config`, drops to `PUID:PGID` with `su-exec`). A legacy `/data` mount
is still used while `/config` is empty. `GET /healthz` (no login) backs the
image's `HEALTHCHECK`. The image runs gunicorn with a
single worker (the lock that keeps edits and syncs apart, the first-write
backup guard, Drive token cache and login throttling are per-process), so don't add workers.

`.github/workflows/ci.yml` runs the tests, builds the image and checks
`/healthz` answers, then publishes it to GHCR (`edge` from `main`, semver
tags and `latest` from `v*` tags; amd64 and arm64). The app's version is
`pyproject.toml`'s; `VERSION`/`MMW_VERSION` (shown in the page header) is
that for a `vX.Y.Z` tag, `X.Y.Z-edge+<commit>` otherwise, and a local run
shows `X.Y.Z-dev`. Release by bumping `pyproject.toml`, moving the
changelog's `[Unreleased]` under the new version, and pushing a `vX.Y.Z`
tag; CI fails a tag that doesn't match `pyproject.toml`.
