# Runbook — Kiro Crew on AWS

Operational procedures for a deployed stack. Commands assume `us-east-1`; get the instance id
from `aws cloudformation describe-stacks --stack-name <stack>`.

## Access

There is no inbound port and no SSH. Both paths below go through Systems Manager.

### Shell on the host

```
aws ssm start-session --region us-east-1 --target <instance-id>
```

### Dashboard from your laptop

Two terminals. First, forward the port:

```
aws ssm start-session --region us-east-1 --target <instance-id> \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["5476"],"localPortNumber":["5476"]}'
```

Then mint a session link on the host and open it with the host replaced by `localhost:5476`:

```
sudo docker exec crew kirocrew --help     # see the token subcommand
```

Session links are short-lived by design. Mint immediately before use.

New instances also carry a host launcher, `/usr/local/bin/kirocrew`, that runs
`docker exec -i crew kirocrew "$@"` (a tty only when stdin and stdout are one). So
`kirocrew doctor` and `kirocrew token --ttl 12h` work directly in an SSM session or over
SSM `SendCommand`, which is what Remote Crew uses. The `sudo docker exec crew ...` form
still works and is what older instances need.

## First-run bootstrap

### Sign in kiro-cli — USE THE DEVICE FLOW

```
sudo docker exec -it crew kiro-cli login --use-device-flow --license pro
```

**Both flags are load-bearing, for different reasons, and each guards a different
failure.**

`--use-device-flow` is not optional on this host. Without it, kiro-cli tries to
launch a browser, finds none on a headless instance, and fails with:

```
Failed to open browser for authentication.
error: No such file or directory (os error 2)
```

That error reads like a missing file or a broken install. It is neither — it is a missing
browser binary. The device flow prints a short code and a URL to open on your own machine.

`--license pro` selects Identity Center directly, and it only takes effect *because*
`--use-device-flow` is set — kiro-cli discards every login flag unless the environment is
remote or that flag is present. Omit it and the device portal presents a free Builder ID as a
visual peer of organization SSO, so an account on an SSO plan can sign in to the wrong tier.
That one does not announce itself: login succeeds, and you discover it later as missing
models. Pass both and a Builder ID session cannot be produced.

Until this completes the Gateway runs but has no model access, so the `GatewayHealthy` alarm
fires. Expected during bootstrap.

### Why kiro-cli's credentials live at `/xdg-data`, not `~/.local/share`

**This is the subtlest trap in the whole deployment, and it silently disables every agent
turn.** Read this before you "simplify" the mount layout.

Crew hides its own data home from the kiro-cli it probes and from every ACP agent session, so
an agent cannot read Crew's secrets. From `kiro_prerequisite.py`:

```python
self._crew_hidden_dirs = tuple(dict.fromkeys(
    str(path) for path in (
        self._data_home,                 # ← hidden
        self._home / ".kiro" / "crew",
        self._home / ".kirocrew",
    )))
```

Upstream assumes the data home and the credential store are different trees: Crew in
`~/.kiro/crew/`, kiro-cli in `~/.local/share/kiro-cli/`. Hiding one leaves the other visible.

Until the standard layout (below) this deployment set `KIROCREW_HOME=/home/kirocrew` — the **whole
home** — so `_data_home` and `$HOME` were the same path, and the hide swallowed
`~/.local/share/kiro-cli` with it. The credential store became invisible to exactly the two callers
that need it.

The symptom is deeply misleading:

| Check | Result |
|---|---|
| `docker exec crew kiro-cli whoami` | ✅ logged in, correct email and profile ARN |
| `kiro-cli login` | `error: Already logged in` |
| The dashboard setup gate | "Sign in to Kiro — **Required**", forever |
| `/api/kiro-prerequisite` | `authenticated: false`, and **no** sandbox error |

Nothing reports a fault. `sandbox_unavailable` is `false` because the sandbox is working
perfectly — it is hiding the directory it was told to hide. "Check again" cannot help, and
neither can a restart, because the state is structural.

The fix keeps the same storage and changes only the **container path**, so no data moves:

```
-v $MOUNT/xdg-data:/xdg-data
-e XDG_DATA_HOME=/xdg-data
```

`/xdg-data` is not under `/home/kirocrew`, so the path-based hide does not cover it, while the
bytes still live on the S3-backed filesystem and survive instance replacement. Verify with
`aws s3 ls s3://<state-bucket>/crew/xdg-data/kiro-cli/` — `data.sqlite3` should be there.

Confirm kiro-cli honours the variable before relying on it:

```bash
sudo docker exec crew sh -c 'XDG_DATA_HOME=/tmp/nope kiro-cli whoami'   # → "Not logged in"
```

**Changing `XDG_DATA_HOME` relocates the credential store, so it costs one re-login.** That is
a one-time cost, not a recurring one — the store persists from then on.

The template now also uses upstream's layout (`KIROCREW_HOME=/home/kirocrew/.kiro/crew`, see "Data
home layout and the one-time migration"), so only `~/.kiro/crew` is hidden and
`~/.local/share/kiro-cli` would be visible again. `/xdg-data` is kept anyway, because that is where the
existing sign-in lives and dropping it costs a re-login for nothing.

### The setup wizard's commands need a `docker exec` prefix

Crew's first-run wizard says "complete these two steps on the **Linux gateway host**" and shows
bare commands:

```
kiro-cli login
kiro-cli login --use-device-flow --license pro
```

Run either on the host and you get `sh: kiro-cli: command not found`. That is correct and
expected: kiro-cli lives **inside the container**, and the wizard assumes a bare-metal install.
Prefix everything:

```bash
sudo docker exec -it crew kiro-cli login --use-device-flow --license pro
```

Note also that the wizard's status is **latched**, not live. If you signed in from a shell, the
card can still read "Required" until you press **Check again**, which forces a fresh host probe.
A returning instance that is already authenticated shows the same stale card, so press it before
concluding sign-in failed.

