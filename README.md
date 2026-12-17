# yomo MCP server

A remote [MCP](https://modelcontextprotocol.io) server that lets an AI agent (Trae, Claude Code, Cursor, VS Code, …) query and manage your TiDB databases.

- **Endpoint:** `https://mcp.tidbkit.com/mcp`
- **Login:** your own account on `https://auth.tidbkit.com` (realm `mcp`), with 2FA
- **Credentials:** registered at `https://mcp-admin.tidbkit.com` and encrypted — see [§5](#5-how-your-credentials-are-stored-safely)
- **Private network (optional):** reach your TiDB Cloud cluster over AWS PrivateLink instead of the internet — see [§4](#4-use-a-private-endpoint-aws-privatelink)
- **Security:** how the service, the network and the containers are protected — see [§6](#6-how-the-service-is-protected)

Pick a path:

| Client | Method | Section |
| --- | --- | --- |
| Trae (local desktop), Claude Code, Cursor, VS Code | OAuth **PKCE** in the browser | [§1](#1-connect-with-pkce-browser-login) |
| Trae on a remote / headless host | **device-code script** + stdio bridge | [§2](#2-connect-from-a-remote-host-script) |

---

## 1. Connect with PKCE (browser login)

### 1.1 Save your TiDB credential (web)

1. Open **https://mcp-admin.tidbkit.com** and sign in — **MFA (OTP) is required**.
2. **Add connection**: host, port, database, username, password and **Network** (*Public*, or a private endpoint — [§4](#4-use-a-private-endpoint-aws-privatelink)) — it is tested before saving.
3. Set your **master passphrase**. It protects the stored credential and **cannot be recovered** if you forget it.

### 1.2 Configure the MCP server

Add a **remote (Streamable HTTP)** MCP server to your client:

```
https://mcp.tidbkit.com/mcp
```

| Client | How |
| --- | --- |
| Trae | Settings → MCP → Add → transport **Streamable HTTP** |
| Claude Code (VS Code) | [§3](#3-claude-code-in-vs-code) |
| Cursor / VS Code | add a Streamable HTTP MCP server |

### 1.3 Use the MCP server

The client opens the Keycloak login in a browser; after you approve, the tools appear:

`list_db_info` · `list_db_users` · `show_databases` · `switch_database` · `show_tables` · `db_query` · `db_execute` · `db_create_user` · `db_remove_user`

Then just ask, e.g. *“list my databases”* or *“run `SELECT count(*) FROM orders`”*.

---

## 2. Connect from a remote host (script)

Use this when Trae runs over SSH / in a container and cannot reach a browser callback.

### 2.1 Save your TiDB credential (web)

Same as [§1.1](#11-save-your-tidb-credential-web).

### 2.2 Download the scripts

```bash
mkdir -p ~/.yomo-mcp/bin && cd ~/.yomo-mcp/bin
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/http_bridge.py
curl -fsSLO https://raw.githubusercontent.com/luyomo/mcp-tidb/main/scripts/device_code_login.py
```

Keep both files in the same directory. `uv` provisions their dependencies automatically ([install uv](https://docs.astral.sh/uv/)).

### 2.3 Configure the MCP server

Add a **stdio** MCP server to Trae:

```json
{
  "mcpServers": {
    "tidb": {
      "command": "uv",
      "args": ["run", "/home/<you>/.yomo-mcp/bin/http_bridge.py"]
    }
  }
}
```

### 2.4 Get the device-code login

```bash
uv run ~/.yomo-mcp/bin/device_code_login.py --output ~/.yomo-mcp/tokens.json
```

Open the printed URL on any device (a phone works) and approve.

### 2.5 Start the MCP service

Enable the server in Trae. The bridge refreshes the token on its own; if the refresh token expires, the approval URL is written to `~/.yomo-mcp/login-url.txt`:

```bash
cat ~/.yomo-mcp/login-url.txt
```

---

## 3. Claude Code in VS Code

1. Install the **Claude Code** extension in VS Code (and the `claude` CLI).
2. Add the server and log in from the VS Code terminal:

```bash
claude mcp add --transport http tidb https://mcp.tidbkit.com/mcp
claude mcp login tidb
claude mcp list
```

Claude Code runs the OAuth (PKCE) flow itself — no bridge needed. Cursor and the VS Code Copilot agent work the same way: add `https://mcp.tidbkit.com/mcp` as a Streamable HTTP server.

---

## 4. Use a private endpoint (AWS PrivateLink)

A private endpoint lets the MCP server reach your TiDB Cloud cluster over AWS PrivateLink, inside AWS, instead of over the internet. Open **https://mcp-admin.tidbkit.com → Connections → Private endpoints**. Each region (`mcp-admin-us-east-1…`, `mcp-admin-ap-northeast-1…`) has its own endpoints.

### 4.1 Starter / Essential clusters (shared endpoint)

All Starter and Essential clusters of one region share TiDB Cloud's regional gateway, so a shared endpoint (marked *shared starter*) already exists and is **ready**. Nothing to request:

1. **Add connection** → **Network**: pick the shared endpoint. The host becomes the private gateway name, e.g. `gateway01-privatelink.us-east-1.prod.aws.tidbcloud.com`.
2. Enter your cluster's user name **with its prefix** (`<prefix>.<user>`): the gateway routes each login by that prefix.

### 4.2 Dedicated / Premium clusters (your own endpoint)

1. In the TiDB Cloud console, open the cluster's private endpoint settings and copy the **endpoint service name** (`com.amazonaws.vpce.<region>.vpce-svc-…`). It must be in the same region as this site.
2. **Private endpoints → Request a private endpoint**: display name, cluster type, service name. MFA is required.
3. The request moves through **requested → creating → pending acceptance**. Copy the **VPC endpoint ID** (`vpce-…`) the page shows and accept it in the TiDB Cloud console (as TiDB Cloud's private endpoint setup asks).
4. Once accepted, it moves to **enabling DNS → ready** and the page lists its private DNS names. A request not accepted within 7 days **expires** and its endpoint is removed.
5. **Add connection** → **Network**: pick the endpoint; the host must be one of its private DNS names.

Limits: your plan sets how many Dedicated endpoints you may have; only TiDB Cloud's own endpoint services (an allowlist of AWS accounts) are accepted; deleting an endpoint needs MFA and is refused while a request is in flight. Requests for the same endpoint service reuse one VPC endpoint, which is removed only when no request references it any more.

---

## 5. How your credentials are stored safely

Your database password is **never stored in plaintext at rest**. It is sealed with **two layers of AES-256-GCM**: an inner layer under a key derived from **your master passphrase** (`Argon2id` → `HKDF-SHA256`), and an outer layer under the regional **server key** `K_server`. Neither key alone opens it. Using it requires a **Keycloak** login with **MFA** and an **unlock** that you approve in the browser.

```mermaid
flowchart TB
    subgraph B["Your browser (admin page) — the passphrase never leaves it"]
        P["Master passphrase"] --> ARG["Argon2id<br/>64 MiB · t=3 · p=1"]
        ARG --> KU["K_user (32 B)"]
    end
    SALT["argon2_salt (16 B, not secret)<br/>from the meta DB"] --> ARG

    subgraph A["Admin backend (ECS Fargate, private subnet)"]
        SEAL["Inner: HKDF-SHA256(K_user) → AES-256-GCM<br/>Outer: AES-256-GCM under K_server<br/>AAD binds sub, cred_id, key version and the target"]
    end
    KU -->|"TLS, on save / unlock<br/>RAM only, never stored"| SEAL
    SM["AWS Secrets Manager<br/>K_SERVER_V1, V2, …"] -->|"injected by ECS at task start"| SEAL
    SEAL --> DB[("Meta DB (TiDB Cloud, PrivateLink only)<br/>argon2_salt · sealed blob · key version<br/>connection metadata")]

    subgraph M["MCP server (ECS Fargate, private subnet)"]
        MEM["RAM only: inner keys re-wrapped under a random<br/>per-unlock key; scoped to your sub and the<br/>credentials you chose; gone on LOCK, TTL or restart"]
    end
    A -->|"UNLOCK: private Service Connect listener<br/>+ bearer token (aud tidb-mcp-unlock, MFA, sign-in ≤ 10 min)"| M
    DB --> M
    M -->|"TLS"| T[("Your TiDB cluster<br/>public or PrivateLink")]
```

* **Two layers, two rotation paths.** `K_user` is derived **in your browser** from your passphrase and a per-user salt with **Argon2id** (`64 MiB`, `t=3`, `p=1`). The admin backend uses it with **HKDF-SHA256** and **AES-256-GCM** for the inner layer, then wraps that in an outer **AES-256-GCM** layer under `K_server` (`K_SERVER_V1`, `V2`, …). Rotating `K_server` re-wraps only the outer layer, so it needs no passphrase.
* **Bound to its context (`AAD`).** Both layers authenticate your identity (`sub`), the credential id, the key version and the target (`db_type`, `endpoint`, `port`, `db_name`, `user_name`). A row moved to another user or pointed at another host fails to decrypt instead of silently connecting elsewhere.
* **Checked, never stored.** Your passphrase is verified against a marker sealed under the same derivation, so a wrong passphrase is rejected without the passphrase ever being saved.
* **Unlock = keys in RAM, for a time you choose.** On unlock the admin page sends `K_user` once to the MCP server's **internal** listener (reachable only from the admin service inside the VPC, with a token that has audience `tidb-mcp-unlock`, MFA and a sign-in at most 10 minutes old). The server derives the inner keys of the credentials you selected, re-wraps them under a fresh random key generated for this unlock (never `K_server`) and discards `K_user`. They live **only in process memory**: never on disk, in logs or in the meta DB. They are dropped on **Lock**, when the **TTL you picked** runs out (choose one; *forever* lasts until the server restarts), or when the task restarts.
* **MFA + audience.** Keycloak enforces MFA. The MCP server checks the token signature, expiry, **audience** (`https://mcp.tidbkit.com`) and scope on every call, and serves only the connections owned by your `sub`.

A forgotten master passphrase cannot be recovered—re-register the credential to reset it.

---

## 6. How the service is protected

| Layer | Protection |
| --- | --- |
| **Identity** | Keycloak (`auth.tidbkit.com`, realm `mcp`) with **MFA**; tokens checked for signature, expiry and audience. Saving and testing connections, unlock, and deleting an endpoint also need MFA; unlock also needs a sign-in at most 10 minutes old. Every row belongs to one user (`sub`): nobody sees another user's connections or endpoints. |
| **Credentials** | Two-layer encryption ([§5](#5-how-your-credentials-are-stored-safely)): a stolen meta DB copy is useless without both `K_server` and your passphrase. |
| **Network** | Nothing listens on the internet: the public names are served through a **Cloudflare Tunnel** (outbound only). All tasks run in private subnets with no public IP. The meta DB is reached only over **PrivateLink**, and its security group admits only the MCP server, the admin backend and the endpoint worker. The MCP unlock listener is reachable only from the admin backend. |
| **Connection tests** | Before a connection is saved, the probe refuses loopback, link-local and the EC2 metadata address, ports other than 4000/3306, and the meta DB itself — on every route to it: private name, public name, raw IP, or another hostname with the meta DB's user prefix. |
| **Private endpoints** | Only the isolated **endpoint worker** may create or delete VPC endpoints. It has no network port; the admin backend only writes a request row. Its IAM role may create endpoints only for TiDB Cloud's service owners, only in this VPC, and only with its own tag; it can modify or delete only endpoints carrying that tag. Customer endpoints admit only the MCP server. The MCP server and admin backend have **no** AWS permissions. |
| **Containers** | Every task runs with a **read-only root filesystem**, as an **unprivileged user** (uid 10001), with **all Linux capabilities dropped** and **core dumps disabled**; only a per-task `/tmp` is writable. |
| **No shell into tasks** | ECS Exec is **off** on every service; the task roles **explicitly deny** its channel (`ssmmessages:*`); and it cannot run on a read-only root filesystem anyway. Tasks run on **AWS Fargate**: each in its own micro-VM, with no SSH, no host access and no `docker exec`. |
| **Monitoring** | EventBridge rules send an alert (SNS → e-mail) on: ECS Exec, service changes or a new task definition revision; IAM changes on the deployment's roles; any read or change of the deployment's secrets by anyone except ECS itself. All of it is also in the organization's CloudTrail. |

### Can anyone read the unlocked keys in memory?

Not through any normal path. There is no shell (above), and Fargate gives nobody access to the host. The only way in is for an **AWS account administrator** to change the deployment: enable Exec and remove the deny, or ship a different image. Either way:

* **the task must restart**, which wipes every unlocked key — users must unlock again, and only *later* unlocks could be exposed;
* **an alert fires** (task definition, service or IAM change), naming who did it.

To also *prevent* it, the organization can add a Service Control Policy denying `ecs:ExecuteCommand` and limiting service / task definition / role changes to a deploy role (example in `deploy/terraform/README.md`).

### What you can do

* Pick a **short unlock TTL** (hours, not *forever*) and **Lock** when you are done.
* Use a **long, unique master passphrase**: it is the second key of every credential.
* Give the MCP database user only the privileges the agent needs (e.g. read-only, one schema).
* Prefer a **private endpoint** for production clusters.

Remaining risks we accept today: a credential in use is necessarily in plaintext inside the MCP process while it connects; images come from a registry account, so whoever can push to it can ship code at the next deploy (pin images by digest / move them to ECR with immutable tags); and an account administrator can still change the deployment (detected, not prevented, without an SCP).

<!--
TODO (not yet implemented) — Deployment hardening with EKS + IRSA + KMS.

Plan for holding the wrapping key outside the app. Supersedes today's
env-based `K_server` (the outer-layer key, `K_SERVER_V*`) and the per-unlock
wrapping key held only in the MCP process' memory.

- Host the MCP server on EKS with no workstation access: no SSH/SSM to nodes and
  no `kubectl exec/attach` for normal users (break-glass only, audited); block
  privileged / hostPID / hostNetwork via admission policy.
- Grant the pod AWS permissions with IRSA (or EKS Pod Identity) — no static
  credentials. Pin the trust to the exact namespace:serviceaccount (`sub`) and
  `aud=sts.amazonaws.com`; scope the role to one KMS key and only
  Encrypt/Decrypt (never CreateGrant / ReEncrypt* / ScheduleKeyDeletion).
- Use a non-exportable KMS key as the outer `K_server`: store `kms:Encrypt(C_inner)`
  with `EncryptionContext {sub, cred_id, version}` (the same fields as the outer
  AAD), and on reconnect call `kms:Decrypt -> C_inner -> decrypt the password`,
  then release the key. `K_user` still gates the unlock (user passphrase).
- Enforce the EncryptionContext in the key/IAM policy; enable key rotation,
  CloudTrail data events for Decrypt, and MFA-gated key deletion.
- Bind decryption to the end user's session (Pod Identity session tags or a
  short-lived grant) so a bare pod compromise cannot decrypt other users' rows.
- Shrink the in-use window: decrypt at use and release, keep the idle TTL short,
  evict idle connectors, and prefer short-lived DB credentials.
- Runtime hardening: distroless + read-only rootfs + non-root + dropped caps +
  seccomp; disable core dumps and swap; encrypted node volumes; network policy
  with VPC endpoints for KMS/STS and default-deny egress; GuardDuty EKS + EKS
  audit logs + Falco to detect memory dumps and token theft.

Residual risk (accepted until/unless the below is done): an in-use connection
still needs the plaintext password in memory, so a dump during an active
connection yields it. The only way to avoid that is to keep the DB credential
out of the MCP process entirely (a broker/proxy, ideally in a Nitro Enclave) or
to use short-lived DB credentials.
-->
