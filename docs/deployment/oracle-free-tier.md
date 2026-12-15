# Production hosting on Oracle Cloud Always Free

This runs the whole Athena stack (SPA, API, Postgres + pgvector, Redis,
Ollama) on **one Oracle Cloud Always Free Arm VM**, with HTTPS from Let's
Encrypt on your own subdomain. It costs nothing as long as you stay inside
Oracle's Always Free limits.

```
 browser ──HTTPS──▶ Caddy :443 ──▶ nginx ──┬──▶ SPA (static)
                    (Let's Encrypt)        └──▶ API ──▶ Postgres, Redis, Ollama
```

Files involved:

| File | What it is |
|---|---|
| `infra/docker-compose.prod.yml` | Production override on top of `infra/docker-compose.yml` |
| `infra/Caddyfile` | Public HTTPS entry point, automatic certificates |
| `infra/nginx-public.conf` | nginx config that trusts the client IP only from Caddy |
| `infra/.env.prod.example` | Template for `infra/.env.prod` (secrets, domain) |
| `scripts/prod/setup-server.sh` | One-time server setup (Docker, firewall, secrets, backups) |
| `scripts/prod/athena.sh` | Day-to-day commands: `up`, `update`, `status`, `logs`, `backup`, `restore` |
| `scripts/prod/backup.sh` | Nightly `pg_dump`, optional copy to Oracle Object Storage |

## What the free VM gives you

Checked on Oracle's Always Free page in December 2026:

- **Arm (Ampere A1) compute:** 1,500 OCPU-hours and 9,000 GB-hours a month,
  which is one VM with **2 OCPUs and 12 GB RAM** running all month.
- **Disk:** 200 GB of boot + block volume in total, 5 volume backups.
- **Object Storage:** 20 GB (used here for off-server backups).
- **Outbound traffic:** 10 TB a month.

Athena should use roughly 3 to 4 GB of the 12 GB (an estimate, not a measurement): about 1 GB for the API (the
embedding model is loaded in process), about 2 GB for Ollama with
`qwen2.5:1.5b-instruct` loaded, and the rest for Postgres, Redis and the web
servers.

### Limits that matter

- **Idle reclaim.** Oracle may reclaim an Always Free VM if, over 7 days,
  CPU (95th percentile), network **and** memory are all under 20%. The prod
  stack keeps the chat model loaded (`OLLAMA_KEEP_ALIVE=-1`), which keeps
  memory use above 20% of 12 GB even when nobody is using Athena.
- **Chat speed is the first thing to suffer under load.** The model runs on
  2 Arm cores with no GPU. Ollama answers one chat at a time
  (`OLLAMA_NUM_PARALLEL=1`); a second user waits until the first answer
  finishes. Large spreadsheet uploads compete for the same cores. Add a
  hosted model as a connector (for example a Gemini API key) if you need
  faster or better answers; note that Google uses free-tier Gemini traffic
  to improve its products.
- **One machine.** If the VM goes down, Athena is down. Backups (below)
  protect the data, not the uptime.
- **Open sign-up.** Anyone who finds the URL can register an account and
  use the VM's CPU. Registration is rate-limited per IP.
- **Capacity.** Oracle sometimes has no free Arm capacity in a region
  ("Out of host capacity"). Retry later or try another availability domain.

## Step 1: Oracle Cloud account

1. Sign up for Oracle Cloud Free Tier. Oracle asks for a credit or debit
   card to verify you; Always Free resources are not charged. Prepaid and
   virtual cards are refused.
2. Pick your **home region** carefully (it can't be changed later and
   Always Free resources live there). India South (Hyderabad) or India West
   (Mumbai) are closest to Pune.

## Step 2: Create the VM

In the console: **Compute → Instances → Create instance**.

| Setting | Value |
|---|---|
| Image | Canonical Ubuntu 24.04, the aarch64 build |
| Shape | Ampere → `VM.Standard.A1.Flex`, **2 OCPUs, 12 GB memory** |
| Networking | Create a new VCN + public subnet, **assign a public IPv4 address** |
| SSH keys | Upload your public key (or download the generated private key) |
| Boot volume | 100 GB is plenty (stay under 200 GB in total) |

When it's running, note its **public IP address**.

### Open ports 80 and 443 in Oracle's network

**Networking → Virtual cloud networks → your VCN → the public subnet →
Default security list → Add ingress rules:**

| Source CIDR | Protocol | Destination port |
|---|---|---|
| `0.0.0.0/0` | TCP | 80 |
| `0.0.0.0/0` | TCP | 443 |
| `0.0.0.0/0` | UDP | 443 (optional, HTTP/3) |