### `--ttl` is the SESSION lifetime, not the token's — the token lasts 5 minutes

The single most misleading thing about first sign-in. `kirocrew token --ttl 12h` mints a JWT
whose payload is:

```
"iat":         <now>
"exp":         <now + 300>      ← the token expires in FIVE MINUTES
"session_exp": <now + 43200>    ← the 12h you asked for
"nonce":       <tracked in a revoked-nonce store>
```

So `--ttl` governs how long the *session cookie* lives once redeemed. The token that redeems it
is a short-lived one-shot. Mint it and fumble for six minutes and it is dead, and the dashboard
says **"Session expired"** — which reads as though your session lapsed, not as though the token
you just created did.

Have the browser open at the banner **before** you mint, then paste immediately:

```bash
T=$(sudo docker exec crew kirocrew token --ttl 12h 2>&1 | grep -o 'token=.*' | cut -d= -f2)
echo "HALF-1: ${T:0:20}"
echo "HALF-2: ${T:20}"
```

The split is not cosmetic. If your terminal output passes through a surface that redacts
credentials, the whole URL is replaced with `[REDACTED]` and you cannot read your own token.
Neither half matches a credential pattern on its own.

### dashboard.url is set for you in front-door mode

In front-door mode the Gateway host sets `dashboard.url` (`https://<DomainName>`) before every
start (`crew-config.sh`, run as `ExecStartPre`). It does not edit `config.json` itself. It runs
Crew's own setter in a one-shot container (same image digest and mount as the Gateway):
`kirocrew config get dashboard.url`, and `kirocrew config set dashboard.url <url>` only when the
value differs. Crew then builds the mobile link and the session-link URL from your domain, so
`/api/auth/mobile-link` no longer answers **409 `external_origin_unavailable`**. Other keys are
kept. In ssm-only mode nothing is set.

**A pending edit blocks the setter.** On a data home that already has its saved copy of
`config.json`, Crew holds any change made outside Crew (a hand edit, an old script) until the
owner approves it. While one is held, `config set` is refused, the script fails, and the Gateway
still starts without the link. Fix it once: Settings > Security > **Settings files changed
outside Kiro Crew**, read the `config.json` row, click **Apply**, then restart the Gateway. Or on
the host: `sudo docker exec crew kirocrew config pending`, then run the `apply` line it prints.
Never edit `config.json` by hand to get around this.

A hand-set `dashboard.url` is replaced at the next restart. Check the last run with
`sudo journalctl -u crew-gateway.service | grep -i dashboard.url`.

If you are on a host that predates this, or the script failed, the session-link URL names
`http://localhost:5476` because `dashboard.url` is unset. Substitute your own host, or paste the
bare token value into the dashboard's banner field.

```
https://<your-domain>/?token=<value>
```

Symptom if you use a localhost URL as-is: the SPA shell loads (the Host allowlist accepts your
domain) and then every `/api/*` call returns **403**. Note 403, not 401 — Crew's token-auth
middleware and its Host-header barrier both use 403, so the status alone does not tell you
which one refused. Distinguish them by scope: the Host barrier rejects *every* path including
the shell, while a missing token leaves the shell working and fails only the API.

### Company sign-in defaults (`agent.kas_sso_start_url` and `agent.kas_sso_region`)

The stack parameters `KiroSsoStartUrl` and `KiroSsoRegion` set the starting values of the crew's Company
sign-in form. `crew-config.sh` handles them like `dashboard.url` (`kirocrew config get`, then `config set`
only when different), in every `AccessMode`, only for a non-empty parameter. **Empty = unchanged**: a value set
by hand stays. A non-empty parameter is re-applied at each start, so it replaces a hand-set value.

On a live host, without a stack update (neither key needs a restart):

```
sudo docker run --rm --entrypoint /usr/local/bin/kirocrew \
  --security-opt seccomp=/etc/crew/kirocrew-seccomp.json \
  -v /mnt/crewhome:/home/kirocrew -e KIROCREW_HOME=/home/kirocrew/.kiro/crew \
  ghcr.io/kirodotdev/kirocrew@<ContainerImageDigest> \
  config set agent.kas_sso_start_url https://<portal>.awsapps.com/start
# same again with: config set agent.kas_sso_region us-east-1
```

Or, while the Gateway runs: `sudo docker exec crew kirocrew config set agent.kas_sso_start_url <url>`. A held
edit blocks `config set`, as for `dashboard.url` above. Check the last run with
`sudo journalctl -u crew-gateway.service | grep -i kas_sso`.

### Pre-installing agent CLIs

The gateway runs inside the container, so `npm i -g` on the host does nothing for it, and the crew image has no Node.js
or npm. When `ExtraNpmPackages` is not empty the host downloads a pinned Node.js into the data home
(`/mnt/crewhome/.node/current`, seen by the container as `/home/kirocrew/.node/current`) and installs the packages with
that Node's npm into `/mnt/crewhome/.npm-packages` (`/home/kirocrew/.npm-packages`). Crew searches
`~/.npm-packages/bin` on its own; the gateway unit adds `-e KIROCREW_NODE_BIN_DIR=/home/kirocrew/.node/current/bin`
so the adapters' `#!/usr/bin/env node` finds Node. Empty (the default) does nothing, downloads nothing and depends on
nothing.

**Parameters.** `ExtraNpmPackages` (the list), `NodeVersion` (default `24.23.0`), `NodeSha256` (only for a version the
template does not pin; the template pins `24.23.0`, `26.14.0` and `22.23.5`). To pin another version, read the hash
from `https://nodejs.org/dist/v<version>/SHASUMS256.txt` (the `linux-arm64.tar.gz` line), and if you can, check
`SHASUMS256.txt.asc` against the keys in `https://github.com/nodejs/release-keys` with `gpg --verify`.

