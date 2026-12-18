# Host Athena for free on Render, Neon, Upstash and Gemini

This guide puts Athena on the public internet with free plans only, at a
domain such as `https://athena.remotelab.live`. It is the fallback for when
an Oracle Cloud free VM isn't available (see
[oracle-free-tier.md](oracle-free-tier.md) for that route).

| Piece | Service (free plan) | What it does |
|---|---|---|
| App + API | Render web service, Docker | Runs FastAPI and serves the React app from one container |
| Database | Neon Postgres | Users, documents, chunks with pgvector, row-level security |
| Cache | Upstash Redis | Response cache and rate-limit counters (the app still works if it's down) |
| Chat model | Google AI Studio (Gemini API) | Answers chats through Athena's existing Gemini connector |
| Embeddings | Inside the container | all-MiniLM-L6-v2 on ONNX Runtime, the same vectors as the compose setup |

## What to expect from free plans

Checked on 18 December 2026. Plans change; check each pricing page.

- **Render free web service:** 512 MB RAM and 0.1 CPU. It goes to sleep after
  about 15 minutes with no visitors, and the first visit after that waits
  about a minute while it starts. Files written to disk are wiped on every
  deploy, restart and sleep, so uploaded originals are not kept; the parsed text
  and vectors live in Postgres and stay searchable.
- **Neon free:** 1 GB of storage and 100 compute-hours a month per project.
  The database pauses after 5 minutes idle and wakes on the next query
  (a short delay).
- **Upstash Redis free:** one database, 500K commands a month, about 250 MB.
- **Gemini API free tier:** rate limits per minute and per day apply, and
  Google says it **uses free-tier content to improve its products**. Don't
  send anything private through the free tier; a paid key (billing turned on
  in AI Studio) is not used that way.
- Indexing a large document is slow on 0.1 CPU. Small and medium files are
  fine; very large PDFs can take many minutes.

Why this setup fits in 512 MB: `Dockerfile.render` leaves out PyTorch and
Ollama. Embeddings run on ONNX Runtime with small batches. Estimated peak is
about 370 MB while indexing a document: about 105 MB for the app and 25 MB
for ONNX Runtime (measured), about 140 MB with a model of the same size
loaded (measured with a stand-in), plus working memory and the tokenizer
table (estimated). Check the real figure on Render's Metrics tab.

## 1. Database: Neon

1. Sign up at neon.com and create a project. Region: **AWS Asia Pacific
   (Singapore)**, which is closest to India and matches the Render region in
   `render.yaml`.
2. Open the **SQL Editor** (it runs as the project's owner role) and run:

   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   CREATE EXTENSION IF NOT EXISTS pg_trgm;
   CREATE ROLE athena_app WITH LOGIN PASSWORD 'replace-with-a-long-random-password';
   GRANT USAGE, CREATE ON SCHEMA public TO athena_app;
   GRANT athena_app TO neondb_owner;
   ```

   Use letters and digits only for the password (no `@`, `/` or `:`), at
   least 24 characters, so it can go straight into a URL. Neon rejects weak
   passwords.

   **Why a separate role:** roles made in the Neon console (including
   `neondb_owner`) have `BYPASSRLS`, which switches off the row-level
   security that keeps each user's documents and chats private. A role made
   with plain `CREATE ROLE` doesn't have it. The app logs `db.rls_bypassed`
   at startup if it ever connects with a role that skips RLS.

3. Still in the SQL Editor, create the tables as `athena_app`, so that role
   owns them and the `FORCE ROW LEVEL SECURITY` policies apply to it:

   ```sql
   SET ROLE athena_app;
   ```

   then paste the whole of [`infra/init.sql`](../../infra/init.sql) below
   that line and run it. Finish with:

   ```sql
   RESET ROLE;
   REVOKE athena_app FROM neondb_owner;
   SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'athena_app';
   ```

   The last line should show `f` (false) for both columns.

4. Build the connection URL from the project's **Connect** dialog. Turn
   **connection pooling off** (the app sets a per-session setting for
   row-level security, which a transaction pooler would mix up between
   users). The host must not contain `-pooler`. Change the scheme and the SSL
   option for the async driver:

   ```
   postgresql+asyncpg://athena_app:PASSWORD@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?ssl=require
   ```

   This is `ATHENA_DATABASE_URL`. Keep it private.

## 2. Cache: Upstash Redis

1. Sign up at upstash.com, create a Redis database, region **Singapore**
   (ap-southeast-1), TLS on.
2. Copy the `rediss://` connection string (it starts with `rediss://`, two
   s's, which means TLS). This is `ATHENA_REDIS_URL`.

## 3. Chat model: Google AI Studio

1. Sign in at aistudio.google.com with a Google account and create an API
   key. You'll paste it into Athena in step 6, not into Render.
2. Models with a free tier include `gemini-2.5-flash` and
   `gemini-2.5-flash-lite`.

## 4. Two secrets you make yourself

`ATHENA_CONNECTOR_KEY` encrypts stored API keys (the Gemini key). It must be
a Fernet key. Either of these prints one:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

```bash
openssl rand -base64 32 | tr '+/' '-_'
```

Keep it somewhere safe: if it changes, stored connector keys can't be read
and you re-enter them. `ATHENA_JWT_SECRET` is generated by Render.

## 5. App: Render

1. Sign up at render.com with GitHub and allow it to read this repository.
2. **New > Blueprint**, pick the repository. Render reads
   [`render.yaml`](../../render.yaml) and asks for the values marked
   `sync: false`:

   | Variable | Value |
   |---|---|
   | `ATHENA_DATABASE_URL` | the Neon URL from step 1 |
   | `ATHENA_REDIS_URL` | the Upstash URL from step 2 |
   | `ATHENA_CONNECTOR_KEY` | the key from step 4 |
   | `ATHENA_ADMIN_EMAILS` | JSON list, for example `["you@example.com"]` |
   | `ATHENA_REGISTRATION_ALLOWLIST` | JSON list of who may sign up, for example `["you@example.com"]` |

   The allowlist matters on a public site: without it anyone who finds the
   URL can make an account and use your Gemini quota. Use `[]` only if you
   want open sign-up.

3. Apply. The first build takes several minutes (it builds the React app,
   installs the Python packages and bakes in the embedding model). When it's
   live, open `https://<service>.onrender.com/health`: `db` and `redis`
   should be `ok: true`, and `llm` shows `"ollama": "disabled"`.

`render.yaml` sets `autoDeployTrigger: commit`, so every push to the
connected branch redeploys. Change it to `checksPass` to wait for CI.

## 6. Connect Gemini in Athena

1. Open the site, register with an address on the allowlist, and sign in.
2. Go to **Connectors > Add**: provider **Google Gemini** (the base URL fills
   in), paste the AI Studio key, default model `gemini-2.5-flash`, tick
   **Shared (admin — visible to all users)**, save, then **Test**.
3. In the connector's menu choose **Set default**. A shared default is what
   every user's chat uses when they haven't picked their own model.

Until a connector is set up, chat has no model to call (there is no Ollama
in this deployment).

## 7. Your domain

1. In Render, open the service, **Settings > Custom Domains**, add
   `athena.remotelab.live`. Render shows the target, `<service>.onrender.com`.
2. At your DNS host (GoDaddy for remotelab.live) add a record:
   type **CNAME**, name **athena**, value **`<service>.onrender.com`**.
3. Back in Render, **Verify**. Render issues the HTTPS certificate itself.
4. If you use a different domain, update `ATHENA_CORS_ORIGINS` in
   `render.yaml` (or the dashboard) to match.

## Keeping it healthy

- The service sleeps when idle; a free uptime checker that calls `/health`
  every 10 minutes keeps it awake, but that uses Render's monthly free
  hours (750 a month, enough for one always-on service) and wakes Neon
  often, which uses its compute-hours. Letting it sleep is the safer
  default.
- Logs and memory use are on the service's **Logs** and **Metrics** tabs.
  If memory gets close to 512 MB while indexing, lower
  `ATHENA_INGEST_EMBED_BATCH_SIZE` (default 8 in `Dockerfile.render`).
- Re-uploading a document re-indexes it; the original file is not kept
  across restarts or sleep (see the disk note above).

## Settings this deployment adds

| Variable | Default | Purpose |
|---|---|---|
| `ATHENA_FRONTEND_DIST` | unset | Folder of the built React app to serve from the API. `Dockerfile.render` sets it. |
| `ATHENA_OLLAMA_ENABLED` | `true` | `false` makes `/health` skip the Ollama check. |
| `ATHENA_EMBEDDING_THREADS` | `0` (auto) | ONNX Runtime threads per encode; `1` on Render. |
| `ATHENA_REGISTRATION_ALLOWLIST` | `[]` (open) | Emails allowed to sign up. |

`Dockerfile.render` also sets small batch and cache sizes for the 512 MB
limit; see the comments there.
