# `runtimes/` — framework runtime templates

Docker Compose stacks keyed by **`runtime.framework`** in a profile. Each
subfolder is one **framework** (e.g. Rails); the same template serves every
project of that stack. Project-specific paths, versions, DB creds, and secrets
live in **`profiles/<project>/<signal>.env`**, not under `runtimes/`.

```text
runtimes/
  rails/           # Ruby + Postgres + Redis (any Rails app via env)
  <framework>/     # add more templates alongside; same general shape
```

Bring up / tear down (resolves env and repo path for you):

```bash
python -m payhorizon.cli up   --profile profiles/<project>/<signal>.yaml
python -m payhorizon.cli down --profile profiles/<project>/<signal>.yaml
```

Tracked env skeleton: **`profiles/<project>/<signal>.env.example`**. Local
**`*.env`** is gitignored.

---

## Template layout (`runtimes/<framework>/`)

| File                 | Role                                                                                                                                                               |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Dockerfile`         | Runtime image: language + deps. Per-project **`ARG`** for language version. **`WORKDIR /workspace`**, **`CMD ["sleep", "infinity"]`** so `docker exec` can attach. |
| `docker-compose.yml` | Long-lived **`runtime`** service, sidecars (e.g. Postgres, Redis), dep-cache volume, bind-mount for **`PROJECT_REPO_PATH`**. Values from the profile **`.env`**.   |
| `README.md`          | Framework-specific notes and probes.                                                                                                                               |

---

## Profile pairing (`profiles/<project>/`)

| File                   | Role                                                                                                                            |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `<signal>.yaml`        | **`runtime.framework`** selects `runtimes/<framework>/`. **`runtime.container`** must match **`payhorizon-<PROJECT>-runtime`**. |
| `<signal>.env.example` | Documents required env vars (track in Git).                                                                                     |
| `<signal>.env`         | **`PROJECT`**, **`PROJECT_REPO_PATH`**, language version, DB, secrets (local only).                                             |

**Naming (typical pattern):**

- Compose project: `payhorizon-${PROJECT}`
- Containers: `payhorizon-${PROJECT}-<service>` (e.g. `payhorizon-acme-runtime`)
- Image: `payhorizon/${PROJECT}-runtime:${<LANG>_VERSION}`

**`PROJECT_REPO_PATH`** is shared across templates so bind-mounts and
**`payhorizon up`** stay consistent with **`doctor`** / **`scan`**.

---

## Add a project (reuse an existing template)

1. `profiles/<project>/` with `<signal>.yaml` pointing at the framework and
   **`payhorizon-<project>-runtime`**.
2. Copy an **`.env.example`** (e.g. from
   **`profiles/mastodon/changed_tests.env.example`**), adjust for the team,
   commit **`*.env.example`**.
3. Each machine: copy to **`.env`**, set **`PROJECT`**, **`PROJECT_REPO_PATH`**,
   versions, DB.
4. **`payhorizon up`** → **`payhorizon doctor`** → **`payhorizon scan`**.

No new files under **`runtimes/`** unless the stack itself changes.

---

## Add a new framework template

1. **`cp -r runtimes/rails runtimes/<framework>`** (or start fresh with the same
   conventions).
2. Adjust base image, packages, and sidecars in Dockerfile / compose.
3. Keep: **`${PROJECT}`**, **`${PROJECT_REPO_PATH}`**, **`${<LANG>_VERSION}`**,
   dep-cache volume, **`/workspace`**, long-lived **`runtime`**.
4. Document env vars in **`runtimes/<framework>/README.md`** and add a tracked
   **`profiles/<project>/<signal>.env.example`** for adopters.