**How it runs.** The values are written to `/etc/crew/crew.env` (mode 0600) as `CREW_NPM_PACKAGES`,
`CREW_NODE_VERSION` and `CREW_NODE_SHA256`. `crew-npm.sh` reads each from its environment first, the file second.
When the list is not empty, the boot script also runs `cfn-init` once (installing `aws-cfn-bootstrap` if absent) to
write `/usr/local/bin/crew-node.py` from the LaunchTemplate's Init metadata; the instance role gets
`cloudformation:DescribeStackResource` on this stack for that, only when the list is not empty. The gateway unit calls
`crew-npm.sh` twice:

| Unit line | What it does | If it fails |
|---|---|---|
| `ExecStartPre=/usr/local/bin/crew-npm.sh check` | List non-empty only: runs `curl` and `python3` in the crew image | **Gateway does not start** |
| `ExecStartPre=-/usr/local/bin/crew-npm.sh` | Downloads Node when `.node/current/.crew-node` differs from `version\|sha256`, then installs when the marker differs | Logged, gateway starts |

**Set it on a live host without a stack update** (the first stack update that carries this feature rolls the host
anyway; this is for changing values after that). The host needs `crew-node.py`, which the stack keeps in the
LaunchTemplate metadata. From a workstation with read access to the stack:

```
aws cloudformation describe-stack-resource --stack-name <stack> --logical-resource-id LaunchTemplate --region <region> \
  --query StackResourceDetail.Metadata --output text \
  | python3 -c "import json,sys;print(json.loads(sys.stdin.read())['AWS::CloudFormation::Init']['config']['files']['/usr/local/bin/crew-node.py']['content'],end='')" > crew-node.py
```

Put that file on the host as `/usr/local/bin/crew-node.py` (for example through a Session Manager shell). Then:

```
sudo sh -c 'printf "CREW_NPM_PACKAGES=%s\nCREW_NODE_VERSION=%s\nCREW_NODE_SHA256=%s\n" "@agentclientprotocol/claude-agent-acp@<v>,@agentclientprotocol/codex-acp@<v>,@github/copilot@1.0.100" "24.23.0" "<sha256 of node-v24.23.0-linux-arm64.tar.gz>" > /etc/crew/crew.env'
sudo chmod 600 /etc/crew/crew.env
sudo systemctl restart crew-gateway.service
```

Or run the steps by hand, with the gateway untouched: `sudo /usr/local/bin/crew-npm.sh check` and then the same without
`check`, with the three variables in the environment. A value edited on the host is lost when the host is replaced; the
parameters are what survive. The unit's `KIROCREW_NODE_BIN_DIR` line is there on every host built from this template;
on an older host, add `-e KIROCREW_NODE_BIN_DIR=/home/kirocrew/.node/current/bin` to the `docker run` in
`/etc/systemd/system/crew-gateway.service` and `sudo systemctl daemon-reload` first.

**See what is installed.**

```
cat /mnt/crewhome/.node/current/.crew-node                # node version | sha256
ls /mnt/crewhome/.npm-packages/bin
cat /mnt/crewhome/.npm-packages/.crew-npm-installed      # image digest | node version | exact list
sudo journalctl -u crew-gateway.service | grep -iE 'npm|node'
sudo docker exec crew /home/kirocrew/.node/current/bin/node -v
```

**Change versions.** Change the list or `NodeVersion` (stack parameters, or `crew.env` then restart). The marker no longer
matches, so the work runs again: a new Node version downloads and unpacks again, then the packages reinstall. npm only adds: a
package you drop from the list stays under `.npm-packages` until you delete it (`sudo rm -rf /mnt/crewhome/.npm-packages`,
then restart, reinstalls the whole list). A new `ContainerImageDigest` also reinstalls once. Old Node versions do not pile up:
`.node/current` is replaced.

**If the gateway does not start after setting it.** The check found no `curl` or `python3` in the crew image, or could not
run (docker down, image pull failed). The unit retries every 10 s, the health metric reads 0 and the `GatewayUnhealthy`
alarm mails after about 10 minutes. The reason is one line, `ExtraNpmPackages is set but the crew image lacks curl or
python3 ...`, in `sudo journalctl -u crew-gateway.service` and on the EC2 console:
`aws ec2 get-console-output --instance-id <id> --latest --output text --region <region> | grep crew-npm` (no SSM
needed). Recover: either set the parameter to empty (the host rolls and starts without it), or on the host put
`CREW_NPM_PACKAGES=` in `/etc/crew/crew.env` and `sudo systemctl restart crew-gateway.service`. `scripts/deploy.sh` runs the same
check against `ContainerImageDigest` before an update, so a bad combination is caught on your machine.

**If the gateway starts but the adapters are missing.** Read `sudo journalctl -u crew-gateway.service | grep -iE
'npm|node'`. `crew-node.py is missing (cfn-init failed)`: cfn-init could not run (no `aws-cfn-bootstrap`, no route to the
CloudFormation API, or the role lacks `cloudformation:DescribeStackResource`); fix that and restart, or place the file as
above. `node download or unpack failed`: the line above it from `crew-node.py` says why (`sha256 mismatch`, `refused tar
member`, curl error 6/7/28 = network). A mismatch means the pinned hash does not match what nodejs.org served: do not
override it until you know why. `npm install failed`: registry or network; the next start retries and keeps the Node it has.
To redo the Node step from scratch: `sudo rm -rf /mnt/crewhome/.node` and restart.

**Security.** The host downloads an interpreter and runs it, and the packages it installs, as the crew user with network
access. The download is pinned by SHA-256 (hash in the template, read from `SHASUMS256.txt` and checked against its
`.asc` signature; or your own `NodeSha256`), the script refuses any tar member that could write outside the target or carry
a setuid bit, and `npm install --ignore-scripts` means no package runs a lifecycle script at install time. What the packages
do when the crew runs them is still code running as the crew user: pin an exact version on every entry, read the package
before you add it, and treat a version bump as a code change. The parameter pattern allows registry names with an
optional version or tag only (no URLs, no `user/repo`, no flags). Transitive dependencies are not pinned (there is no
lockfile): the same list can install different dependency versions on different days.

