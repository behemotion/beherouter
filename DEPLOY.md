# DEPLOY — beherouter

> Runbook: what an operator runs today. This repo ships public artifacts (an
> image and a Helm chart) that any deployer can run, and it runs them itself:
> **the first-party deployment is `https://bh-beherouter.mezin.lu`**, in the
> homelab k3s cluster on the node dev-3, synced by ArgoCD from [`deploy/`](deploy/)
> (since 2026-12-14). The detailed reference, with every failure mode, is
> [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md); this file is the short path through it.

## Shape

| | |
|---|---|
| Artifacts | image `ghcr.io/behemotion/beherouter:<version>` (multi-arch, no leading `v`); chart `oci://ghcr.io/behemotion/charts/beherouter` |
| First-party deployment | homelab k3s cluster, tenant `behemotion`, node dev-3; ArgoCD app `behemotion-beherouter`, namespace `beherouter`, from [`deploy/kustomization.yaml`](deploy/kustomization.yaml) on `main` |
| First-party URL | `https://bh-beherouter.mezin.lu` (LAN only; Traefik terminates TLS with the homelab's wildcard certificate) |
| Other deployers | one podman host (`scripts/deploy.sh`) or a Kubernetes cluster (the chart) |
| App | port **47100** in the container (`beherouter serve --host 0.0.0.0 --port 47100`); Service port 80 in the cluster, `127.0.0.1:47100` on a podman host |
| DB | none — state is `registry.toml` (plus an optional read-only identity map) |
| Edge | first-party: Traefik routes by host and does **not** authenticate, so the gateway's own token check is the only boundary. Elsewhere: the deployer's reverse proxy is the per-client token boundary |

Port 47100 is beherouter's slot in the harness port registry
([CONVENTIONS §7](../docs/CONVENTIONS.md#7-service-packaging--deploy)), which
governs single-machine runs (a podman host, local development, tests).

## Prerequisites

- **First-party (dev-3):** `kubectl` with `~/.kube/behemotion.yaml` (namespace
  admin; the context has no default namespace, so always pass `-n beherouter`),
  and the tenant's operator manual, `~/Repo/INFRA/platform/AGENTS.md`. Read it
  before changing a manifest: it lists what the cluster refuses.
- **Podman host:** bash, podman, curl. A `registry.toml` and an env file
  (`KEY=value`, **no quoting** — a quoted token is a 401 that looks like a bad token).
  Files the gateway reads must be readable by **UID 1000** (the image's user).
- **Kubernetes:** helm 3 and a value for `secret.gatewayToken` (render refuses without it).
- Every `${VAR}` the registry names must exist **before** the entry ships: an unset
  or empty one is a `UsageError` at startup, i.e. a dead gateway, `/healthz` included.

## Deploy

### First-party — dev-3, through git

**A commit that changes `deploy/` on `main` is the deploy.** The Gitea mirror
picks it up within 10 minutes and ArgoCD syncs it within 2 more, with prune and
self-heal: a `kubectl edit` is reverted, and nothing is ever pushed to the
mirror. There is no `helm install` and no `kubectl apply` on this path.

- **Upgrade to a release:** nothing to do — the release workflow's last job
  commits the new chart version to `helmCharts[0].version` in
  `deploy/kustomization.yaml` (below). The chart's `appVersion` selects the
  image. By hand it is the same edit: `scripts/bump-deploy-pin.sh <chart version>`.
- **Change configuration or the registry:** edit [`deploy/values.yaml`](deploy/values.yaml).
  The chart's `registry-lint` hook Job runs first, as an ArgoCD PreSync hook; a
  registry that fails lint fails the sync and the running pod is untouched.
- **Check a change before pushing:** `kubectl kustomize --enable-helm deploy`
  renders exactly what ArgoCD applies. It leaves a `deploy/charts/` cache, which
  is gitignored.
- **Never** add a `Namespace` object, a `nodeSelector`, an `ingressClassName`, a
  `tls:` block, or a Service that is not `ClusterIP`. The cluster creates the
  namespace and pins every pod to dev-3 itself; Traefik ignores an Ingress that
  sets `ingressClassName`.

Two things to know about this cluster:

- **The client address is always the node's pod gateway** (`10.42.N.1`), never
  the real client. No registry rule, allow-list or identity check may depend on
  the client IP.
- **A stdio surface needs `allowPrivilegeEscalation` unset.** With the chart's
  `false`, these nodes block every signal inside a multi-process container, so a
  gateway with stdio children hangs with empty logs. `deploy/values.yaml` sets
  it to `null`, which removes it. Do not use `appArmorProfile: {type:
  Unconfined}` instead: the cluster's admission policy refuses the pod, and the
  sync then waits on the `registry-lint` hook Job (2026-12-21).
- **Check pods, not only the Deployment.** Admission runs on pods, so a
  server-side dry run of the Deployment passes a pod template the cluster will
  refuse. Dry-run a bare Pod made from the template.

#### First install (done once, 2026-12-14)

ArgoCD creates the namespace, so the Secret can only be made after the first
sync has started. That first sync fails on the missing Secret, which is expected.

```bash
export KUBECONFIG=~/.kube/behemotion.yaml
kubectl get ns beherouter                        # wait for ArgoCD to create it
kubectl -n beherouter create secret generic beherouter-gateway \
  --from-literal=BEHEROUTER_GATEWAY_TOKEN="$(openssl rand -hex 32)"
```

Then add `beherouter` to **both** namespace lists in the tenant's
`Behemotion/platform` repo (`deploy/traefik-values.yaml`) and push it. Not
before the namespace exists: the Traefik chart creates a Role there.

#### Private layers: the deploy keys

behesid and behecheck are private repositories. The init container
`fetch-private-layers` clones each at a pinned commit with a read-only GitHub
deploy key, from the Secret `beherouter-layer-deploy-keys` (one entry per repo,
named after it). No other container mounts the keys. To rotate one, or add a
layer (a new layer also needs a `fetch` and a `build` line in
`deploy/values.yaml`):

```bash
umask 077; d=$(mktemp -d); ssh-keygen -q -t ed25519 -N '' -C beherouter-dev3-readonly -f "$d/key"
gh api -X POST repos/behemotion/<repo>/keys -f title='beherouter on dev-3 (read-only)' \
  -f key="$(cat "$d/key.pub")" -F read_only=true
kubectl -n beherouter patch secret beherouter-layer-deploy-keys --type merge \
  -p "{\"data\":{\"<repo>\":\"$(base64 < "$d/key" | tr -d '\n')\"}}"
rm -r "$d"
```

Then delete the old key (`gh api repos/behemotion/<repo>/keys`). A key deleted
too early stops the next pod start, not the running one. To upgrade a layer,
change its commit id in `deploy/values.yaml`.

behesid is mounted with no model (`/opt/layers/behesid-model` is empty), so its
probe is `behesid_health`. When a model is served, change the probe to
`behesid_inspect`, which also proves the model loads.

### Single podman host — `scripts/deploy.sh`

```bash
scripts/deploy.sh --registry /srv/beherouter/registry.toml \
                  --env-file /srv/beherouter/.env --deep      # this checkout's version
scripts/deploy.sh --tag <version> --deep                      # a specific published release
scripts/deploy.sh --build --deep                              # build from this checkout
scripts/deploy.sh --dry-run ...                               # print every command, change nothing
```

Order: pull (or `--build`) → snapshot the registry → `registry-lint` **inside the
new image** with the env it will serve with → stop and keep the old container as
`<name>-previous` → start → verify `/healthz` (and `health --deep` with `--deep`)
→ on any failure, roll back to the previous container **and registry snapshot**.
Exit `0` deployed and verified, `1` failed (rolled back), `2` usage error.

A registry change means re-running `deploy.sh` (the container mounts a read-only
snapshot). `${file:}` secrets and the kill-switch state directory go in with
`--volume SRC:DST[:OPTS]`. Reboot survival: enable `podman-restart.service` once
(details: `docs/DEPLOYMENT.md` § Single-host deploy).

### Kubernetes — the chart

```bash
helm install beherouter oci://ghcr.io/behemotion/charts/beherouter \
  --namespace beherouter --create-namespace \
  --set-string secret.gatewayToken="$(openssl rand -hex 32)"
helm upgrade beherouter oci://ghcr.io/behemotion/charts/beherouter -f prod-values.yaml
```

The `registry-lint` gate is a pre-install/pre-upgrade hook Job (same image, env
and registry); `maxUnavailable: 0` keeps the previous revision serving. Options
worth knowing: `caBundle`, `plugins.install` / `plugins.indexes[]` /
`plugins.local`, `extraInitContainers` / `extraVolumes` / `extraVolumeMounts`, and
the opt-in `healthCronJob` (requires `healthCronJob.textfile.hostPath`). Values
reference: [`charts/beherouter/README.md`](charts/beherouter/README.md).

### Adding or removing a surface — three edits, not one

A `registry.toml` block, its reverse-proxy allow clause, and its token/credential
env line. Registry entry alone → unreachable (default-deny). Registry + env without
the proxy clause → it answers to another client's token. A stale proxy clause is
worse than a missing one. `beherouter plugin-config <surface> <plugin>` emits all
three; `beherouter registry-lint` checks the result offline.

### Publishing a release (maintainer)

Releases are tag-driven; the repo-local `/deploy` skill walks the same steps.

1. `main` clean and equal to `origin/main`; local gates green (`uv run ruff check
   src tests`, `uv run pytest -q`, `uv run beheaxi conformance "beherouter" --json`);
   the latest CI run on `main` green **including the `e2e` job**.
2. Release commit: `pyproject.toml` `version`, `charts/beherouter/Chart.yaml`
   `appVersion` **and** its packaging `version` (any template/values change bumps
   it; a published chart version is never overwritten), `CHANGELOG.md`
   `## [Unreleased]` → `## [X.Y.Z] - YYYY-MM-DD`, then `uv lock` (the diff must be
   the beherouter version line only). Patch bump by default; minor/major only on
   the owner's explicit ask.
3. `git tag vX.Y.Z && git push origin vX.Y.Z`. `.github/workflows/release.yml`
   runs `check → image → chart → deploy`: the full gate set on the tagged
   revision, the tag == `pyproject` == chart `appVersion` == `beherouter
   --version` gate, the image, the GitHub Release (body = the CHANGELOG
   section), the chart, then the deploy commit and, beside it, the `pypi` job:
   sdist + wheel to `pypi.org/project/beherouter` by trusted publishing.
4. Verify: `gh release view vX.Y.Z`; `uv pip install beherouter==X.Y.Z` in a
   fresh venv and `beherouter --version`; `helm show chart
   oci://ghcr.io/behemotion/charts/beherouter --version <chart version>`; the
   image manifest lists `amd64` and `arm64`.
5. The `deploy` job has committed `deploy: beherouter X.Y.Z (chart <version>)`
   to `main`: `git pull`, then § Verify once ArgoCD has synced (up to 12
   minutes). The job only moves the pin forward, so a tag on an older line
   deploys nothing. If the job failed, the release itself is complete — run
   `scripts/bump-deploy-pin.sh <chart version>`, commit and push.

One-time, before the first release that carries the `pypi` job: register a
PyPI **trusted publisher** for project `beherouter` (owner `behemotion`,
repository `beherouter`, workflow `release.yml`, environment `pypi`). Until the
project exists on PyPI, add it as a *pending* publisher (pypi.org → Your
account → Publishing); the first upload creates the project. Create the `pypi`
environment in the GitHub repository settings (no protection rules; it only
scopes the OIDC claim). A publisher covers one project name: beheaxi's does
not cover beherouter. If the job fails with `invalid-publisher`, fix the
fields and `gh run rerun <run-id> --failed`; the image, chart and deploy are
already done and are not repeated. A PyPI upload is permanent: a bad version
is yanked, never replaced, and the fix ships as the next patch.

A failed release: fix on `main`, delete the tag (`git push origin
:refs/tags/vX.Y.Z`, `git tag -d vX.Y.Z`), re-cut; if the chart already published,
the re-cut needs a new chart packaging version.

## Verify

First-party:

```bash
export KUBECONFIG=~/.kube/behemotion.yaml
kubectl -n beherouter get pods -o wide                   # Running, NODE dev-3
kubectl -n beherouter get deploy beherouter -o jsonpath='{.spec.template.spec.containers[0].image}'
curl -fsS https://bh-beherouter.mezin.lu/healthz         # {"status":"ok","surfaces":[...]}
```

ArgoCD's view (Synced and Healthy) is read with the token in
`~/.config/behemotion/argocd.env`: `GET /api/v1/applications/behemotion-beherouter`.

Any deployment:

```bash
curl -fsS https://<your-gateway>/healthz       # {"status":"ok","surfaces":[...]}
beherouter health --deep --json                # a real credentialed call per surface; exit 6 = a bad credential
beherouter health --deep --surface S --bearer-file - --json < token.txt   # the same, as a user
helm test beherouter                           # Kubernetes: asserts "status":"ok"
beheaxi conformance "beherouter"               # inside the image: 7/7
```

`/healthz` is HTTP 200 whenever the process is up; `"status": "degraded"` names
`failed` surfaces (and `needs_config_change` for configuration faults no longer
retried). It **cannot see a revoked credential** — schedule `health --deep
--textfile PATH` (`contrib/health-textfile/`, or the chart's `healthCronJob`).
Anything asserting `"status":"ok"` fails on a degraded gateway — intended.

## Rollback

No state to migrate: run the previous image against the previous registry.

```bash
git revert <deploy commit> && git push               # first-party: the only rollback. ArgoCD refuses its own while auto-sync is on
podman logs --tail 200 beherouter
scripts/deploy.sh --tag <previous version> --deep    # podman (also automatic on a failed verify)
helm rollback beherouter                             # a Kubernetes deployer's own release
```

## Configuration & secrets

| Env var | Purpose | Where the value lives |
|---|---|---|
| `BEHEROUTER_GATEWAY_TOKEN` | shared bearer the gateway checks (required unless `AUTH_MODE=oidc`) | first-party: Secret `beherouter-gateway` in namespace `beherouter`, created with `kubectl`, never in git. Elsewhere: deployer's secret store → `--env-file` / chart `secret.gatewayToken` |
| `BEHEROUTER_REGISTRY` | path to `registry.toml` | deploy config |
| `BEHEROUTER_PUBLIC_URL` | published origin used by `client-config` | deploy config |
| `BEHEROUTER_<SURFACE>_API_KEY` (and other backend credentials) | referenced from the registry as `${VAR}` or `${file:/path}` | secret store → env / mounted file / chart `secret.env` |
| `BEHEROUTER_AUTH_MODE`, `BEHEROUTER_OIDC_ISSUER`, `_AUDIENCE`, `_JWKS_URI`, `_REQUIRED_SCOPES`, `_ROLES_CLAIM` | inbound identity (`shared` \| `oidc` \| `both`) | deploy config |
| `BEHEROUTER_IDENTITY_MAP` | read-only identity map for `lookup` surfaces | mounted file |
| `BEHEROUTER_ATTACH_TIMEOUT_S`, `BEHEROUTER_CALL_TIMEOUT_S` | attach bound (default 30 s) / per-call bound (unset = none) | deploy config |
| `BEHEROUTER_REGISTRY_WATCH_S`, `BEHEROUTER_RELOAD_DRAIN_S` | registry polling / drain (default 30 s) | deploy config |
| `BEHEROUTER_ADMIN_TOKEN`, `BEHEROUTER_ADMIN_ROLE` | enable the admin API; the token must differ from the gateway token | secret store |
| `BEHEROUTER_KILLSWITCH_PATH` | kill-switch state file (writable directory) | mounted volume |
| `BEHEROUTER_LOG_FORMAT`, `BEHEROUTER_AUDIT`, `BEHEROUTER_AUDIT_CLAIMS` | log shape, audit line on/off, extra audit claims | deploy config |

First-party backend credentials follow the same rule as the gateway token: a
key in a Secret made with `kubectl`, referenced from `deploy/values.yaml`
through `extraEnv` (`valueFrom.secretKeyRef`), and created **before** the commit
that mounts the surface. Read the gateway token back with
`kubectl -n beherouter get secret beherouter-gateway -o jsonpath='{.data.BEHEROUTER_GATEWAY_TOKEN}' | base64 -d`.

No secret is ever written into `registry.toml`; it carries only placeholders.
Never name a backend credential `BEHEROUTER_<SURFACE>_TOKEN` — that is the
client's gateway bearer in `client-config` output (`registry-lint` warns).
Full table: `docs/DEPLOYMENT.md` § Configuration.

## Ops

- **Logs:** `kubectl -n beherouter logs deploy/beherouter` (first-party, JSON) /
  `podman logs beherouter`. One JSON
  audit line per call on `beherouter.audit` (never arguments, never a token).
- **Reload** (re-attaches changed surfaces only): `kill -HUP`, `POST /admin/reload`,
  or `BEHEROUTER_REGISTRY_WATCH_S`. A changed surface whose new app fails keeps
  serving its old one (`/healthz` `reload_failed`); a registry failing lint changes
  nothing (`last_reload`). Gateway-wide env is restart-only.
- **Kill switch / admin API:** routes under `/admin` (listed in `CONNECTIONS.md`
  and `docs/DEPLOYMENT.md` § Admin API). Allow `/admin` at the proxy from the admin
  network only. The kill switch never degrades `status` — alert on `disabled`.
- **Metrics:** `GET /metrics` (unauthenticated, counters only; reset on restart —
  use `rate()`/`increase()`). Series and error `reason` vocabulary:
  `docs/DEPLOYMENT.md` § Logs, audit and metrics.
- **Troubleshooting:** `docs/DEPLOYMENT.md` § Appendix — failure modes worth
  knowing before you hit them.
