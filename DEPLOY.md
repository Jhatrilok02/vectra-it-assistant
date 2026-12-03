# Deploying the hosted demo (Vercel + Render + Neon, all free tiers)

```
Manager's browser ──► Vercel (frontend/: the web page) ──► Render (Docker: FastAPI backend) ──► Neon (Postgres + pgvector)
                                                                    └──► OpenAI API
```

You share only the **Vercel link**. Allow about 30–40 minutes the first time.

## 0. Before you start (5 minutes)

1. **Rotate your OpenAI key**: platform.openai.com → API keys → create a new key and delete the old one (the old one was pasted during development). Use the new key below.
2. **Set a spend limit**: platform.openai.com → Settings → Limits → set a monthly budget (e.g. $5). The link is open to anyone who has it.
3. Accounts you need (all free): **GitHub**, **Neon** (neon.tech), **Render** (render.com, sign in with GitHub), **Vercel** (vercel.com, sign in with GitHub).

## 1. Put the code on GitHub (private repository)

Create an empty **private** repository on github.com named `vectra-it-assistant` (no README). Then, in a terminal:

```bash
cd "d:\New folder\vectra-rag"
git init
git add -A
git status            # check: .env must NOT be in the list (.env.example is fine)
git commit -m "Vectra IT knowledge assistant"
git branch -M main
git remote add origin https://github.com/<your-username>/vectra-it-assistant.git
git push -u origin main
```

## 2. Database: Neon

1. neon.tech → **New project** → name `vectra`, Postgres 16, region **AWS Asia Pacific (Singapore)**.
2. On the project dashboard click **Connect** and copy the connection string. It looks like
   `postgresql://neondb_owner:...@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require`.
   (Either the pooled or the direct string works. Nothing else to set up: the app creates the pgvector extension and tables itself.)

## 3. Backend: Render

1. Decide your Vercel project name now, e.g. `vectra-it-assistant`. The frontend URL will then be `https://vectra-it-assistant.vercel.app`.
2. render.com → **New** → **Blueprint** → connect GitHub → select the `vectra-it-assistant` repository. Render reads `render.yaml` and asks for three values:

   | Key | Value |
   | --- | --- |
   | `OPENAI_API_KEY` | your **new** OpenAI key |
   | `DATABASE_URL` | the Neon connection string from step 2 |
   | `ALLOWED_ORIGINS` | `["https://vectra-it-assistant.vercel.app"]` (your Vercel URL, with the brackets and quotes, no trailing slash) |

3. Click **Apply**. The first build takes ~10 minutes (it installs spaCy). When it's live, note the service URL, e.g. `https://vectra-it-assistant.onrender.com`.
4. Check it: open `https://<your-service>.onrender.com/ready` and wait until it shows `{"status":"ready"}`. On first start the app loads the knowledge base into Neon, which takes ~30 s. Also open `/articles`: you should see 9 articles, 7 served.

## 4. Point the frontend at the backend

Edit `frontend/config.js`:

```js
window.VECTRA_CONFIG = {
  apiUrl: "https://vectra-it-assistant.onrender.com",   // your Render URL, no trailing slash
};
```

Then push it:

```bash
git add frontend/config.js
git commit -m "Point frontend at the Render backend"
git push
```

## 5. Frontend: Vercel

1. vercel.com → **Add New… → Project** → import the `vectra-it-assistant` repository.
2. Settings on the import screen:
   - **Project name**: `vectra-it-assistant` (the one you chose in step 3.1)
   - **Root Directory**: `frontend`  ← important
   - **Framework Preset**: Other. Leave the build and output settings empty (it's a static site).
3. Click **Deploy**. You get `https://vectra-it-assistant.vercel.app`.
4. If Vercel gave you a different URL than the one in `ALLOWED_ORIGINS`, go to Render → your service → **Environment**, fix `ALLOWED_ORIGINS`, and save (Render redeploys automatically).

## 6. Test, then share

Open the Vercel link. The status pill (top right) should turn green **Online**. Try a few examples, including one from "Security tests", and check the **Knowledge base** tab.

Then send your manager the Vercel link. A note to include:

> Free hosting sleeps after 15 minutes without traffic, so the first question can take up to a minute while the server wakes up. After that, answers take 2–4 seconds.

Tip: open the link yourself a minute before a live review to wake it up.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Status says **Backend not configured** | `frontend/config.js` still has the placeholder: step 4 |
| Status says **Backend unreachable**, and the browser console (F12) mentions **CORS** | `ALLOWED_ORIGINS` on Render must exactly match the address bar's origin: `https://`, no trailing slash, inside `["..."]` |
| **Backend unreachable**, no CORS message | The backend is waking up (wait 1 minute) or failed: Render → Logs |
| `/ready` stays `not_ready` | Render → Logs, search for `auto_ingest_failed`: usually a wrong `DATABASE_URL` or OpenAI key |
| Every answer says **temporarily unavailable** | OpenAI key invalid, out of credit, or hit your spend limit |
| **Too many questions** | Rate limit (30 per minute across all visitors). Wait a minute |
| The backend is not on `*.onrender.com` | Add its URL to `connect-src` in `frontend/vercel.json` (the page's Content-Security-Policy) |

## What the hosted demo is (and isn't)

- It runs with `ENVIRONMENT=demo`: no SSO, open link, global rate limit, and `/docs` enabled for reviewers. The production settings (SSO, Redis, audit HMAC key) are described in the README; `ENVIRONMENT=production` refuses to start without them.
- Admin endpoints (`/ingest`, `/evaluate`, `/status`, `/metrics`) are disabled, because no admin token is set on Render.
- Questions are processed by OpenAI. Personal data in a question is masked before it's sent or stored, but tell reviewers not to type real personal or confidential information anyway.