### Confirm the alarm subscription

The stack creates an SNS email subscription. AWS sends a confirmation mail to
`NotificationEmail`; **no alarm can reach you until you click it.**

### Verify

```
sudo docker exec crew kirocrew doctor
```

Expect kiro-cli present and authenticated, config valid, embeddings available.

## Health and observability

```
systemctl is-active crew-mount.service crew-secrets.service crew-gateway.service crew-health.timer
sudo cat /var/log/crew-bootstrap.log      # also mirrored to the EC2 console
sudo docker logs --tail 100 crew
```

`crew-health.sh` publishes three metrics to namespace `KiroCrew/<stack-name>`, all with **no
dimensions** so they stay alarmable across instance replacement: `GatewayHealthy`,
`DataHomeReadable` and `BucketAccessible`. S3 Files publishes its own under `AWS/S3/Files` —
watch `PendingExports` and `ExportFailures`.

Note the naming: the metric is `BucketAccessible`, while the alarm watching it is named
`<stack>-<owner>-S3BucketAccessible`. The mount client does publish its own
`S3BucketAccessible` / `S3BucketReachable` / `NFSConnectionAccessible`, but **this template
deliberately does not alarm on any of them** — they carry an `InstanceId` dimension, which
cannot be alarmed on under an Auto Scaling group. See the alarm section below.

### Reading the ALB access logs

They land in the log bucket under `alb/`, gzipped, every five minutes. The two fields that
matter for a sign-in failure are the **status code pair** and the **error reason**:

```bash
B=$(aws cloudformation describe-stacks --stack-name <stack> \
      --query 'Stacks[0].Outputs[?OutputKey==`LogBucketName`].OutputValue' --output text)
K=$(aws s3 ls "s3://$B/alb/" --recursive | sort -k1,2 | tail -1 | awk '{print $4}')
aws s3 cp "s3://$B/$K" - | gunzip -c
```

`elb_status_code` 500 with `target_status_code` `-` means the request never reached Crew, so
the container log will be silent and the reason field names the cause. Both codes 500 means
Crew answered, and the traceback is in `/kirocrew/<stack-name>` stream `gateway`.

## Sign-in returns 500 at /oauth2/idpresponse

If Cognito accepts your password and the redirect back lands on a 500, read the ALB access
log. The reason field will say `AuthTokenEpRequestTimeout`.

`authenticate-cognito` makes the load balancer an HTTP **client**. After Cognito redirects the
browser back with an authorization code, the ALB itself calls the Cognito token endpoint
server-side to exchange it, then the user-info endpoint. Those live on the hosted UI domain,
`<prefix>.auth.<region>.amazoncognito.com`, which is a public endpoint — so the ALB needs
outbound 443 and a route to the internet.

Two things must both hold, and a security group that only permits egress to the target group
is the easy one to get wrong, because a plain ALB never needs anything else:

1. **The ALB security group allows egress on TCP 443** (`AlbEgressToIdp` in the template).
   This cannot be narrowed: there is no prefix list for the hosted UI domain, and the
   `cognito-idp` interface endpoint does not serve the `/oauth2/*` routes.
2. **The ALB subnets have a default route to a NAT or transit gateway.** `deploy.sh` check 1
   verifies this before creating anything.

With `AuthProvider=oidc` the same applies, with the IdP in place of Cognito: the ALB calls
`OidcTokenEndpoint` and then `OidcUserInfoEndpoint` server-side, so both hosts must be reachable over
443 from the ALB subnets. If the IdP is only reachable inside a private network, this mode cannot work.

Missing egress produces a *timeout* rather than a refusal, because the packets are dropped
rather than rejected — which is why the symptom is a five-second hang and then a 500, and why
it looks like an application fault when it is a network one.

## Data home layout and the one-time migration

**Layout.** The S3 Files mount is the container user's HOME: `/mnt/crewhome` on the host,
`/home/kirocrew` in the container. Crew's own state lives in the standard place under it:

| What | Host path | Container path |
|---|---|---|
| Crew state (`KIROCREW_HOME`): `config.json`, `token_signing.key`, `members/`, `memory_stores/`, `memory.db*`, `workspace*/`, `logs/`, the seeded files | `/mnt/crewhome/.kiro/crew` | `/home/kirocrew/.kiro/crew` |
| Mount sentinel, layout marker | `/mnt/crewhome/.crew-data-home`, `.crew-layout` | same names under `/home/kirocrew` |
| kiro-cli's own tree (`settings/`, `agents/`, `sessions/`) | `/mnt/crewhome/.kiro` (beside `crew/`) | `/home/kirocrew/.kiro` |
| kiro-cli sign-in (`XDG_DATA_HOME`) | `/mnt/crewhome/xdg-data` | `/xdg-data` |
| Node.js and npm packages (`ExtraNpmPackages`) | `/mnt/crewhome/.node`, `.npm-packages` | `/home/kirocrew/.node`, `.npm-packages` |
| Agent login dirs and dotfiles (`.aws`, `.claude`, `.codex`, `.config`, `.cache`, `.local`, `.ssh`) | `/mnt/crewhome/.<name>` | `/home/kirocrew/.<name>` |

**Why.** With `KIROCREW_HOME=/home/kirocrew` Crew's data home *was* HOME. Crew 0.14.2 treats
`KIROCREW_HOME`, `~/.kiro/crew` and `~/.kirocrew` as managed roots and refuses any file inside one that is
not in a workspace, and it scans `~/.kiro/steering` for global steering, so HOME itself was refused and
every member (Bot) chat failed with `_ManagedEssentialSourceError: Essential source /home/kirocrew:
managed memory/member state cannot be a project resource`. In the standard layout HOME is outside the
managed root. (Crew also treats a `KIROCREW_HOME` that equals `~/.kiro/crew` as the default home, which
lets it write agent specs into the shared `~/.kiro/agents`, now on the mount.)

