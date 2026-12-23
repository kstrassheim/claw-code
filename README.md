<img src="logo-app/claw-code-192.png" alt="" align="left" width="84" height="84" hspace="14">

# claw-code

Autonomous coding agent powered by OpenClaw, deployed on AKS.

<br clear="left">

## Architecture

```
claw-code/
├── main.tf                  # Terraform: AKS cluster, ACR, PV storage, Sealed Secrets, NetworkPolicies
├── variables.tf             # Terraform variables
├── terraform.tfvars          # Dev environment values
├── builder/
│   ├── Dockerfile                  # Custom openclaw image (all coding features, no astrology)
│   ├── heartbeat-issue-tick.py     # Issue-watcher planner (see Autonomous issue watcher)
│   ├── cron-issue-spawn.sh         # Issue-watcher Job-spawner (see Autonomous issue watcher)
│   ├── k8s-mcp/                    # kubectl MCP
│   ├── azure-mcp/                  # az CLI MCP
│   ├── aws-mcp/                    # AWS CLI MCP
│   ├── gcp-mcp/                    # gcloud MCP
│   ├── alicloud-mcp/               # aliyun CLI MCP
│   ├── debug-mcp/                  # Node CDP debugger MCP
│   └── entra-totp/                 # TOTP generator for Entra MFA
├── k8s/
│   ├── 000-namespace-and-config.yaml  # Namespace
│   ├── 005-pvc.yaml                   # PVC for openclaw workspace
│   ├── 010-openclaw-config.yaml       # Config template + render-config script + RBAC
│   ├── 020-deployment.yaml            # Deployment + ServiceAccount + Role/Binding
│   ├── 030-service.yaml               # ClusterIP service
│   ├── 040-networkpolicy.yaml         # default-deny + allow-dns
│   ├── 050-issue-watcher.yaml         # Issue-watcher CronJob + RBAC + chat skill
│   └── tools/                         # Per-tool TOOLS-*.md (assembled into the claw-code-tools-md ConfigMap at deploy, written into AGENTS.md at pod start)
└── .github/workflows/
    ├── validate.yml      # On PR to main: check secrets, tofu plan, docker build (no push)
    ├── deploy.yml        # On push to main: tofu apply, then (image build ∥ apply secrets), kubectl apply, rollout
    └── codeql.yml        # JS security scan
```

Secrets are not stored in the repo — the deploy's `apply-secrets` job reads
GitHub Actions secrets (per the `dev` environment) and applies a plain
Kubernetes Secret straight to the cluster via `kubectl apply -f -` (the
manifest never touches disk or git). It runs on every deploy, after
`tofu-apply` and in parallel with the image build.

---

## Prerequisites

### Azure (one-time human setup)

1. **Resource Group** `claw-code` must exist:
   ```bash
   az group create --name claw-code --location westeurope
   ```

2. **User-Assigned Managed Identity** for GitHub Actions OIDC:
   ```bash
   az identity create --name deploy-claw-code --resource-group claw-code
   ```
   Note the `clientId` for `AZURE_CLIENT_ID`.

3. **Federated Credentials** on the identity:
   - Azure Portal → Entra ID → App registrations → find your MI → Certificates & secrets → Federated credentials
   - Add credential:
     - **Trusted entity**: GitHub Actions
     - **Organization**: `kstrassheim`
     - **Repository**: `claw-code`
     - **Environment**: `dev` (or `All environments`)
     - **Audience**: `api://AzureADTokenExchange`

4. **Role assignments** on the identity:
   ```bash
   MI_PRINCIPAL_ID=$(az identity show --name deploy-claw-code --resource-group claw-code --query principalId -o tsv)
   RG_ID=$(az group show --name claw-code --query id -o tsv)

   az role assignment create --role "Contributor" --assignee-object-id $MI_PRINCIPAL_ID --scope $RG_ID
   az role assignment create --role "Storage Account Contributor" --assignee-object-id $MI_PRINCIPAL_ID --scope $RG_ID
   ```

5. **State storage access.** The state lives in the `mytofustates` account,
   which is in a *different* resource group, so the grants above do not reach
   it. Without this, `tofu init` fails with `AuthorizationPermissionMismatch`
   while listing blobs:
   ```bash
   SA_ID=$(az storage account show --name mytofustates --query id -o tsv)
   az role assignment create --role "Storage Blob Data Contributor" \
     --assignee-object-id $MI_PRINCIPAL_ID --assignee-principal-type ServicePrincipal \
     --scope "$SA_ID"
   ```

