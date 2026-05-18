# runtimes/rails — generic Rails runtime template

This compose stack is a **framework-level template**: a long-running Ruby
container plus Postgres and Redis on a shared private network, suitable for
running RSpec/minitest suites of any Rails-on-Postgres project we mine.

The template itself is fully parameterized. Project-specific values (`PROJECT`,
`PROJECT_REPO_PATH`, `RUBY_VERSION`, DB credentials, app secrets) live in a
per-profile env file at `profiles/<project>/<signal>.env`. That keeps the
template reusable across projects and keeps machine-specific paths out of the
tracked compose file.

## What's in here

| File                 | Purpose                                                                                                                                                                                             |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Dockerfile`         | Ruby + a generous set of Rails system deps (libpq, libxml2/libxslt, libffi, libssl, libyaml, libvips42, ffmpeg, postgresql-client, redis-tools). `RUBY_VERSION` is a build arg supplied by compose. |
| `docker-compose.yml` | Three services: `postgres`, `redis`, `runtime`. All names, the bind-mount path, and the DB creds are env-substituted from the profile's `.env`. The orchestrator `docker exec`s into `runtime`.     |

## How a profile uses it

A profile (`profiles/<project>/<signal>.yaml`) declares:

```yaml
runtime:
  type: docker
  framework: rails # which runtimes/<framework>/ to use
  container: payhorizon-<project>-runtime # name from PROJECT in the .env
  workspace_path: /workspace
```

…and ships a paired `profiles/<project>/<signal>.env` (gitignored, copied from
`<signal>.env.example`) that supplies the per-project values. DockerRunner just
needs the container name to exec into; everything else is the compose stack's
problem.

## Bring-up

The primary surface is **`python -m payhorizon.cli up`**. It reads the profile,
finds the matching `.env` next to it, finds this template via
`runtime.framework`, and shells out to `docker compose`.

```bash
# Bring up Postgres + Redis + runtime, build the image if needed.
python -m payhorizon.cli up --profile profiles/<project>/<signal>.yaml

# First time only: install gems and prepare the test DB inside the runtime.
docker exec payhorizon-<project>-runtime bundle install
docker exec payhorizon-<project>-runtime bin/rails db:test:prepare
```

The bundle volume (`bundle_cache`) and the postgres data volume
(`postgres_data`) survive `python -m payhorizon.cli down`, so subsequent
bring-ups skip the slow first-time setup.

### Manual escape hatch

If you need to invoke compose directly (for `logs`, `exec`, `ps` with filters,
build-cache control…), the wrapper is doing this under the hood:

```bash
cd runtimes/rails
docker compose --env-file ../../profiles/<project>/<signal>.env up -d --build
```

## Sanity check

```bash
docker compose -f runtimes/rails/docker-compose.yml \
  --env-file profiles/<project>/<signal>.env ps                          # all 3 healthy?

docker exec payhorizon-<project>-runtime ruby -v                       # matches .ruby-version
docker exec payhorizon-<project>-runtime bundle exec rspec --version
docker exec payhorizon-<project>-runtime psql -h postgres -U "$DB_USER" -d "$DB_NAME" -c 'select 1'
docker exec payhorizon-<project>-runtime redis-cli -h redis ping
```

If any of those fail, there's no point pointing Payhorizon at the stack yet --
`python -m payhorizon.cli doctor` would just surface the same failure through
the orchestrator.

## Tear-down

```bash
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml         # stop; keep volumes
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml -v      # also nuke gems + DB
```

## Adding a new Rails project

1. Create the project's profile directory: `profiles/<project>/`.
2. Drop a new profile at `profiles/<project>/<signal>.yaml` with the usual
   `runtime` map: `type: docker`, `framework: rails`, and
   `container: payhorizon-<project>-runtime`.
3. Copy a tracked `*.env.example` from an existing profile to
   `profiles/<project>/<signal>.env.example`, edit the comments to describe this
   project, and commit it. (**`profiles/mastodon/changed_tests.env.example`** is
   a full Rails Postgres/Redis illustration you can start from.)
4. Each developer copies that file to `profiles/<project>/<signal>.env` and
   fills in `PROJECT`, `PROJECT_REPO_PATH`, `RUBY_VERSION`, DB creds, any
   project-specific secrets.
5. `python -m payhorizon.cli up --profile profiles/<project>/<signal>.yaml`.

If the new project needs additional system packages or a non-stock Ruby
toolchain, prefer extending this Dockerfile (it's already fairly generous) or
creating a sibling template (e.g. `runtimes/django/`) rather than forking
per-project.

## When something breaks

| Symptom                                                        | First thing to check                                                                                   |
| -------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `bundle install` fails on a native gem                         | The required `lib*-dev` is missing from the Dockerfile. Add it (this is a Rails template; deps drift). |
| `db:test:prepare` says role does not exist                     | `DB_USER` / `DB_NAME` in the profile env don't match what the project's `database.yml` expects.        |
| RSpec hangs for minutes on first run                           | Cold autoload + migrations. Subsequent runs hit the bundle cache and are fast.                         |
| `doctor` fails on `rspec_gem_installed`                        | `bundle install` hasn't been run inside the runtime container yet.                                     |
| `doctor` fails on `postgres_reachable` / `redis_reachable`     | The runtime can't reach the sibling services. `docker compose ps` should show all 3 as `healthy`.      |
| `python -m payhorizon.cli up` errors with "env file not found" | Copy the matching `.env.example` to `.env` (in the same directory as the profile YAML) and fill it in. |
| `python -m payhorizon.cli up` errors with "runtime.framework"  | The profile's `runtime` block needs `framework: rails` (or whichever template under `runtimes/`).      |