**The migration.** `/usr/local/bin/crew-migrate.py` (written by cfn-init from the LaunchTemplate's Init
metadata) is the first `ExecStartPre` of `crew-gateway.service`, with no `-`, so a failed or refused move
stops the Gateway. It renames Crew's entries from the mount root into `.kiro/crew` (rename only: S3 Files
has no hard links, never `cp -l` or `rsync --link`), leaves HOME-level names where they are, then writes the
marker `/mnt/crewhome/.crew-layout`. The unit line skips the script once the marker exists, so a migrated
host starts without cfn-init. It handles three cases: an old data home (moves), an empty mount (creates
`.kiro/crew`, writes the marker), a migrated one (no-op; warns if Crew-like names reappear at the root).

- **What moves**: names on the script's allowlist (every top-level name Crew 0.14.2 creates, plus
  `workspace-*`, `memory.db*`, `config.json.*` and a few more patterns) and any plain non-dot file at the
  root. **What stays**: `.crew-data-home`, `.crew-layout`, `.kiro`, `.node`, `.npm-packages`, `workplace`
  (Crew's default workspace base, `$HOME/workplace/kirocrew-workspace`, which follows `HOME`, not
  `KIROCREW_HOME`), `xdg-data`, and any other dot-name (`.ssh`, `.aws`, `.claude`, the `.nfs*` NFS
  leftovers ...), which are logged as "left at the root" and never moved.
- **What stops it**: a non-dot *directory* it does not know. Exit 2, nothing moved, the journal says
  which. A clash (the same name in both places, non-empty) is exit 3, nothing moved. One exception: a
  `.kiro/crew/run` that holds only `gateway-*.home` and `gateway-*.home.lock` (Crew's pointer to the
  active home, rewritten or unlinked at every start; `.nfs*` leftovers are ignored) is removed so the
  root's `run` can move in; any other file there is a clash. A directory it
  cannot create is exit 1. A failure in the middle (exit 4) leaves `/mnt/crewhome/.crew-migrating`
  and the next start resumes.

Run these on the host (`sudo`), with the Gateway stopped for anything that changes data:

```bash
sudo python3 /usr/local/bin/crew-migrate.py --dry-run          # what it would do; changes nothing
sudo python3 /usr/local/bin/crew-migrate.py --move NAME --stay OTHER   # by hand, once, for unknown directories
sudo python3 /usr/local/bin/crew-migrate.py --rollback         # everything in .kiro/crew back to the root
sudo journalctl -u crew-gateway.service | grep crew-migrate    # what it did
ls -Ap /mnt/crewhome | sudo python3 /usr/local/bin/crew-migrate.py --names -   # sort a listing, touch nothing
```

**Rollback to the old template.** The old template starts Crew at the mount root: if the data is still in
`.kiro/crew` it would create a second, empty crew there. So, in this order: `sudo systemctl stop
crew-gateway.service`, `sudo python3 /usr/local/bin/crew-migrate.py --rollback` (exit 0), then deploy the old
template. `WaitOnResourceSignals` is false, so a Gateway that stays down never rolls the stack back by
itself. If an old host already started on a migrated data home, stop it, delete what it created at the
root (it is new and empty), and run the rollback.

**Check after a deploy**

```bash
sudo ls -la /mnt/crewhome /mnt/crewhome/.kiro/crew | head -80   # root: dotfiles, .kiro, xdg-data; crew state under .kiro/crew
sudo cat /mnt/crewhome/.crew-layout                             # {"layout": "c", "moved": [...]}
sudo journalctl -u crew-gateway.service | grep -c _ManagedEssentialSourceError    # 0
```

Unknown to this document: how long renaming large directories takes on S3 Files (each rename is logged with
its time), and S3's own cost of re-exporting renamed objects (watch `PendingExportsAlarm`).

## Why the host seeds files (S3 Files has no hard links)

S3 Files answers `link(2)` with errno 31 (EMLINK; some paths show 524). Crew publishes a few
files by hard link and only treats EPERM, 95 and ENOSYS as "no hard links here", so on this mount
it retries and gives up. Plain write plus rename works. Before each start,
`/usr/local/bin/crew-seed.sh` (`ExecStartPre`, no leading `-`) creates what Crew could not:

All paths below are inside the crew home, `/mnt/crewhome/.kiro/crew` on the host
(`/home/kirocrew/.kiro/crew` in the container), except the last item.

- `token_signing.key`: 32 random bytes, only when absent.
- 24 small files that hold `{}` and a newline, only when absent (the list mirrors Crew 0.14.2's
  `_CREW_PRECREATE_READONLY_FILE_LEAVES`: `cloud_launch_state.json`, `microvm_crews.json`,
  `computer_use.json`, `denied_commands.json`, `config.local.json` and so on). `{}` means the same
  as "absent" to every reader, and it is the same text Crew writes itself on a mount that links.
- The md-notebook and live-target mask targets, only when absent (mirrors
  `_MD_NOTEBOOK_PRECREATE_CONTENT` and `_LIVE_TARGET_PRECREATE_CONTENT`). Dirs first, made only
  when missing: `md-notebook-staging` (0700), `live-target-staging` (0700), `workspace` (0755),
  `workspace/md-notebook` (0755). Then, in both `md-notebook-staging/` and `workspace/md-notebook/`:
  `pat` (0 bytes), `vaults.json` (`[]` and a newline, 3 bytes), `settings.json` (`{}` and a newline,
  3 bytes). Then `live_target.json` in the data home: exactly 23 bytes,
  `{`, newline, two spaces, `"checkout": null`, newline, `}`, newline.