6. **Key Vault access for the state encryption key.** The state is encrypted
   with the RSA key named `claw-code` in `kv-mytofustates`, and the deploy
   identity authenticates to it as itself — so it needs crypto rights on that
   key. The vault is RBAC-enabled and lives in a different resource group, so
   the grants above do not reach it:
   ```bash
   KEY_ID=$(az keyvault key show --vault-name kv-mytofustates --name claw-code --query key.kid -o tsv)
   KEY_SCOPE="/subscriptions/<sub>/resourceGroups/terraform/providers/Microsoft.KeyVault/vaults/kv-mytofustates/keys/claw-code"
   az role assignment create --role "Key Vault Crypto User" \
     --assignee-object-id $MI_PRINCIPAL_ID --assignee-principal-type ServicePrincipal \
     --scope "$KEY_SCOPE"
   ```

7. **OpenTofu state** already exists:
   - Account: `mytofustates`
   - Container: `claw-code`
   - Key: `dev.tfstate`

### GitHub Secrets

Set under `Settings → Environments → dev → Environment secrets` (the
deploy/validate workflows scope to `environment: dev`, so repo-level
secrets won't resolve).

| Secret | Required | Description |
|--------|----------|-------------|
| `AZURE_CLIENT_ID` | Yes | Client ID of the deploy-managed identity |
| `AZURE_TENANT_ID` | Yes | Entra tenant ID |
| `AZURE_SUBSCRIPTION_ID` | Yes | Subscription ID |
| `MINIMAX_API_KEY` | One of these two | MiniMax API key — drives the default model, MiniMax M3.1 Flash. See below |
| `MISTRAL_API_KEY` | One of these two | Mistral API key — see below |
| `MOONSHOT_API_KEY` | Optional | Kimi Coding API key — chat fallback. See below |
| `BOT_GITHUB_TOKEN` | Yes | Bot account PAT for autonomous git/github work |
| `TELEGRAM_BOT_TOKEN` | Optional | Telegram bot token if the channel is enabled |

> Note on `BOT_GITHUB_TOKEN`: GitHub Actions reserves `secrets.GITHUB_TOKEN`
> for the auto-generated per-workflow token. We use `BOT_GITHUB_TOKEN`
> for the long-lived bot PAT and seal it into the cluster under the
> `GITHUB_TOKEN` k8s secret key that openclaw expects.

**At least one of `MISTRAL_API_KEY` / `MINIMAX_API_KEY` is required.**
Both the `validate` and `deploy` workflows have a `check-llm-secrets`
job that fails when neither is set — PR won't merge, deploy won't run.

### Getting the LLM API keys

#### Mistral (Experimental tier)

1. Go to [console.mistral.ai](https://console.mistral.ai/) and sign up
   (email or Google/GitHub OAuth).
2. The free **Experimental** plan is selected by default — it includes
   access to all production models (Mistral Large, Medium 3.5, Pixtral,
   Codestral) at experimental rate limits. No credit card needed for the
   tier; you can upgrade to a paid plan later if you hit the limits.
3. Navigate to `Workspace → API Keys` (or
   [console.mistral.ai/api-keys](https://console.mistral.ai/api-keys/)).
4. Click `Create new key`, give it a name (e.g. `claw-code`), and copy
   the token — it's only shown once.
5. Paste into `MISTRAL_API_KEY` under the `dev` GitHub environment.

#### MiniMax (Starter tier)

1. Go to [platform.minimax.io](https://platform.minimax.io/) and sign up
   (email or Google).
2. The **Starter** plan is the default free tier — gives you access to
   `MiniMax-M2.7` (the reasoning/coding model claw-code uses) with a
   monthly token quota. No credit card required.
3. Navigate to `Account → API Keys` and click `Create API Key`.
4. Copy the token (only shown once) and paste it into
   `MINIMAX_API_KEY` under the `dev` GitHub environment.

Whichever one(s) you set will be reflected in the openclaw config at the
next pod restart — see the **LLMs** section below for the routing
matrix.

---

## Stage 1: OpenTofu (Infrastructure)

### What gets deployed

| Resource | Purpose |
|---|---|
| AKS cluster (1× Standard_D2pds_v5, arm64, 2 vCPU / 8 GiB) | K8s cluster |
| Azure Container Registry (`clwcodecodevdev2`, Basic SKU) | Hosts the custom openclaw image |
| Azure Storage Account (`clwcodecodev`) | Backs the openclaw workspace PVC |
| Default-deny NetworkPolicies + DNS/HTTPS allow rules | Pure `kubernetes_network_policy_v1`, no controller required |
| Role assignments: AcrPull on the deploy MI + AKS kubelet identity | Required so both CI and the cluster can read the registry |

### OpenTofu workflow

- **PR to `main`**: `validate.yml` runs `tofu init/validate/plan` and posts a summary; nothing is applied.
- **Merge to `main`**: `deploy.yml` runs `tofu apply -auto-approve` as its first job, then builds + pushes the image, then `kubectl apply -f k8s/`, then rolls the openclaw deployment.

### OpenTofu variables

| Variable | Default | Description |
|---|---|---|
| `env` | `dev` | Environment name |
| `cluster_name` | `claw-code-aks` | AKS cluster name |
| `location` | `westeurope` | Azure region |
| `node_size` | `Standard_D2pds_v5` | arm64 VM (2 vCPU, 8 GiB) — matches the `linux/arm64` image build target |
| `node_count` | `1` | Number of nodes |
| `storage_account_name` | `clwcodecodev` | Globally unique storage account name |
| `namespace` | `openclaw` | K8s namespace |
| `aks_admin_group_name` | `claw-code-aks-admin` | Display name of the Entra group granted `Azure Kubernetes Service RBAC Cluster Admin` on the cluster scope |
| `unique_suffix` | `dev1` | Appended to globally-unique resource names (ACR, storage account) |

---

### Why OpenTofu, and what that forbids

This project is **OpenTofu only**. Two things in `backend.tf` are OpenTofu
features that HashiCorp Terraform cannot parse at all:

- `container_name = var.app_name` — a variable in the backend block, resolved
  by early evaluation at `tofu init`, before state exists.
- the `encryption` block, which wraps the state with the RSA key named
  `claw-code` in the `kv-mytofustates` Key Vault.

Running `terraform` here fails on the configuration, and even if it parsed it
could not decrypt the state. Use `tofu`. CI does the same, via
`opentofu/setup-opentofu` pinned to `TOFU_VERSION` in `/VERSIONS`.

The one thing still spelled `terraform` is the **Azure resource group** that
holds the state storage account. That is a resource name, not a tool.

> **State is encrypted from the first apply.** There is no plaintext state to
> migrate and no decryption fallback: a state that reverted to plaintext is
> rejected rather than quietly accepted.

## When the image is rebuilt — and when it is not

The deploy publishes the image under `OPENCLAW_VERSION` from `/VERSIONS`, and
skips the build entirely when that tag is already in ACR. Most merges change
manifests, workflows or documentation and not the image; rebuilding ~1.8&nbsp;GB
of toolchain to publish an identical layer set costs the better part of twenty
minutes for nothing.

That makes one rule, and it applies to any agent or person working here:

| You changed | Bump `OPENCLAW_VERSION`? | How it reaches the cluster |
| --- | --- | --- |
| a script under `builder/` (`*.py`, `*.sh`, `forge-cli`…) | **No** | ConfigMap → next tick |
| `builder/Dockerfile` | **Yes** | nothing else rebuilds the image |
| a pin in `/VERSIONS` (a CLI, an MCP server, a scanner) | **Yes** | same |
| a **new** file under `builder/` | **Yes**, unless you also add it to `builder/kustomization.yaml` | see below |
| `k8s/*.yaml` manifests | No | applied directly by the deploy |
| `.github/workflows/*` | No | read per run |
| `README.md` or other documentation | No | — |

### Why script edits need no bump

Everything under `builder/` ships **twice**: baked into the image, and
generated into ConfigMaps that the deploy applies. Both halves are projected
into one directory at `/opt/claw-scripts`, and `PATH` and `PYTHONPATH` name
that directory **first** — ahead of `/usr/local/bin`, where the image's copies
live.

That ordering is the whole mechanism, and it decides the failure mode too:

- **Edit → live without a rebuild.** The next tick runs the new code.
- **A failed mount degrades to stale, never to missing.** The image's copy is
  still there, so the pod cannot end up without a script.
- **A ConfigMap can add a file the image does not have** — useful for a brand
  new script; the image catches up at the next bump.

> **The trap.** Adding a file does not put it in a ConfigMap automatically. Add
> the `COPY` to the Dockerfile *and* the entry to `builder/kustomization.yaml`,
> or it ships only in the image and every later edit to it needs a bump.

Leave it alone and the deploy reuses what is already in ACR — correctly,
because nothing said otherwise. Bump the trailing `.N` for an ordinary change.

## Stage 2: Custom Docker Image

### What's included

✅ VSCode (code-server)
✅ Azure CLI + azure-mcp
✅ AWS CLI v2 + aws-mcp
✅ Google Cloud CLI + gcp-mcp
✅ Alibaba Cloud CLI + alicloud-mcp
✅ kubectl + k8s-mcp
✅ Terraform CLI + terraform-mcp-server
✅ GitHub CLI + github-mcp-server
✅ Chromium (browser automation for Entra login)
✅ podman (rootless, vfs storage)
✅ code-server (full VSCode-in-the-browser)
✅ debug-mcp (Node CDP debugger)

### Building the image

The normal path is **CI-driven** — `deploy.yml`'s `build-and-push-image`
job builds and pushes on every merge to `main`:

1. Mirror `ghcr.io/openclaw/openclaw:<VERSIONS/OPENCLAW_UPSTREAM>` into
   our ACR as `openclaw/openclaw-base:<tag>` (idempotent via
   `az acr import`).
2. `docker buildx build --platform linux/arm64` against `builder/`.
3. Push `:latest` and `:<short_sha>` to
   `clwcodecodevdev2.azurecr.io/openclaw/claw-code`.

The Deployment references the **immutable** `:<OPENCLAW_VERSION>` tag with
`imagePullPolicy: IfNotPresent`, substituted into the manifest at deploy time.
Bumping `OPENCLAW_VERSION` changes the pod template, so `kubectl apply` rolls
the pod on its own; leaving it alone means the node reuses the image it already
has instead of re-pulling ~1.8 GB.

There is deliberately no `kubectl rollout restart` in the deploy. The pod also
carries `checksum/scripts` and `checksum/tools-md` annotations covering the
ConfigMaps it mounts, so a deploy re-rolls exactly when the image, the shipped
scripts, or the tools docs changed — and does nothing, in seconds, when none of
them did.

To build locally for testing (arm64 host or buildx multi-platform):

```bash
cd builder/
docker buildx build --platform linux/arm64 \
  --build-arg BASE_IMAGE=clwcodecodevdev2.azurecr.io/openclaw/openclaw-base:$(grep '^OPENCLAW_UPSTREAM=' ../VERSIONS | cut -d= -f2) \
  -t clwcodecodevdev2.azurecr.io/openclaw/claw-code:dev .
```

`az acr login --name clwcodecodevdev2` first if you want to push to ACR
from your workstation.

---

## LLMs

The canonical config lives in [k8s/010-openclaw-config.yaml](k8s/010-openclaw-config.yaml)
as a single template (`openclaw-config-template` ConfigMap). At pod start an
init container `render-config` decides which providers stay in based on which
API keys are present in `openclaw-secrets`. **Both keys are optional, but at
least one must be set** — if neither is, the init container fails and the pod
won't start (loud-fail beats a silent misconfig).

Resulting routing based on which keys are set. The primary is also the
**runners' baseline** (`runner-model.default`): every runner key nobody set
with `agent-models` runs on it.

| `MINIMAX_API_KEY` | `MOONSHOT_API_KEY` | `MISTRAL_API_KEY` | Primary (chat + runners) | Image model |
|---|---|---|---|---|
| ✓ | any | any | **MiniMax M3.1 Flash** | MiniMax M3.1 Flash |
| ✗ | ✓ | ✓ | Kimi K3 | Kimi K3 |
| ✗ | ✗ | ✓ | Mistral Large | Mistral Medium |
| ✗ | any | ✗ | — | `check-llm-secrets` fails the PR / deploy; the init container also fail-fasts without any key |

The chat (not the runners) fails over along `model.fallbacks`: MiniMax M4
first, then M3, then whichever of Kimi and Mistral still has a key. A story can be
pinned to one model with a label — see the planning section.

How the render works (see `010-openclaw-config.yaml` and the
`render-config` init container in `020-deployment.yaml`):

1. **`fix-perms`** init container runs as root, `chown`s and `chmod`s
   the openclaw PVC so the unprivileged `node` user (uid 1000) can
   write to it.
2. **`render-config`** init container reads the template from the
   `openclaw-config-template` ConfigMap, then uses `node` (jq isn't in
   the base image yet) to strip provider blocks whose API key env var
   is empty/unset. The rendered config is **merged with the runtime
   state** that openclaw itself persists (gateway auth token, paired
   command owners, channel state) and written to
   `/home/node/.openclaw/openclaw.json` on the PVC.
3. Main container starts and reads its config from that file. We do
   **not** rely on `envFrom` of the rendered ConfigMap — `envFrom` skips
   keys with dots (`openclaw.json`), so that path silently no-op'd.
4. RBAC is the tightly-scoped `openclaw-config-writer` Role on the
   `openclaw` ServiceAccount — get/patch/update/create on only the
   `openclaw-config` ConfigMap. The ConfigMap is still updated by the
   init script for debuggability (`kubectl get cm openclaw-config -o yaml`).

To toggle a provider on or off: add or remove the matching
`MISTRAL_API_KEY` / `MINIMAX_API_KEY` GitHub Actions secret. The
deploy's `apply-secrets` job writes it into `claw-code-secrets`, the next pod
restart re-runs the render, and the config tracks the new state.

---

## Autonomous issue watcher

The cluster runs a `*/5 * * * *` CronJob in `claw-code` that
auto-fixes any GitHub issue assigned to the bot account. Each fixer
is an `openclaw agent --local` Node.js **subprocess spawned inside
the running claw-code pod**, not a separate Pod — so it inherits
the main pod's network, secrets, MCP servers, plugin registry, and
config by construction.

```
       CronJob issue-watcher           (own pod, every 5 min)
              |
       cron-issue-spawn (bash)
              |
       heartbeat-issue-tick (python)
       |                       \
GET /issues?filter=assigned     `kubectl exec claw-code-pod -- ls .fixer-locks/`
       \                       /
        \                     /
         decide toSpawn list  ←  cap at 1 active fixer per repo
                  |
        for each toSpawn entry:
        kubectl exec claw-code-pod -- nohup fixer-runner repo n url title &
                  |    (subprocess inside the claw-code container)
                  v
       fixer-runner:
         mkdir lock at ~/.openclaw/.fixer-locks/<owner>__<name>/
         clone-or-update ~/.openclaw/projects/<owner>/<name>/
         git checkout -b issue-<n>-fix
         openclaw agent --local --message "Fix issue …"
            → commit → push → open PR
         trap: rm -rf lock on exit
```

- **Concurrency ledger**: lock directories at
  `~/.openclaw/.fixer-locks/<owner>__<name>/` inside the claw-code
  pod. `mkdir` is atomic on local filesystems — the first runner
  that asks wins, everyone else exits fast. **Max 1 fixer per
  repo**, because the shared on-disk checkout can't be safely
  raced. Issues queued for a busy repo wait for the next tick.
- **Shared persistent checkout**: each repo has one working tree
  under `~/.openclaw/projects/<owner>/<name>/` on the claw-code
  PVC. Survives pod restarts, so the agent benefits from a warm
  `.git`, cached `node_modules`, etc.
- **TTL**: each fixer subprocess is bounded by the agent's
  `--timeout 3500` flag (~58 min). Stale locks older than 1h
  (planner-checked on every tick) are ignored, so a crashed fixer
  doesn't permanently hold a repo.
- **Coding agent**: same Node.js runtime as the chat bot, same
  rendered `~/.openclaw/openclaw.json` (MiniMax M3.1 Flash primary,
  MiniMax M4, MiniMax M3, Kimi K3 and Mistral Large as chat fallbacks), same MCP
  servers and skills.

The watcher CronJob, its service account, RBAC (the cron pod needs
`pods/exec` on the claw-code deployment's pods), and the chat-skill
ConfigMap are all in
[`k8s/050-issue-watcher.yaml`](k8s/050-issue-watcher.yaml).

### Controlling it from chat

The same manifest ships a `developer` skill (mounted at
`~/.openclaw/workspace/skills/developer/SKILL.md` via subPath
ConfigMap). The bot picks the skill up at session start and
recognises plain-text triggers:

| You type | What runs |
|---|---|
| `developer status` | `kubectl get cronjob issue-watcher -o jsonpath=…` |
| `developer start` | `kubectl patch cronjob issue-watcher … suspend:false` |
| `developer stop`  | `kubectl patch … suspend:true` AND `pkill -f 'openclaw agent --local'` AND `rm -rf $HOME/.openclaw/.fixer-locks/*` |
| `developer list`  | `ls $HOME/.openclaw/.fixer-locks/` (one line per active repo) |
| `developer logs <repo>#<n>` | `tail $HOME/.openclaw/fixer-logs/<owner>_<name>-<n>.log` |
| `developer kill`  | the second half of `stop` only — terminates in-flight fixers without suspending the CronJob |

The chat-facing skill name is `developer`; the underlying CronJob is
still called `issue-watcher` (and the lock dir is still
`.fixer-locks/`) — those are infrastructure names below the chat
surface.

`developer stop` deliberately kills in-flight subprocesses too —
partial work is discarded, because the user's intent on "stop" is
"stop coding work right now", not "finish what's in progress".

`spec.suspend` is *deliberately absent* from the CronJob manifest
(K8s defaults it to `false`). The deploy workflow re-applies the
manifest on every push to `main`, so if we set `suspend: false` in
git, every deploy would override a chat-driven `developer stop`. With
the field unmanaged, runtime patches survive.

### Merge policy

The fixer's rule 7 is **default-allow merge**: once required CI is
green on the PR, the agent calls `merge_pull_request` itself and
the wrapper closes the issue. To opt a single issue out, put one
of `do not merge`, `don't merge`, `leave for review`, `manual
review only`, `no auto-merge`, or `hold for approval` somewhere in
the issue body — the fixer parses for those before merging.

Rule 12 forbids the agent from weakening any quality gate to get
CI green: no lowering coverage thresholds, no skipping/`xit`-ing
failing tests, no `// eslint-disable` / `@ts-ignore`, and no
editing `.github/workflows/**` to make a gate non-fatal (no
`|| true`, no `--check-coverage=false`, no
`continue-on-error: true`). Reaching that situation is a rule-5
LAST-RESORT — the agent comments on the issue with the concrete
numbers and waits for direction.

When CI on the PR is red, the wrapper pre-fetches the failing
job's log via the GitHub API and injects a condensed excerpt into
the agent's initial prompt under a `## Failing CI excerpt`
heading, so the agent diagnoses the actual error message instead
of guessing from the workflow YAML or asking the user to paste the
log.

### Disabling permanently

Suspend the CronJob via `developer stop` (or
`kubectl patch ... suspend:true`) and don't unsuspend it. To drop
it entirely, delete `050-issue-watcher.yaml` from `k8s/` and
merge — the next deploy will `kubectl apply -f k8s/` without it,
but the existing CronJob + RBAC resources will linger (no garbage
collection without ArgoCD). Clean those up manually with
`kubectl delete -f` against an old copy of the file or by resource
name.

### Editing the chat skill

The skill body lives inline in `k8s/050-issue-watcher.yaml`'s
ConfigMap. Edit, push, the next deploy re-applies the ConfigMap.
Then `kubectl rollout restart deployment/claw-code -n claw-code`
once so the subPath mount picks up the new content (subPath
ConfigMap mounts don't reload live).

---

## Autonomous deployment tester

A sibling CronJob `tester` (`*/10 * * * *`) watches the
default-branch HEAD of every repo the bot collaborates on. On each
tick, for any repo whose current HEAD differs from the last-tested
SHA on disk, it spawns a `tester-runner` subprocess inside the
claw-code pod — same pattern as the fixer, with a separate lock
directory (`~/.openclaw/.tester-locks/<owner>__<name>/`) so the two
subsystems never block each other.

The tester is the **inverse** of the fixer:

| | fixer (`developer`) | tester |
|---|---|---|
| Source of work | GitHub issues assigned to the bot | new default-branch HEAD |
| Mutation rights | branches + commits + PR + merge | none — no commits, no git push |
| Exit signal | PR merged / issue closed | issue staged + run summary |

Per-run flow:

1. **Pipeline check** — `github__list_workflow_runs` on the tested
   commit. Zero runs is treated as "workflows not configured for
   this push event", not a failure (the agent must not attribute
   sibling-commit CI to the tested SHA).
2. **Find a deployed URL** — search the local checkout (workflows,
   terraform, README, k8s manifests). Prefers `dev` env URLs.
3. **Browser open + autonomous Entra login** — uses the browser
   plugin (with per-tester `BROWSER_PROFILE` isolation) and the
   `ENTRA_USERNAME` / `ENTRA_PASSWORD` / `entra-totp` helpers to
   complete MSAL sign-in end-to-end with zero user interaction.
4. **Exercise the page** — navigate routes, fill forms, watch
   console + network. Distinct error classes get a draft each.
5. **Finalize** — print one summary line and the literal sentinel
   `TESTER_DONE <head_sha>`. The wrapper's sentinel watcher pkills
   the agent ~10s later and proceeds to issue creation.

Drafts staged during the run live in
`~/.openclaw/tester-drafts/<owner>__<name>-<sha>/` as one JSON file
each. The wrapper reads them after the agent exits, uploads any
referenced screenshots, and creates the GitHub issues with the
right assignee — `BOT` for code-fixable findings (auto-routed back
to the fixer subsystem), `OWNER` for things only a human can address
(infrastructure access denied, missing credentials, etc.).

Screenshots are uploaded to an orphan branch `tester-screenshots`
in the same repo (one folder per `<sha>`) and embedded inline in
the issue body via `raw.githubusercontent.com/.../tester-screenshots/...`
URLs. The branch is auto-created on first use and shares no history
with `main`.

On completion the wrapper posts the run summary as a GitHub commit
comment **and** sends it to Telegram via
`openclaw message send --channel telegram` (chat id resolved from
`commands.ownerAllowFrom` in the openclaw state file — no
hardcoded identity in the prompt or wrapper).

The full CronJob + chat skill for the tester is in
[`k8s/051-tester.yaml`](k8s/051-tester.yaml). Chat triggers mirror
the developer skill: `tester status`, `tester start`, `tester
stop`, `tester list`, `tester logs <repo>`, `tester last <repo>`.

---

## The permission boundary

All three autonomous subsystems discover their own work from account-wide
queries — issues assigned to the bot, pull requests it is asked to review,
repositories it collaborates on. Without a second gate, **anyone who can
assign the bot an issue can put it to work on any repository it can see**.

`~/.openclaw/projects-allowed.list` on the workspace volume is that gate.
Being assigned something is how a person *asks*; this list is where the owner
*answers*. Every planner and every runner re-checks it, and it is read fresh
on each tick, so a revoke takes effect within one tick without a redeploy.

Manage it from chat (the `projects` skill) or with the CLI:

```
project-allow list
project-allow add https://github.com/owner/repo --actor you
project-allow revoke owner/repo --actor you
project-allow check owner/repo          # exit 2 = not permitted
```

It **fails closed**: an unreadable or missing list permits nothing. `check`
and `bootstrap` make no network call at all, so a GitHub outage can never
become a permission decision, and the init container that seeds the list on
first boot never overwrites an existing one — otherwise a revoke would last
only until the next deploy.

## Issue status on a platform with two states

The solver needs five answers to "what is happening to this issue?", because
each leads somewhere different on the next tick. GitHub issues have `open` and
`closed`. The mapping:

| Status | How it is stored |
|---|---|
| To do | open, no status label (the default) |
| In progress | open, `status::in-progress` |
| Done | closed, `state_reason=completed` |
| Won't do | closed, `state_reason=not_planned` + `status::wont-do` |
| Duplicate | closed, `state_reason=not_planned` + `status::duplicate` |

The terminal pair uses GitHub's native close reason rather than a third label
because it records the operator's intent at the moment of closing: a delivered
issue and a revoked one stay distinguishable afterwards, instead of having to
be re-derived from merge history. Nothing on GitHub enforces one value per
label prefix, so the bot clears the previous status itself on every
transition, and writes nothing at all when the status has not changed — the
tick runs every five minutes and a no-op label write still appends a timeline
event.

## Autonomous pull-request reviewer

A third planner/runner pair (`k8s/052-reviewer.yaml`, CronJob `pr-reviewer`).
It lists open pull requests where the bot is a requested reviewer, and spawns
only when the head commit's checks are green and that exact head has not
already been reviewed. It reviews in its **own** checkout tree, and never
edits code, pushes, files issues or merges.

The verdict is one comment whose first line is
`🔎 REVIEW RESULT: APPROVED (sha <sha>)` or `CHANGES REQUIRED (sha <sha>)`,
followed by a real GitHub review. Three rules matter:

- **Green is read from both check-runs and commit statuses**, and "no checks
  at all" is kept distinct from "pending" — an empty combined status reports
  itself as pending, and believing it would strand every repository without
  CI forever.
- **The already-reviewed key is the head SHA plus a fingerprint of the title
  and body**, not the SHA alone, so a verdict about the *description* can be
  cleared by editing the description instead of pushing an empty commit.
- **A run that does not complete posts nothing** and retries next tick. A
  provider outage must not wedge a pull request as "changes required".

Security findings come from the code-scanning alerts for the pull request's
own head, thresholded by `security-level` (default `high`). An unreadable
threshold falls back to the default, never to `off`.

Suspending the reviewer CronJob is supported: the solver then merges green
pull requests directly, which is its pre-reviewer behaviour. The chat skill
says so on every `stop`.

## Planning, sprints and story points

`k8s/006-mongodb.yaml` runs a small MongoDB with its own pod and volume, and
`builder/planning_store.py` writes to it. Every write lands in an append-only
spool on the workspace volume **first** and flushes opportunistically, and
nothing in the store raises — a planning store that can kill a solver run
costs more than it will ever be worth. Document ids are deterministic and
every write is an upsert, so a document flushed twice is a no-op.

An unconfigured or unreachable store is a supported state: work continues and
spools. Query it through the `planning` CLI or the `planning` chat skill —
never directly.

Story size lives in an `SP::<n>` label and nowhere else. A repo's whole
unsized backlog is estimated before it starts any NEW work: each tick the
planner hands every unsized story (most urgent first, up to
`HEARTBEAT_MAX_ESTIMATES_PER_TICK`, default 10) to one `estimate-batch` run,
which sizes them one after another on the cheap planning model under a
per-repo lock in `~/.openclaw/.estimate-locks/`. While a repo still has
unsized stories, only work already in flight (in progress, or waiting on its
reviewer) continues. The solver routes small stories to a cheaper model, and
a story at the split ceiling is parked rather than started.

A `model::<id>` label (or `ki::`, `llm::`, `ai::`) pins a story to one model,
overriding every other choice; a bare `kimi`, `minimax` or `mistral` picks
that provider's first configured model. **`minimax-flash`** always means
MiniMax M3.1 Flash, and the bot creates it in a repo alongside its size
labels so it can be applied. The bot never sets or clears a model pin.

## What a pull request must pass

`.github/workflows/validate.yml` runs on every pull request and every push to
main:

| Job | What it fails on |
|---|---|
| `unit-tests` | any test in `builder/tests/` |
| `function-coverage` | a NEW untested function appearing |
| `check-python-names` | a name loaded but never bound |
| `check-model-config` | a silent regression in the model ConfigMap |
| `check-tools-docs` | a tools document not assembled, or truncated past the bootstrap cap |
| `check-llm-secrets` | no model provider configured |
| `verify-skills-locked` | the agent could gain an unreviewed capability |
| `verify-build` | the image not building, an unlisted bundled skill, or the runtime lockdown not holding. **Skipped when `OPENCLAW_VERSION` is unchanged** — the tag already exists, so there is no new image to verify |

The cheap checks run on hosted runners and the image build depends on all of
them, so a failing test costs about a minute rather than an arm64 image build.
On a push to main, Deploy waits for those same checks before building
anything: a commit whose tests fail produces no image, no push and no tag
on the single self-hosted scale set.

The test suite is standard-library `unittest` — no pytest and no pip
packages — because a suite that only runs where someone remembered to install
a framework is a suite that stops being run. Run it with:

```
cd builder/tests && python3 -m unittest discover -s . -p 'test_*.py'
```

## Network Policies

Two pre-configured NetworkPolicies in `k8s/040-networkpolicy.yaml`:

- `default-deny-all`: blocks all ingress/egress unless explicitly allowed
- `allow-dns`: allows egress to kube-system DNS (UDP/TCP port 53)

Add allow-rules as needed for your workloads.

---

## Deployment

K8s manifests in `k8s/` are applied to the cluster by `deploy.yml`'s
`deploy-to-aks` job on every push to `main`. The workflow:

1. Logs into Azure via OIDC.
2. Assembles the per-tool `k8s/tools/TOOLS-*.md` files into the
   `claw-code-tools-md` ConfigMap. `render-config` writes it into a marked
   block of the bot's `AGENTS.md` on every pod start (`builder/sync-agents-md`);
   openclaw no longer loads `TOOLS.md`.
3. Fetches admin kubeconfig with `az aks get-credentials --admin`.
4. Runs `kubectl apply -f k8s/`.
5. `kubectl rollout restart deployment/openclaw -n openclaw` so the
   pod picks up the freshly-pushed `:latest` image and any ConfigMap
   changes.

No in-cluster GitOps controller — the GitHub Actions runner is the
deploy actor.

Secrets are handled by the deploy's `apply-secrets` job: it reads GitHub
Actions secrets and `kubectl apply`s a plain Kubernetes Secret directly
to the cluster. It was once a separate, manually-triggered workflow; that
meant a recreated cluster silently lost the Secret and the next deploy hung
for ten minutes on a crashlooping init container, so it is part of the
pipeline now. The manifest is piped from `kubectl create -o yaml`
into `kubectl apply -f -` and never written to disk or committed — so
there is no encryption round-trip and no Sealed Secrets controller in
the cluster (unlike the claw-code-local sibling, which commits the
sealed YAML to git and needs the controller to decrypt it).

---

## Contact

For questions, tag @kstrassheim in the issue comments.
