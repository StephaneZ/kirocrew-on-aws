# Kiro Crew on AWS

Run a [Kiro Crew](https://kiro.dev/crew/) Gateway 24/7 in your own AWS account, with all durable
agent state held in Amazon S3 so the compute host is disposable.

One CloudFormation template, 82 resources. `cfn-lint` and the AWS CLI are the only tools you
need — no CDK bootstrap, no build toolchain.

**Status: deployed and verified.** Front door, S3 data home, agent sandbox and self-healing
compute are all in the template and exercised against a live account. Recovery from instance
termination is measured at 134 seconds with no human involvement.

## Two ways to host it

| | What it is | Use it when |
|---|---|---|
| **Option A: this README** | One shared Gateway on EC2 with S3-backed state, self-healing and an optional front door (Cognito by default, or your own OIDC identity provider) | One person or one team identity owns the Gateway |
| **[Option B: `option-b-eks-per-user/`](option-b-eks-per-user/README.md)** | One Kiro Crew pod per user on EKS, behind Cognito and a per-pod auth proxy (CDK, proof of concept) | Each person needs their own Kiro sign-in and their own Jira and MCP credentials |

Kiro Crew itself also ships a one-command EC2 launcher, `kirocrew cloud launch`. It is the quickest way to try Crew on
AWS: one instance, state on its own disk, reached over SSM. This repository is for when the Gateway has to survive
losing its host.

## What you get

- **An always-on Gateway.** Cron jobs fire, long tasks finish, Slack and Discord connections stay
  up whether or not your laptop is awake.
- **A disposable host.** State lives in S3, so a replacement instance resumes your memories,
  lessons, conversations, crons and skills — and stays signed in.
- **Self-healing compute.** A single-instance Auto Scaling group replaces a host that dies, is
  terminated, or gets retired by AWS.
- **Two access modes.** A browser front door on your own domain, or no public endpoint at all.
- **Nothing exposed by accident.** The instance has no public IP and, in `ssm-only` mode, no
  inbound security-group rule.

## Use cases

**Scheduled agent work.** Crew's cron jobs only run while the Gateway is up. On an always-on host
you can schedule a nightly dependency-and-CVE sweep across your repositories, a morning digest of
issues and pull requests waiting on you, or a recurring report that reads a data source and writes
somewhere else.

**Long-running tasks you start and walk away from.** A migration across dozens of files, a
refactor with a test loop, a backlog of small fixes. Start it from your phone, close the laptop,
read the result later.

**Chat-driven operations.** With the Slack or Discord integration connected, a team can talk to one
Crew instance that keeps its memory across conversations, instead of each person running a separate
short-lived agent.

**Access from anywhere.** In `front-door` mode the dashboard is a normal HTTPS site on your domain,
behind WAF and Cognito (or your own OIDC identity provider, see [Sign-in](#sign-in-cognito-or-oidc)),
so a phone browser is a first-class client.

**A shared team workspace.** Crew's memory, lessons and skills accumulate in one place. Cognito
(or your OIDC identity provider) controls who reaches the dashboard; `OwnerTag` lets you run more than one Gateway in the same
account without name collisions.

**A private deployment for sensitive work.** The whole thing sits in your account, in private
subnets, with conversation content in a bucket encrypted by a customer-managed key.

## How it works

`AccessMode=front-door` builds the top two groups. `AccessMode=ssm-only` builds neither.

```mermaid
flowchart LR
    subgraph pub["Public internet"]
        browser["Browser / phone"]
        client["Desktop client"]
    end

    subgraph front["Front door — AccessMode = front-door only"]
        r53["Route 53<br/>A-record alias<br/>needs YOUR hosted zone"]
        waf["AWS WAF · CLOUDFRONT scope<br/>rate limit 2000/IP → Block<br/>AWSManagedRulesCommonRuleSet"]
        cf["CloudFront<br/>TLS · CachingDisabled<br/>AllViewer origin policy"]
        cognito["Cognito (default) · hosted UI · user pool<br/>MfaMode ON/OPTIONAL/OFF<br/>or your OIDC IdP (AuthProvider=oidc)"]
    end

    subgraph vpc["VPC — private subnets · no public IP · IMDSv2"]
        subgraph az["One Availability Zone, pinned"]
            alb["Internal ALB<br/>HTTPS listener<br/>authenticate-cognito<br/>or authenticate-oidc"]
            ec2["EC2 Graviton4<br/>Docker + systemd<br/>gateway :5476"]
            asg["Auto Scaling group<br/>min = max = desired = 1"]
        end
        mt["S3 Files<br/>mount target"]
    end

    subgraph data["Durable state — DeletionPolicy Retain"]
        bucket["S3 state bucket<br/>versioned · SSE-KMS"]
        logs["S3 log bucket<br/>ALB access logs"]
        kstate["KMS key<br/>state"]
    end

    subgraph ops["Secrets and observability"]
        sm["Secrets Manager<br/>4 secrets · fetched at boot"]
        ksec["KMS key<br/>secrets"]
        cw["CloudWatch<br/>container logs<br/>3 custom metrics"]
        sns["SNS → email<br/>5 alarms"]
    end

    browser --> r53
    r53 --> waf
    waf --> cf
    cf -->|"VPC origin · SNI must match the cert"| alb
    alb <-->|"server-side code exchange<br/>needs 443 egress"| cognito
    alb -->|"HTTP :5476"| ec2
    alb -.->|"access logs"| logs
    client -.->|"SSM port forward · only path in ssm-only"| ec2
    asg -.->|"replaces a dead host in 134s"| ec2
    ec2 -->|"NFS · the data home"| mt
    mt --> bucket
    ec2 -->|"instance role, at boot"| sm
    ec2 -.->|"metrics + logs"| cw
    cw --> sns
    bucket --- kstate
    sm --- ksec

    classDef user fill:#F2F3F3,stroke:#5A6570,color:#16191F
    classDef sec fill:#DD344C,stroke:#8B1F2F,color:#FFFFFF
    classDef net fill:#8C4FFF,stroke:#5B2BB0,color:#FFFFFF
    classDef comp fill:#ED7100,stroke:#A34F00,color:#FFFFFF
    classDef store fill:#7AA116,stroke:#4F6B0E,color:#FFFFFF
    classDef obs fill:#E7157B,stroke:#8B0E4B,color:#FFFFFF

    class browser,client user
    class waf,cognito,kstate,ksec,sm sec
    class cf,alb,mt,r53 net
    class ec2,asg comp
    class bucket,logs store
    class cw,sns obs
```

The Gateway runs as a Docker container under systemd on a Graviton instance in a private subnet.
Its data home is an S3-backed filesystem mounted over NFS, so memories, conversations, cron
definitions, skills and the signed-in CLI credential store all live in a versioned S3 bucket rather
than on the instance. Boot is four systemd units in order: mount the data home, fetch secrets with
the instance role, start the Gateway, start a health timer that publishes three CloudWatch metrics.
The mount is the container user's HOME (`/mnt/crewhome` on the host, `/home/kirocrew` in the container)
and Crew's own state is in the standard place under it, `KIROCREW_HOME=/home/kirocrew/.kiro/crew`; the
Node.js and npm packages of `ExtraNpmPackages`, kiro-cli's own `~/.kiro` tree and the kiro-cli sign-in
(`xdg-data`) sit beside it. A data home from an older template (Crew state at the mount root) is moved
into place once, by `crew-migrate.py`, before the Gateway's first start (see `runbook.md`, "Data home
layout and the one-time migration").

Because nothing durable is on the instance, the Auto Scaling group can replace it freely. The group
is fixed at one instance — the data home is SQLite, so a second writer is not safe — and exists
only to self-heal.

In `ssm-only` mode there is no Route 53 record, no WAF, no CloudFront, no ALB and no Cognito or OIDC sign-in, and
therefore no certificate and no domain requirement. You reach the dashboard by forwarding a port
over AWS Systems Manager.

## Prerequisites

**`front-door` must be deployed in us-east-1.** CloudFront's viewer certificate and a
`CLOUDFRONT`-scoped WAF web ACL can only exist in us-east-1. The template asserts this for
`front-door` and fails fast. `ssm-only` is not pinned: pass `--region <r>` to `scripts/deploy.sh`
(default `us-east-1`) for a region where S3 Files is available. Region availability of S3 Files
is not verified here; `deploy.sh` checks that the API answers.

### Tools on your machine

| Requirement | Notes |
|---|---|
| AWS CLI v2 | Recent enough to include `s3files`. The scripts fall back to boto3, so an older CLI works if botocore is current. |
| `cfn-lint` | `pip install cfn-lint`. `scripts/deploy.sh` refuses to run without it. |
| Python 3 | Used by the scripts for JSON and CIDR arithmetic. |
| `gh`, authenticated | Only for `scripts/verify-image.sh`. Docker is **not** required. |
| Auto Scaling service-linked role | `AWSServiceRoleForAutoScaling` must exist in the account (it does once anything has used Auto Scaling). `deploy.sh` checks and prints the fix: `aws iam create-service-linked-role --aws-service-name autoscaling.amazonaws.com`. |
| Credentials that can create IAM roles | The stack creates two IAM roles, two KMS keys, Cognito, CloudFront and WAF. A read-only or narrowly-scoped role will fail partway through and roll back. |

An S3 staging bucket is not something you provide. The template is 77 KB, past CloudFormation's
51,200-byte inline limit, so `deploy.sh` creates one (private, encrypted) if absent and uploads the
template before deploying.

### If `AccessMode=front-door`: three things must exist first

Owning a domain is not sufficient on its own.

1. **A registered domain.** `authenticate-cognito` (and `authenticate-oidc`) is valid only on an HTTPS listener, that listener
   needs a certificate matching the host CloudFront forwards, and ACM will not issue for a
   `cloudfront.net` name.
2. **A Route 53 public hosted zone for that domain, in the same AWS account.** The stack creates an
   `AWS::Route53::RecordSet` alias pointing at the distribution, so it needs a `HostedZoneId` it can
   write into. A domain registered elsewhere works only if you delegate it to a Route 53 hosted zone
   here, or you remove the record from the template and create the alias yourself.
3. **An ACM certificate in us-east-1, status `ISSUED`, covering `DomainName`.** Bring your own; the
   template does not request or validate one. `deploy.sh` checks the status and refuses to continue
   if it is anything but `ISSUED`. A wildcard works, and **one certificate serves both** the
   CloudFront viewer connection and the ALB listener because the region is pinned.

If you set `AuthProvider=oidc` there is a fourth: **an OIDC client at your identity provider, and its
secret in Secrets Manager.** See [Sign-in: Cognito or OIDC](#sign-in-cognito-or-oidc). With the default
`AuthProvider=cognito` you need nothing else.

Without a domain, use `AccessMode=ssm-only`. You lose the browser front door and reach the dashboard
over a forwarded port instead; nothing else changes.

### If `NetworkMode=existing`: what your VPC must already satisfy

`deploy.sh` verifies all of these before creating anything, and blocks with the offending resource
named:

- **Exactly two private subnets, in two distinct Availability Zones**, both belonging to the `VpcId`
  you give. The ALB requires two.
- **A default route to a NAT gateway or transit gateway on both.** The host pulls a container image
  and reaches the Kiro model endpoint.
- **VPC DNS hostnames and DNS resolution both enabled.** The mount resolves its target by hostname.
- **S3 Files must support a mount target in the first subnet's Availability Zone.** No API answers
  this, so the script says so rather than implying it verified it.
- **No other security group in the VPC admitting your Crew subnets by CIDR.** See
  [Shared VPCs](#shared-vpcs).

## Deploy

```bash
git clone https://github.com/aidin-repo/kirocrew-on-aws.git && cd kirocrew-on-aws

# 1. Confirm the image you are about to run, and get its digest.
scripts/verify-image.sh stable

# 2. Fill in your values.
cp infra/params.example.json infra/params.json
$EDITOR infra/params.json

# 3. Check everything without creating any infrastructure.
scripts/deploy.sh --params infra/params.json --validate-only

# 4. Deploy.
scripts/deploy.sh --params infra/params.json
```

`infra/params.json` is gitignored. Do not commit it.

`deploy.sh` also takes `--stack <name>` (default `kirocrew`), `--profile <name>` and
`--template <path>`.

**One caveat on `--validate-only`:** it creates no stack and no infrastructure, but it is not
literally side-effect free. `validate-template` cannot accept a body over 51,200 bytes, so a
template this size must be validated from S3 — which means the staging bucket is created (if absent)
and the template object uploaded before validation runs.

### Parameters

| Parameter | Default | Notes |
|---|---|---|
| `AccessMode` | `ssm-only` | `front-door` requires a domain and one ACM cert |
| `NetworkMode` | `existing` | `existing` reuses your VPC and NAT, usually at no extra cost |
| `VpcId`, `PrivateSubnetIds` | — | Required when `NetworkMode=existing`. Two private subnets in distinct AZs |
| `VpcCidr` | `10.20.0.0/16` | Only used when `NetworkMode=create` |
| `EgressMode` | `nat-instance` | Only used when `NetworkMode=create`. `nat-instance` is roughly a quarter to a fifth the cost of `nat-gateway` (about $9-10/month against $33+, approximate). It is a single instance in a single AZ with no self-healing |
| `DomainName`, `HostedZoneId` | — | Required when `AccessMode=front-door` |
| `CertificateArn` | — | One ACM cert in us-east-1 covering `DomainName`; serves CloudFront **and** the ALB |
| `InstanceType` | `r8g.large` | Graviton4, 2 vCPU / 16 GiB, ~$86/mo. Subagent concurrency scales with **memory**, so `r8g.xlarge` is the lever for wider fan-out |
| `AuthProvider` | `cognito` | `front-door` only; ignored in `ssm-only`. `cognito` (default) is the Cognito user pool this stack has always created. `oidc` signs people in at your own OpenID Connect identity provider. See [Sign-in: Cognito or OIDC](#sign-in-cognito-or-oidc) |
| `MfaMode` | `ON` | Cognito only (`AuthProvider=cognito`). `ON` / `OPTIONAL` / `OFF`. Only weaken deliberately: this is a public endpoint fronting a shell-capable agent |
| `OidcIssuer`, `OidcAuthorizationEndpoint`, `OidcTokenEndpoint`, `OidcUserInfoEndpoint` | — | `AuthProvider=oidc` only: **all four required**, each starting with `https://`. Copy `issuer`, `authorization_endpoint`, `token_endpoint` and `userinfo_endpoint` from your IdP's `/.well-known/openid-configuration`. Leave empty with `cognito` |
| `OidcClientId` | — | `AuthProvider=oidc` only, required. Client id of the confidential web client you registered at the IdP |
| `OidcClientSecretArn` | — | `AuthProvider=oidc` only, required. ARN of a Secrets Manager secret holding the client secret. Never the secret itself |
| `OidcScope` | `openid` | `AuthProvider=oidc` only. Scopes requested at the IdP. Must include `openid`. Use `openid email` if your IdP returns email only when asked |
| `OidcSessionTimeout` | `28800` | `AuthProvider=oidc` only. ALB session length in seconds, 60 to 604800. `28800` is 8 hours. In `cognito` mode the session is fixed at 28800 |
| `ContainerImageDigest` | pinned | The multi-arch **index** digest, not a per-architecture one. Re-resolve with `verify-image.sh` |
| `DataHomeUid`, `DataHomeGid` | `1000` | Create-only on the access point: changing either **replaces** it |
| `LogRetentionDays` | `30` | CloudWatch log retention |
| `NotificationEmail` | — | Alarm destination. Must be confirmed after deploy |
| `OwnerTag` | `kirocrew` | Distinguishes multiple Gateways in one account; globally unique names derive from stack name plus this |
| `KiroSsoStartUrl`, `KiroSsoRegion` | — | Optional, any `AccessMode`. The IAM Identity Center access portal URL (`https://…/start`) and its region that the crew's **Company sign-in** form starts filled in with. Empty = nothing is set and an existing value is never cleared. See [Company sign-in defaults](#company-sign-in-defaults) |
| `ExtraNpmPackages` | — | Optional, any `AccessMode`. Comma- or space-separated npm registry specs the host installs into the data home before the gateway starts, such as the ACP adapters of the coding agents. Empty = nothing is downloaded, installed or checked. **The crew image has no Node.js, so a non-empty value also downloads a pinned Node.js** (`NodeVersion`) into the data home, and needs `curl` and `python3` in the image or the gateway does not start. See [Pre-installing agent CLIs](#pre-installing-agent-clis) |
| `NodeVersion` | `24.23.0` | Exact Node.js version (the Krypton LTS line) downloaded from nodejs.org when `ExtraNpmPackages` is not empty. The template pins the SHA-256 of `24.23.0`, `26.14.0` and `22.23.5`; any other version needs `NodeSha256`. Ignored when `ExtraNpmPackages` is empty |
| `NodeSha256` | — | Optional. SHA-256 of `node-v<NodeVersion>-linux-arm64.tar.gz` from that release's `SHASUMS256.txt`. Empty uses the hash pinned in the template. The host refuses a download whose hash differs |
| `AutoSignin` | `off` | `AuthProvider=oidc` only. `on` adds the ALB path `/signin` and a sign-in bridge on the host, so a person who passed the front-door sign-in lands in the dashboard without a hand-made token. Everyone the front door admits becomes the dashboard owner. See [Automatic sign-in](runbook.md#automatic-sign-in) |
| `AutoSigninRedirect` | `off` | Needs `AutoSignin=on`. `on` sends a page load that has no dashboard session cookie to `/signin`. Turn it on after `/signin` works |
| `AutoSigninAllowedEmails` | — | Optional comma-separated email list for `/signin`. Empty = everyone the front door admits |

### Company sign-in defaults

`KiroSsoStartUrl` and `KiroSsoRegion` (both optional, default empty) fill in the crew's Company sign-in form
(Crew keys `agent.kas_sso_start_url` and `agent.kas_sso_region`, no restart needed). When a parameter is
non-empty the host sets its key before every Gateway start, only if the value differs. **Empty means unchanged**:
nothing is called and a value you set by hand is never cleared. A non-empty parameter wins over a hand-set value
at the next restart. Setting one on an existing stack changes the LaunchTemplate, so the Auto Scaling group
replaces the instance once. To apply the same on a live host without a stack update, see the
[runbook](runbook.md#company-sign-in-defaults-agentkas_sso_start_url-and-agentkas_sso_region).

### Pre-installing agent CLIs

The gateway runs inside the crew container, so an `npm i -g` on the host is invisible to it, and the crew image has
**no Node.js and no npm**. When `ExtraNpmPackages` (optional, default empty) is not empty the host therefore does two
things, both into the data home, where they survive host replacement: it downloads a pinned Node.js, then installs the
listed npm packages with that Node's npm. Use it for the ACP adapters of the coding agents, pinned:

```
@agentclientprotocol/claude-agent-acp@<version>,@agentclientprotocol/codex-acp@<version>,@github/copilot@1.0.100
```

- **Trigger.** The value is written to the root-only `/etc/crew/crew.env` as `CREW_NPM_PACKAGES`, next to
  `CREW_NODE_VERSION` and `CREW_NODE_SHA256`. Two lines of the gateway unit run `crew-npm.sh`. An empty value does
  nothing: no container, no download, no dependency.
- **Node.** One one-shot container (same image, seccomp profile and mount as the gateway) runs `crew-node.py`, a small
  Python script that cfn-init writes to the host. It uses the `curl` and `python3` that the image already has. It
  downloads `https://nodejs.org/dist/v<NodeVersion>/node-v<NodeVersion>-linux-arm64.tar.gz`, compares the SHA-256 with
  the hash pinned in the template (or `NodeSha256`) and refuses on any difference. It checks every tar member before it
  unpacks anything (no absolute or `..` name, no setuid bit, no hard link or device, symlinks only inside the tree), unpacks
  into a temporary directory on the data home and renames it to `/home/kirocrew/.node/current`. A failure leaves nothing
  at `current`. `include/` and `share/` are not unpacked.
- **Registration.** The gateway unit passes `-e KIROCREW_NODE_BIN_DIR=/home/kirocrew/.node/current/bin`. Crew puts that
  directory first on the PATH it builds for the adapters, so their `#!/usr/bin/env node` finds Node. (Crew's
  `node-bin-dir` marker file is not used: Crew does not read it for adapters.) The variable is harmless when the
  directory does not exist.
- **Install.** A second one-shot container runs that Node's `npm install -g --prefix /home/kirocrew/.npm-packages
  --ignore-scripts`. Crew already searches `~/.npm-packages/bin` for the adapters. A marker file records the image
  digest, the Node version and the exact list: the first boot installs, later boots skip, a changed list, Node version or
  image installs again. A failed download or install is logged, writes no marker, and does not stop the gateway; the
  next start retries.
- **Dependency.** A non-empty value requires `curl` and `python3` in the crew image. A first step checks that in the
  same image, and if either is missing **the gateway does not start**, with one line naming the setting. The answer is
  fixed by the image digest, so `scripts/deploy.sh` runs the same check before it updates the stack. Reaching
  nodejs.org is not part of that check: a flaky network only delays the packages.
- **Safety.** The parameter accepts registry specs only (letters, digits and `@ / . _ - ~ ^`, no quotes, `$`, `;`,
  `|`, `&`, no `user/repo` or URL). The download is pinned by hash, not by trusting nodejs.org. npm lifecycle scripts
  do not run (`--ignore-scripts`); the code in the packages still runs as the crew user, and so does the downloaded
  Node. Pin every version and review the packages.

The runbook has the live-host steps (no stack update), how to see what is installed, and how to change versions:
[Pre-installing agent CLIs](runbook.md#pre-installing-agent-clis).

### Two steps that need a human after `deploy.sh` finishes

Neither can be automated, and the deployment is not usable until both are done.

People other than the deployer need SSM permissions to reach the host: see [infra/user-access-policy.md](infra/user-access-policy.md) for a least-privilege policy.

**1. Confirm the SNS subscription email.** AWS sends it to `NotificationEmail`; until you click it,
no alarm can reach you.

**2. Sign in `kiro-cli` on the host.** A device-code flow over Session Manager:

```bash
INSTANCE=$(aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$ASG" \
  --query 'AutoScalingGroups[0].Instances[0].InstanceId' --output text)
aws ssm start-session --region us-east-1 --target "$INSTANCE"

sudo docker exec -it crew kiro-cli login --use-device-flow --license pro
```

Both flags matter. `--use-device-flow` avoids a browser launch that cannot work on a headless host,
and `--license pro` selects Identity Center rather than a Builder ID. Agent sessions fail until this
completes, and the `GatewayHealthy` alarm fires in the meantime — expected during bootstrap.
`runbook.md` covers the details, including the token that lasts five minutes regardless of `--ttl`.

### Shared VPCs

Reusing a VPC is the cheapest option and usually right. But this host runs an agent with shell
access, an instance role, and internet egress. Group-ID rules mean this stack grants nothing to
anything else; the reverse is not guaranteed. Another workload with a CIDR-based inbound rule
covering the Crew subnets is laterally reachable from a prompt-injected agent.

`deploy.sh` **blocks** on that and prints the offending rules. To accept it deliberately:

```bash
KIROCREW_ACCEPT_SHARED_VPC=1 scripts/deploy.sh --params infra/params.json
```

If the VPC already hosts another agentic system with its own IAM roles, consider
`NetworkMode=create` with `EgressMode=nat-instance` instead: a dedicated network for about $9-10 a
month (a single NAT instance in one AZ, with no self-healing).

## Sign-in: Cognito or OIDC

`AuthProvider` (front-door only; ignored in `ssm-only`) chooses who signs people in. Both modes sit behind
the same WAF, CloudFront and internal ALB, and both are followed by Crew's own session token.

| | `AuthProvider=cognito` (default) | `AuthProvider=oidc` |
|---|---|---|
| ALB action | `authenticate-cognito` | `authenticate-oidc` |
| User store | Cognito user pool this stack creates | Your identity provider (IdP) |
| MFA | `MfaMode` (default `ON`) | Whatever your IdP enforces |
| You must provide | Nothing extra | An OIDC client at the IdP, its secret in Secrets Manager, four endpoint URLs |
| Parameters used | `MfaMode` | `Oidc*` (below) |

**Cognito is the default and is unchanged.** A params file with no `AuthProvider` key behaves exactly as it
did before this parameter existed: the same Cognito resources, the same listener action, the same outputs.

### OIDC mode

With `AuthProvider=oidc` the ALB uses its native `authenticate-oidc`, so any OpenID Connect identity
provider that supports the authorization-code flow with a client secret works. The stack has no default
IdP: you give it four endpoint URLs, a client id and the ARN of a client secret. The Cognito resources are
still created and simply unused in this mode (see [Switching an existing stack](#switching-an-existing-stack)).

#### What to create at any IdP

1. **A confidential web client** (also called a web application, or a client with a secret), using the
   **authorization code** flow.
2. **Redirect URI:** `https://<DomainName>/oauth2/idpresponse`. It must match exactly, with no trailing slash.
   The `OidcRedirectUri` stack output prints it.
3. **Scopes:** `openid`. Add `email` if your IdP returns the email claim only when asked, and set `OidcScope`
   to match (for example `openid email`).
4. **Create a client secret** and copy it when it is shown. Many IdPs expire secrets: set a reminder before
   the expiry date, because when it lapses sign-in fails for everyone.
5. **Store the secret** in Secrets Manager in the same account and region as the stack. The
   `SecretString` must be the bare secret, not JSON:

   ```bash
   aws secretsmanager create-secret --region us-east-1 --name kirocrew/oidc-client \
     --secret-string "$(read -rs s; printf %s "$s")"
   ```

   Put the returned `ARN` in `OidcClientSecretArn`. The deploying role needs
   `secretsmanager:GetSecretValue` on it, because CloudFormation resolves it at deploy time.
   The listener only re-reads the secret when its properties change, so rotating the value in place is
   not picked up until a listener property changes, and sign-in then breaks without warning once the
   IdP expires the old secret. **To rotate: create a new secret (new ARN) and update the stack with that ARN.**
6. **Read the discovery document** at `https://<idp-host>/.well-known/openid-configuration` and copy four
   values into the stack parameters. Set `OidcClientId` to the client id and `OidcClientSecretArn` to the
   ARN from step 5.

   | Discovery field | Parameter |
   |---|---|
   | `issuer` | `OidcIssuer` |
   | `authorization_endpoint` | `OidcAuthorizationEndpoint` |
   | `token_endpoint` | `OidcTokenEndpoint` |
   | `userinfo_endpoint` | `OidcUserInfoEndpoint` |

   All four are required and must start with `https://`. The ID token must be signed and the user info
   endpoint must answer for the access token. The ALB reads `sub` and `email`.
7. **Decide who may sign in, at the IdP.** The ALB does not filter by claim: anyone the IdP lets through
   the client reaches the dashboard. Restrict the client to the users or groups you want (an assignment,
   an access policy or an internal-only client, depending on the IdP).
8. **Network:** the ALB calls the token and user info endpoints itself, so those hosts must be reachable
   over 443 from the ALB subnets (a NAT route). An IdP that is only reachable inside a private network
   will not work.

Copy `infra/params.example.oidc.json` for a ready-made OIDC params file.

#### Example values for common IdPs

Examples only, not defaults. The IdP's own discovery document is authoritative: if a value here differs
from it, use the discovery document. Replace the `<...>` placeholders.

| Parameter | Microsoft Entra ID (v2.0) | Okta (org authorization server) | Google |
|---|---|---|---|
| `OidcIssuer` | `https://login.microsoftonline.com/<tenant-id>/v2.0` | `https://<okta-domain>` | `https://accounts.google.com` |
| `OidcAuthorizationEndpoint` | `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/authorize` | `https://<okta-domain>/oauth2/v1/authorize` | `https://accounts.google.com/o/oauth2/v2/auth` |
| `OidcTokenEndpoint` | `https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token` | `https://<okta-domain>/oauth2/v1/token` | `https://oauth2.googleapis.com/token` |
| `OidcUserInfoEndpoint` | `https://graph.microsoft.com/oidc/userinfo` | `https://<okta-domain>/oauth2/v1/userinfo` | `https://openidconnect.googleapis.com/v1/userinfo` |

| Parameter | Keycloak | Auth0 |
|---|---|---|
| `OidcIssuer` | `https://<host>/realms/<realm>` | `https://<tenant>.<region>.auth0.com/` (note the trailing slash) |
| `OidcAuthorizationEndpoint` | `https://<host>/realms/<realm>/protocol/openid-connect/auth` | `https://<tenant>.<region>.auth0.com/authorize` |
| `OidcTokenEndpoint` | `https://<host>/realms/<realm>/protocol/openid-connect/token` | `https://<tenant>.<region>.auth0.com/oauth/token` |
| `OidcUserInfoEndpoint` | `https://<host>/realms/<realm>/protocol/openid-connect/userinfo` | `https://<tenant>.<region>.auth0.com/userinfo` |

Notes per IdP:

- **Microsoft Entra ID:** register an app with the Web platform and set `requestedAccessTokenVersion` to `2`
  in the app manifest so the v2.0 issuer matches. The registration may be multi-tenant, but the three endpoint
  values (`https://login.microsoftonline.com/<tenant-id>/v2.0`, `.../oauth2/v2.0/authorize`,
  `.../oauth2/v2.0/token`) must carry the tenant ID of the directory the users sign in from. Users from another
  tenant get `AADSTS50020` unless their own tenant ID is used. The admin of that tenant must grant consent once at
  `https://login.microsoftonline.com/<tenant-id>/adminconsent?client_id=<app-id>`. To restrict sign-in, set
  **Assignment required** on the app's Enterprise application (invite-only) and assign users or groups.
  `<tenant-id>` is the Directory (tenant) ID. `graph.microsoft.com` also needs 443 egress.
- **Okta:** a custom authorization server uses `https://<okta-domain>/oauth2/<server-id>` as the issuer, with
  `.../v1/authorize`, `.../v1/token` and `.../v1/userinfo` under it. Check the discovery document of the server
  you use. Restrict sign-in with the app's assignments.
- **Google:** any Google account can sign in unless the OAuth consent screen is set to Internal (Google
  Workspace only). An OAuth client has no per-user assignment.
- **Keycloak:** older versions (before 17, or the legacy distribution) put `/auth` before `/realms`. Check
  the discovery document.
- **Auth0:** the issuer ends with `/`, and a custom domain changes every host. Check the discovery document.
- **AWS IAM Identity Center:** not listed. Its customer-managed applications are SAML-based and this has not
  been confirmed to work as an OIDC IdP for the ALB. Check the discovery document or the AWS docs before
  relying on it, or federate it into one of the IdPs above.

#### Session length

`OidcSessionTimeout` is how long the ALB keeps a user signed in before sending them back to the IdP.
The default is `28800` (8 hours, the same as Cognito mode). Use `604800` (7 days, the ALB maximum) at the
price of a stolen cookie living longer. Allowed range: 60 to 604800.

### Switching an existing stack

The Cognito user pool, app client, hosted UI domain and client-secret object are created whenever
`AccessMode=front-door`, in **both** modes. `AuthProvider` only changes which action the ALB listener
and the `/api/*` rule use. So:

- **Cognito to OIDC:** CloudFormation updates the listener and the rule in place. **Nothing is deleted
  or replaced**, so the Cognito users survive. People can no longer sign in through Cognito; they sign in
  at the IdP. `deploy.sh` prints a warning when it sees this switch. Expect everyone to sign in again; how
  the ALB treats session cookies issued under the old action is not verified.
- **OIDC back to Cognito:** the same, in reverse. Your Cognito users are still there.
- **Cost of that choice:** an OIDC-only stack still carries an unused Cognito user pool and domain
  (it has no active users, and Cognito bills per active user; the empty secret object costs the same as
  in Cognito mode). To remove them, switch to OIDC first, confirm sign-in works, then delete
  `CognitoClientSecret`, `UserPool`, `UserPoolClient`, `UserPoolDomain` and their two outputs from the
  template in a separate change. That is deliberate and irreversible for the users in the pool.

A new `AuthProvider` value is picked up on the next `deploy.sh` run with the updated params file.

## Using it

### Reach the dashboard

In `front-door` mode, open the `DashboardUrl` output. With `AuthProvider=cognito`, create your user in
the Cognito user pool first — self-signup is disabled. With `AuthProvider=oidc`, sign in with a user from
your identity provider; the stack has no user store of its own, so access is whatever your IdP assigns to
the OIDC client.

In `ssm-only` mode, forward the port, then open `localhost:5476`:

```bash
aws ssm start-session --region us-east-1 --target "$INSTANCE" \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["5476"],"localPortNumber":["5476"]}'
```

Either way, Crew mints its own session token on the host:

```bash
sudo docker exec crew kirocrew token --ttl 12h
```

The printed URL names `localhost`; behind the front door, substitute your own domain or paste the
bare token into the dashboard's banner field. Mint immediately before use.

### Pause and resume

**To pause, scale to zero. Do not stop the instance.** An ASG reads a stopped instance as unhealthy
and terminates it, so stopping destroys the host instead of pausing it.

```bash
ASG=$(aws cloudformation describe-stacks --stack-name <stack> \
  --query 'Stacks[0].Outputs[?OutputKey==`AutoScalingGroupName`].OutputValue' --output text)
aws autoscaling set-desired-capacity --auto-scaling-group-name "$ASG" --desired-capacity 0
aws autoscaling set-desired-capacity --auto-scaling-group-name "$ASG" --desired-capacity 1
```

### Find the live instance

There is no fixed instance id:

```bash
aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names "$ASG" \
  --query 'AutoScalingGroups[0].Instances[0].InstanceId' --output text
```

### Check health

```bash
systemctl is-active crew-mount.service crew-secrets.service crew-gateway.service crew-health.timer
sudo docker exec crew kirocrew doctor
sudo docker logs --tail 100 crew
```

`crew-health.sh` publishes `GatewayHealthy`, `DataHomeReadable` and `BucketAccessible` to namespace
`KiroCrew/<stack-name>`, all with no dimensions so they stay alarmable across instance replacement.
Five alarms notify the SNS topic. S3 Files publishes its own metrics under `AWS/S3/Files` — watch
`PendingExports` and `ExportFailures`.

### Measured recovery

All tested on a live deployment:

| Action | Instance | Time to healthy |
|---|---|---|
| Reboot | kept | under 90s; ASG does not react |
| Terminate | replaced automatically | 134s |
| Stop | terminated and replaced | 237s |

Sentinel ETag and the kiro-cli credential store came through all three byte-identical, so a
replacement host resumes already signed in. `scripts/rebuild-drill.sh` runs this drill for you:
terminate through the ASG, time recovery, assert integrity.

### Rotate a secret

Update the value in Secrets Manager, then restart. No rebuild, no template change.

```bash
sudo systemctl restart crew-gateway.service
```

`runbook.md` is the full operational reference: access, bootstrap, health, self-heal behaviour,
storage facts to know before trusting a restore, and troubleshooting for the failure modes that
produce misleading symptoms.

The Gateway host seeds a few state files before each start because S3 Files has no hard links; if
you see "Session expired" after every restart or `REFUSING to launch` in the log, read
`runbook.md`, "Why the host seeds files (S3 Files has no hard links)".

## Cost

Not priced against the calculator; these are magnitudes.

| Configuration | Rough monthly |
|---|---|
| `ssm-only` + `NetworkMode=existing` | An instance and a bucket. The cheapest useful shape |
| `ssm-only` + `NetworkMode=create` + `nat-instance` | Above, plus about $9-10 (small instance and public IPv4; single AZ, no self-healing) |
| `front-door` + `NetworkMode=create` + `nat-gateway` | Above, plus roughly $32 NAT and $16–22 ALB |

The instance dominates in every case (~$86/mo for `r8g.large`), and a Savings Plan is the main lever
on a 24/7 workload. Two KMS keys add $2/mo; `BucketKeyEnabled` keeps KMS request charges negligible.
Scaling to zero removes most of the bill; the ALB, CloudFront and NAT keep charging.

**On VPC endpoints.** Kiro publishes PrivateLink service names (`com.amazonaws.us-east-1.q`,
`com.amazonaws.us-east-1.codewhisperer`), and with private DNS enabled `runtime.us-east-1.kiro.dev`
resolves through them, so a zero-egress deployment is achievable. It is a data-perimeter measure,
not a saving: the eleven or so interface endpoints bill well above a single NAT gateway. Boot
currently fetches the seccomp profile from GitHub, so a zero-egress deployment must stage that file
itself.

## Security posture

- Instance in a private subnet, no public IP, no key pair, IMDSv2 required with hop limit 1.
- In `ssm-only` mode the host security group has **no ingress rule at all**.
- Three layers in `front-door` mode: WAF and CloudFront, then Cognito (or your OIDC IdP when
  `AuthProvider=oidc`), then Crew's own minted session token. The sign-in layer is additive and never
  replaces Crew's token.
- The state bucket is encrypted with a customer-managed key, versioned, Block Public Access fully on,
  and denies non-TLS requests.
- Crew's OS sandbox stays enabled, via upstream's seccomp profile pinned by SHA256, rather than by
  disabling it. Boot fails closed on mismatch.
- Secrets live in Secrets Manager and are fetched by the instance role at boot. No secret value
  appears in the template, in parameters, in user data, or in any log.

**Two honest limits.**

The state key's policy is a single `DelegateToIam` statement, and the bucket policy only denies
non-TLS. So any principal in the account with S3 and KMS permissions can read conversation content —
the customer-managed key currently buys rotation control, a distinct ARN and a kill switch, not
isolation from your own admin role. Restricting decrypt to the instance role is a deliberate next
step, and it means locking yourself out too.

cgroup v2 scope enforcement is unavailable, because the container has no `systemd-run`. The
user-namespace sandbox still isolates each agent subprocess, but there is no memory or process-count
ceiling on it: instance memory is the only backstop against a runaway.

## Availability

Bounded to one AZ, deliberately. There is one S3 Files mount target, and an instance launched in
another AZ cannot reach it and fails closed at `crew-mount.service`, so the ASG is pinned to that
subnet. An AZ outage is an outage. A second mount target would widen this, but the single-writer
SQLite constraint means it buys faster recovery, not redundancy.

## Repository layout

```
infra/kirocrew.yaml           the entire stack (82 resources, ~1850 lines)
infra/params.example.json     copy to params.json and edit
scripts/deploy.sh             pre-flight, lint, stage, deploy; --validate-only creates no stack
scripts/verify-image.sh       resolve the image digest and verify SLSA provenance
scripts/rebuild-drill.sh      terminate via the ASG, time recovery, assert integrity
runbook.md                    bootstrap, access, self-heal behaviour, troubleshooting, rotation
blog-post.md                  a walkthrough of the deployment
.cfnlintrc.yaml               suppresses one stale-schema false positive, with the reason
.kiro/specs/                  the requirements/design/tasks that drove this build
```

The spec documents under `.kiro/specs/` are a **historical record, not documentation**: where they
and this README disagree, the README and `runbook.md` are authoritative, because they were revised
against the deployed system and the specs were not.

Not published: `docs/` holds the raw pre-flight and storage-verification records for the account this
was developed against, down to VPC, subnet, filesystem and instance ids, so it is gitignored. Every
measurement worth having from it is quoted in this README and in `runbook.md`.

## Teardown

```bash
aws cloudformation delete-stack --region us-east-1 --stack-name <stack>
```

The state bucket, the file system, both KMS keys, the three hand-filled secrets, the user pool and
the log bucket carry `DeletionPolicy: Retain` (and `UpdateReplacePolicy: Retain`), so **your data
survives stack deletion** and you delete those yourself when you actually mean to. Deleting the
stack removes the Auto Scaling group, which terminates the instance. In `NetworkMode=existing` the
stack never owned your VPC or NAT, so neither is touched.

As an extra guard, turn on termination protection, so `delete-stack` fails until you switch it off:

```bash
aws cloudformation update-termination-protection --region us-east-1 --stack-name <stack> --enable-termination-protection
```

The same mechanism applies to a failed create: rollback retains these resources, and the next deploy
under the same stack name collides with them. Either delete the leftovers or use a different stack
name. The full order for removing them by hand is in the runbook's Teardown section.

## Related

- [Kiro Crew](https://github.com/kirodotdev/KiroCrew) — the project this deploys
- [Running 24/7](https://kiro.dev/docs/crew/running-24-7/) — upstream guidance on remote hosts
- [Crew security model](https://kiro.dev/docs/crew/security/) — the layers this relies on