- `/mnt/crewhome/.kiro/settings/mcp.json` (`/home/kirocrew/.kiro/settings/mcp.json`), only when absent:
  `{`, newline, two spaces, `"mcpServers": {}`, newline, `}`, newline, the exact bytes Crew's
  `sandbox_seals._publish_empty_ceiling` writes for kiro-cli's global MCP registry. Crew publishes it
  by hard link, so on this mount every sandboxed spawn logged `could not create
  /home/kirocrew/.kiro/settings/mcp.json to seal it read-only` and left the registry unsealed. The
  layout change alone does not fix that; this seed does.

All files are mode 0600, owned like `config.json`. Link count must be 1: Crew refuses to start a
sandboxed spawn on a mask target with more than one link, so never hard-link or copy these in with
`cp -l`. Check with `stat -c '%a %s %h %n'`: `pat` 0 bytes, the JSON files 3 bytes, `live_target.json`
23 bytes, mode 600, links 1.

A file that exists is never touched. The script stops the start when the data home is not
mounted, or when `token_signing.key` exists but is under 32 bytes (remove it by hand). When you
change `ContainerImageDigest`, re-check the list against the new image: a missing name is
refused at the first sandboxed spawn, one name per boot.

**Symptoms when the seed is missing**

- **"Session expired"** in the dashboard after every Gateway restart. The log says
  `token signing key ... did not converge to a valid persisted key after 50 attempts; using
  ephemeral secret`.
- **`sandbox: REFUSING to launch - could not create the governance ceiling ...`** about once per
  spawn, naming one file at a time.
- **MCP servers quarantined**: `kirocrew-core`, `-cron`, `-guide`, `-mate` show
  `failed 3 consecutive probes`. Each probe is a sandboxed spawn, so the refusal above is the cause.
- **`builtin_adoption: Adoption staging of <app> failed`**, 15 apps per boot. Same cause.
- Connectors and coding agents answer nothing. Chats that need a sandboxed spawn do not start.

`kirocrew doctor` and `kirocrew cloud doctor` stay green on all of these. Do not trust them for
this fault. Read the log and the files.

**Verify** (SSM session on the host)

```bash
sudo ls -l /mnt/crewhome/.kiro/crew/token_signing.key   # 32 bytes, owner-only
sudo journalctl -u crew-gateway.service | grep crew-seed   # "seeded ..." on a fresh data home
```

In CloudWatch (`/kirocrew/<stack-name>`, stream `gateway`), after the newest boot: zero lines with
`REFUSING to launch`, zero with `using ephemeral secret`. Expect a few harmless
`loosening provenance: could not adopt <file> at start` warnings (same hard-link cause), and
`Config write-back failed: [Errno 524] ... config.json.bak` noise. After the first boot on a new
key, expect one `chat_tag_grants ... not certified at boot; quarantined` pair, once.

**Retry server.** The MCP quarantine outlives a restart. After the refusals stop, open
**MCP Servers**, select **Retry server** on each quarantined `kirocrew-*` row (`kirocrew-core`,
`-cron`, `-guide`, `-mate`).

**First sign-in on a host with a persisted key.** Crew has no trusted-header or OIDC login for its
own dashboard, so the front door's sign-in does not sign you in to Crew by itself. With
`AutoSignin=on` the bridge in [Automatic sign-in](#automatic-sign-in) does it for you. Without it,
mint one token per person, with the browser already open at the token banner:

1. `sudo docker exec crew kirocrew token --ttl 20h` (20 hours is the maximum session). Read the
   token the way the section above shows, and paste it into the banner within 5 minutes. The token
   itself lives 5 minutes.
2. Redeeming it sets the session cookie and a refresh cookie. The refresh cookie renews the
   session silently and lasts 30 days idle. After 30 idle days, or in a new browser, mint again.
3. Restart the Gateway once and confirm nobody was signed out. That proves the key persisted.

**Upstream.** The real fix is in Crew: treat errno 31 and 524 as "no hard links" in
`owner_only_files._LINK_UNSUPPORTED_ERRNOS`, and make `kirocrew doctor` say when the Gateway runs
on an ephemeral signing key. Then this section and `crew-seed.sh` can go.

## Automatic sign-in

Optional, `AuthProvider=oidc` only. Parameters: `AutoSignin` (`off`/`on`), `AutoSigninRedirect`
(`off`/`on`), `AutoSigninAllowedEmails` (empty = everyone the ALB admits).

How it works: the ALB rule for `/signin` runs `authenticate-oidc`, then forwards to a small bridge
(`crew-signin.py`, port 5477, the host's private address only, security group open to the ALB only).
The ALB adds the signed identity header `x-amzn-oidc-data`. The bridge checks it (ES256 signature
against the ALB public key for the region, `signer` equals this stack's ALB, not expired), runs
`docker exec crew kirocrew token --ttl 20h` through one exact `sudo` rule, and answers
`302 https://<DomainName>/?token=<one-time token>`. Crew redeems that link on any page and sets the
session cookie and the refresh cookie. The token is never logged. The journal line per request
names the user and the result (`journalctl -u crew-signin`).

- **Everyone who passes the ALB sign-in becomes the dashboard owner.** Crew's token has one
  identity. Access control is the IdP's assignment (invite-only app), plus the optional email list.
- **Rollout.** 1) `AutoSignin=on`, `AutoSigninRedirect=off`. 2) On the host, once:
  `sudo /opt/aws/bin/cfn-init -s <stack> -r LaunchTemplate --region us-east-1` (a rebuilt host does
  it by itself at boot). 3) Open `https://<DomainName>/signin` in a browser. 4) Set
  `AutoSigninRedirect=on`: a page load with no session cookie then goes to `/signin` by itself.
- **Redirect rules.** Priorities 3 to 5: a `?token=` link and a request with an `mc_token_` cookie
  pass to the Gateway; any other page load (`Sec-Fetch-Dest: document`) is sent to `/signin`.
  Browsers that send no `Sec-Fetch-Dest` header get the old banner; they open `/signin` by hand.