Port 80 must be open: Let's Encrypt uses it to issue the certificate, and
Caddy uses it to redirect to HTTPS.

## Step 3: DNS

At the domain's DNS provider (GoDaddy for `remotelab.live`), add:

| Type | Name | Value | TTL |
|---|---|---|---|
| A | `athena` | the VM's public IP | 600 |

That makes `athena.remotelab.live` point at the VM. Check it with
`dig +short athena.remotelab.live` (it should print the IP) before Step 5,
otherwise the certificate request fails and has to be retried.

## Step 4: Set up the server

SSH in (`ssh ubuntu@<public-ip>`) and run:

```bash
sudo git clone https://github.com/yashraj-shitole/project-athena.git /opt/athena
sudo chown -R ubuntu:ubuntu /opt/athena
cd /opt/athena
sudo ./scripts/prod/setup-server.sh --domain athena.remotelab.live --email you@example.com
```

The script installs Docker, opens ports 80/443 in the VM's own firewall,
adds swap and automatic security updates, writes `infra/.env.prod` with new
random secrets, and schedules a nightly backup. It is safe to run again; it
never overwrites an existing `infra/.env.prod`.

**Keep a private copy of `infra/.env.prod`** (for example in your password
manager). Without `ATHENA_CONNECTOR_KEY`, saved connector API keys can't be
decrypted after a rebuild.

Log out and back in, so your user can run docker without sudo.

## Step 5: Start Athena

```bash
cd /opt/athena
./scripts/prod/athena.sh up
./scripts/prod/athena.sh logs ollama-pull   # first start: model download
./scripts/prod/athena.sh status             # containers + health checks
```

The first build compiles the images on the VM and takes a while (expect
10 to 20 minutes; PyTorch and the embedding model are large). Caddy gets
the certificate within a minute of the stack starting, once DNS points at
the VM.

Open `https://athena.remotelab.live`, register with the email you passed as
`--email` (it is the admin), and upload a document to check ingestion.

## Updating

```bash
cd /opt/athena && ./scripts/prod/athena.sh update
```

This pulls `main`, rebuilds what changed, restarts, and runs the health
checks. Data in the Postgres, Ollama, storage and Caddy volumes is kept.

## Backups

`scripts/prod/backup.sh` runs every night at 02:30 India time (21:00 UTC)
and keeps the newest 7 dumps in `/opt/athena-backups`. Run one now with
`./scripts/prod/athena.sh backup`.

Copies on the same VM don't survive losing the VM. To also keep them in
Oracle Object Storage (free up to 20 GB):

1. **Storage → Buckets → Create bucket** (e.g. `athena-backups`).
2. In the bucket, **Pre-authenticated requests → Create**: target "Bucket",
   access "Permit object writes", and an expiry date a year or more ahead.
   Copy the URL (it ends in `/o/`). Treat it as a secret.
3. Add a **Lifecycle policy rule** to the bucket that deletes objects older
   than 30 days, so the bucket stays well under 20 GB.
4. Put the URL in `infra/.env.prod` as `BACKUP_PAR_URL=...`.

Uploaded files themselves are not backed up: Athena only reads them again
to retry a document whose ingestion failed. Their text and embeddings are
in the database dump.

### Restore

```bash
./scripts/prod/athena.sh restore /opt/athena-backups/athena-db-YYYYmmdd-HHMMSS.dump
```

It asks you to type `restore`, stops the API, replaces the database, and
clears the cache.

## Security notes

- Only Caddy is published publicly (80/443). nginx (127.0.0.1:8080), the
  API (127.0.0.1:8000), Postgres and Redis listen on loopback only; reach
  them over SSH.
- `ATHENA_ENV=prod` makes the API refuse to start with placeholder secrets
  or localhost CORS origins.
- nginx overwrites `X-Forwarded-For` with the client address that Caddy
  saw. The API's rate limiter keys on that header, so clients can't send
  their own value to escape the login and register limits.
- `infra/.env.prod` is git-ignored. This repository is public: never
  commit it.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `athena.sh status` public check fails, local passes | DNS not pointing at the VM yet, or port 80/443 closed in the security list |
| Caddy logs show ACME / challenge errors | Same as above. Fix DNS or ports, then `athena.sh restart caddy` |
| API container restarts with a `RuntimeError` about secrets or CORS | A value in `infra/.env.prod` is missing or still a placeholder |
| Chat is slow or times out | One chat at a time on CPU; see "Limits that matter" |
| "Out of host capacity" when creating the VM | No free Arm capacity right now; retry later or another availability domain |