- **Refresh cookie.** Crew scopes it to `/api/auth`, so a page load never carries it. After the
  20 hour session cookie ends, the next page load goes through `/signin` again (silent while the
  ALB session, `OidcSessionTimeout`, is valid).
- **Off switch.** `AutoSigninRedirect=off` removes the redirect. `AutoSignin=off` removes the
  bridge target and rules; the unit stops at the next cfn-init.
- **Size.** None of this is in UserData (unchanged). It ships in the LaunchTemplate's `Init`
  metadata like `crew-migrate.py`. Changing it does not replace the host.
- **Known limit.** The link token is in the redirect URL, so it reaches the ALB and CloudFront
  access logs and browser history. It lives 5 minutes. Crew's link path accepts it again inside
  that window. A later change can do the exchange on the host and pass only the cookies.

## UserData size limit (16384 bytes)

EC2 refuses launch-template user data over 16384 raw bytes, counted after `Fn::Sub` expands it
(`InvalidUserData.Malformed`). `cfn-lint` and `validate-template` do not check it, so the update
only fails midway and rolls back. The boot script is about 14500 bytes with the live parameters (14700 with the three agent
CLI packages in `ExtraNpmPackages`). The Node unpacker, `crew-node.py`, and the layout migration,
`crew-migrate.py`, are not in it: they live in the LaunchTemplate's
`AWS::CloudFormation::Init` metadata, which has no such limit (an Init-only edit does not roll the host; bump
`crew-generation` in the boot script to roll it).

- Check it: `python3 scripts/render-userdata.py --params <params.json> --stack <name> --blocks`
  (needs PyYAML). It prints the size and the biggest blocks. `scripts/deploy.sh` runs it and stops
  above 15000 bytes. Run it before you build a change set by hand too.
- The comments for the boot script live above `UserData:` in `infra/kirocrew.yaml`, outside the
  literal block, because every byte inside it ships to the host. Add new notes there.
- If real code outgrows 15000, move the scripts into `AWS::CloudFormation::Init` on the launch
  template and keep a short UserData that runs `cfn-init`. That needs `aws-cfn-bootstrap` on the
  host and `cloudformation:DescribeStackResource` on the instance role, scoped to this stack.
  Do not raise the guard.

## Self-healing: the Auto Scaling group

Compute is a single-instance Auto Scaling group, not a standalone instance. It exists **only**
to self-heal, never to scale: the data home is SQLite on a shared mount, so a second writer
risks corrupting `memory.db`. `MinSize` and `MaxSize` are both 1, so the group cannot exceed
one instance even mid-replacement.

Find the live instance — there is no static id any more:

```bash
ASG=$(aws cloudformation describe-stacks --stack-name <stack> \
  --query 'Stacks[0].Outputs[?OutputKey==`AutoScalingGroupName`].OutputValue' --output text)
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$ASG" \
  --query 'AutoScalingGroups[0].Instances[0].InstanceId' --output text
```

### ⚠️ To pause the Gateway, scale to zero. Do NOT stop the instance.

An ASG treats a stopped instance as unhealthy and **terminates** it. Stopping no longer pauses
anything — it destroys the host and builds a new one:

```bash
aws autoscaling set-desired-capacity --auto-scaling-group-name "$ASG" --desired-capacity 0   # pause
aws autoscaling set-desired-capacity --auto-scaling-group-name "$ASG" --desired-capacity 1   # resume
```

### Measured behaviour

All three tested end to end on a live deployment.

| Action | Instance | Recovery | Notes |
|---|---|---|---|
| **Reboot** | same id kept | under 90s | ASG does not react. systemd brings mount, secrets and gateway back. The ALB never marked the target unhealthy, so recovery beat the 3 × 30s threshold. |
| **Terminate** | replaced automatically | **134s** to healthy | Replacement launched within 24s. No stack update, no human. |
| **Stop** | **terminated and replaced** | 237s to healthy | Marked unhealthy at +97s, terminated at +121s. The stopped instance is never restarted. |

Data and credentials came through all three untouched: sentinel ETag byte-identical, and the
kiro-cli credential store still 69,632 bytes — so **sign-in survives a self-heal**.

`HealthCheckType` is **EC2**, deliberately not ELB. ELB checks would replace the host whenever
`/api/health` fails, but the Gateway answers unhealthy for ordinary reasons — a lapsed kiro-cli
login, a stale `gateway.lock` during startup — and replacing the instance fixes neither. That is
a replacement storm on a stateful single-writer host.

### Availability is bounded to one AZ, on purpose

`VPCZoneIdentifier` names a single subnet. There is one S3 Files mount target and it lives in
one AZ; an instance launched elsewhere cannot reach it and fails closed at `crew-mount.service`.
An AZ outage is therefore an outage. Adding a second mount target would widen this, but the
single-writer constraint means it buys faster recovery, not redundancy.

### Two traps when converting from a standalone instance

**The KMS key policy must grant the Auto Scaling service-linked role.** The root volume is
encrypted with a customer-managed key. An ASG provisions EBS through
`AWSServiceRoleForAutoScaling`, whose AWS-managed identity policy does **not** convey use of a
customer key — only a key policy statement does. Without it every launch fails with:

```
Client.InvalidKMSKey.InvalidState: The KMS key provided is in an incorrect state
```

which is thoroughly misleading: the key is `Enabled` and healthy, and the real problem is
authorization. Worse, the ASG retries indefinitely, so the stack update **hangs** rather than
failing fast — one attempt sat in `UPDATE_IN_PROGRESS` for an hour before rolling back. A
standalone `AWS::EC2::Instance` never hits this because it launches with the deployer's own
credentials, so the failure appears only at conversion time.

**Convert in two phases, or you get two writers.** CloudFormation creates new resources before
deleting removed ones, so replacing the instance with an ASG in one update briefly runs both.
Deploy the ASG at `DesiredCapacity: 0` first, let CloudFormation delete the old instance, then
scale to 1. Costs a few minutes of downtime and guarantees the single writer.

## Known gaps on this host

**cgroup v2 scope enforcement is unavailable.** `kirocrew doctor` reports:

```
SECURITY: cgroup v2 scope enforcement unavailable (systemd-run not found); agent
subprocess fork-bomb / memory-DoS ceilings are NOT enforced on this host.
RLIMIT_NOFILE still applies.
```

The container has no `systemd-run`, so Crew cannot put each agent subprocess in its own cgroup
scope. The user-namespace sandbox still isolates the subprocess — that is the seccomp profile's
job and it is working — but there is no memory or process-count ceiling on it. A runaway agent
can therefore exhaust the instance's 16 GiB rather than being capped at a slice of it.

Consequence for sizing: the memory headroom on `r8g.large` is doing double duty as the only
practical backstop against a runaway subprocess. Treat `GatewayUnhealthy` firing alongside a
memory spike as a plausible fork-bomb rather than assuming a Crew crash.

**Config write-back fails with errno 524.** Every config read logs
`Config write-back failed: [Errno 524] ... config.json.bak`. `shutil.copy2` copies xattrs, the
mount answers `ENOTSUPP`, and Python's `_copyxattr` does not ignore 524. Because `cfg.save()`
sits after the copy in the same `try`, migrated config never persists. Editing `config.json`
directly still works — only Crew's own write-back path is affected. Upstream bug;
`shutil.copy` instead of `copy2` would fix it.

## Storage facts worth knowing before you trust a restore

Measured during verification; see `docs/storage-verification.md`.

- **Export is asynchronous.** `ExportAge` was 66 seconds under light load, so the recovery
  point is about a minute, not zero.
- **A SQLite database is three objects** — `.db`, `.db-wal`, `.db-shm` — exported
  independently with no atomicity across the set, and most live data sits in the
  uncheckpointed WAL. **Stop the container before relying on a restore**, so SQLite
  checkpoints and the WAL drains:

  ```
  sudo systemctl stop crew-gateway.service
  ```

- **`.local_secret` lives in the crew home**, and therefore in the bucket (key
  `crew/.kiro/crew/.local_secret`; the access point roots the bucket prefix at `crew/`). A replacement host
  inherits it rather than regenerating it.

## Secret rotation

Update the value in Secrets Manager, then restart. No rebuild, no template change.

```
sudo systemctl restart crew-gateway.service
```

## Reducing cost

The instance dominates the bill; removing it removes most of that.

**Scale the group to zero. Do NOT run `aws ec2 stop-instances`.** Under the Auto Scaling group
this deployment uses, a stopped instance is read as unhealthy and **terminated** — so stopping
destroys the host and builds a new one, which costs you the replacement rather than saving the
hour. Measured at 237s to a healthy replacement. See the self-healing section above.

```
ASG=$(aws cloudformation describe-stacks --stack-name <stack> \
  --query 'Stacks[0].Outputs[?OutputKey==`AutoScalingGroupName`].OutputValue' --output text)
aws autoscaling set-desired-capacity --auto-scaling-group-name "$ASG" --desired-capacity 0
```

Bring it back with `--desired-capacity 1`.

In `front-door` mode the ALB and CloudFront keep charging while capacity is zero and the
dashboard returns 503. In `ssm-only` mode with `NetworkMode=existing`, nothing else bills but
the bucket.

## Teardown

```
aws cloudformation delete-stack --region us-east-1 --stack-name <stack>
```

Everything that holds state, or is needed to read it, carries `DeletionPolicy: Retain` and
`UpdateReplacePolicy: Retain`, so **your data survives stack deletion** (and a resource
replacement) and shows as `DELETE_SKIPPED`:

| Kept | Why |
|---|---|
| `StateBucket`, `FileSystem` | the data home |
| `StateKey`, `SecretsKey` | without the key the bucket and the secrets cannot be read |
| `ChannelSecret`, `KiroCliSecret`, `AuditEpochSecret` | filled in by hand, not recreated by the template |
| `UserPool` | holds the Cognito users |
| `LogBucket` (front-door only) | ALB access logs |

Not kept: the log group, the alarms, the aliases, the roles, the instance and the network.
The aliases go with the stack, so a kept key is found by its id, not its alias.

**Extra guard: termination protection** (run once per stack; `delete-stack` then fails until it
is switched off):

```
aws cloudformation update-termination-protection --region us-east-1 --stack-name <stack> --enable-termination-protection
```

**To delete the stack on purpose**

1. Scale to zero and wait until the PendingExports alarm is OK, so nothing is left unflushed.
2. Write down the kept ids: `aws cloudformation describe-stack-resources --stack-name <stack>`.
3. Switch termination protection off (`--no-enable-termination-protection`), then `delete-stack`.
4. To remove the kept resources, in this order:
   - Empty the state bucket in the S3 console (**Empty bucket** removes every version), then
     `aws s3api delete-bucket --bucket <state-bucket>`. Same for the log bucket.
   - Delete the file system (S3 console, or `aws s3files delete-file-system` on a CLI that has it).
   - Delete the secrets. `--force-delete-without-recovery` frees the name at once; without it
     the name stays taken for 30 days:
     `aws secretsmanager delete-secret --secret-id <name> --force-delete-without-recovery`
   - `aws cognito-idp delete-user-pool --user-pool-id <id>`
   - Keys last, because a deleted key cannot be undone once its window ends:
     `aws kms schedule-key-deletion --key-id <id> --pending-window-in-days 7`
     (7 to 30 days; `cancel-key-deletion` works until the window ends).

**Re-creating under the same stack name** collides with the kept bucket and secrets, whose names
are fixed. Either finish step 4 first, or deploy under a different stack name or `OwnerTag`
and leave the old data where it is.

The same mechanism applies to a **failed create**: rollback retains these resources, and the
next deploy under the same stack name collides with them. Delete the leftovers or deploy under
a different stack name.

With `NetworkMode=existing` the stack never owned your VPC or NAT, so neither is touched.
