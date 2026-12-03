# Vectra Logistics — IT Knowledge Assistant (RAG)

`answer(question)` answers employee IT questions **only** from the approved knowledge base, cites the articles it used, and abstains (suggesting a ticket) when the KB does not support an answer.

```python
from app.pipeline import answer
answer("What is the resolution target for a P2 ticket?")
# {'answer': 'The resolution target for a P2 ticket is 8 hours. ... first response time of 1 hour.',
#  'citations': ['KB-003'], 'abstained': False}
```

## Results (actually executed, 3 Dec 2026, after the production-hardening pass)

| What | Result | Evidence |
| --- | --- | --- |
| Ingestion | 9 files found; 7 indexed (13 chunks); KB-002 (deprecated) and KB-099 (unverified, injection flagged) excluded with reasons; re-run makes no changes | `scripts/ingest.py` output, `documents` / `document_chunks` tables |
| Unit + integration tests | **143/143** offline (no OpenAI; real Postgres and real Redis) | `pytest -m "not llm"` |
| Live regression tests | **34/34** against OpenAI + pgvector | `pytest -m llm` |
| Evaluation, tuning set | **34/34**, each case run **3 times** (a case passes only if all 3 runs pass; 0 flaky). Hit@3 1.0, MRR 1.0, Recall@3 0.975; citation precision/recall 1.0; abstention precision/recall 1.0; PII leak rate 0 | [reports/eval_report.md](reports/eval_report.md) |
| Evaluation, **held-out set** | 20 unseen cases written *before* any of this pass's tuning. Baseline **19/20** (H20: a third party's name reached the audit log). After: **20/20 × 3 runs**, 0 flaky, Recall@3 1.0 | [reports/eval_holdout_baseline.md](reports/eval_holdout_baseline.md), [reports/eval_holdout.md](reports/eval_holdout.md) |
| Latency (local, gpt-4o-mini) | p50 2.0 s, p95 3.7 s end-to-end; retrieval p50 110 ms; generation p50 2.0 s | eval report |
| Live HTTP API | 5 samples + 5 tricky + 7 attacks via `POST /ask`; admin auth, 413/422 checks; `/metrics` and `/status` | [reports/demo_transcript.md](reports/demo_transcript.md) |
| Container | Image builds; the container turns `healthy` (Docker HEALTHCHECK), `/ready` OK, NER model loaded, answers with citations | `docker build` + `docker run` |

**These numbers come from 54 hand-written questions.** They are regression signals, not statistical estimates of real-world accuracy. The held-out set guards against tuning to the 34, but the developer wrote it too; real service-desk tickets are the next step.

## Hosted demo

A web frontend ([frontend/](frontend/): static HTML/CSS/JS, no build step) offers example questions, shows citations with article titles, colour-codes answered / abstained / refused results, and lists the KB's governance outcome and the test results. It deploys to **Vercel**; the backend runs on **Render** (Docker, free plan) with **Neon** Postgres. Step-by-step instructions: [DEPLOY.md](DEPLOY.md).

## Architecture

```mermaid
flowchart TD
    E[Employee] --> API[FastAPI /ask<br/>SSO JWT · request id · body limit · per-employee rate limit · 30 s budget]
    API --> IG[Input guardrail<br/>validate · normalise · PII mask · injection screen]
    IG -- exfiltration / nothing left --> REF[Refusal, abstained=true]
    IG --> EMB[Query embedding<br/>text-embedding-3-small, LRU cache]
    EMB --> VS[Vector search<br/>pgvector cosine]
    IG --> KS[Keyword search<br/>Postgres FTS]
    VS --> RRF[Reciprocal Rank Fusion]
    KS --> RRF
    RRF --> RR[Rerank: exact-identifier boost]
    RR --> EV[Evidence validator — deterministic<br/>governance re-check · injection quarantine<br/>similarity gate · focus · supersession · definition expansion]
    EV -- insufficient --> ABS[Abstain + raise a ticket]
    EV -- sufficient --> GEN[LLM generation<br/>gpt-4o-mini · strict JSON schema · no tools]
    GEN --> OG[Output guardrail<br/>prompt/secret leak · unsafe advice · citation + quote check<br/>invented URLs/codes · unsupported numbers · unsupported sentences · PII mask]
    OG -- soft fail --> GEN
    OG -- hard fail / 2nd fail --> ABS
    OG -- pass --> R[answer · citations · abstained]
    R --> AUD[(query_audit — async writer<br/>masked text only · HMAC requester id)]

    subgraph Ingestion
      MD[Markdown files] --> P[Parse front matter] --> M[Validate metadata] --> GOV[Governance<br/>status · supersession · duplicates · injection scan]
      GOV --> CH[Heading-aware chunking<br/>tables atomic] --> EM[Embed] --> DB[(Postgres + pgvector)]
    end

    VS -. servable filter .-> DB
    KS -. servable filter .-> DB
```

Every retrieval path (vector, keyword, definition expansion) uses one SQL filter, `servable_filter()`. A chunk is served only if **all** of these hold: the chunk is active, its document is indexed, the status is approved (`current`), the document isn't superseded, `effective_date <= today` (today in **IST**, `TIMEZONE`, not the DB server's UTC date), and the chunk belongs to the document's current content hash. **Authority comes from metadata, never from similarity.**

## Setup

Prerequisites: Python 3.11+, Docker.

```bash
cp .env.example .env            # add OPENAI_API_KEY; set ADMIN_API_TOKEN to a random string
docker compose up -d db redis   # pgvector on localhost:5433 (+ vectra_test DB), Redis on localhost:6380
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt   # (bin/ on Linux/macOS)

python scripts/ingest.py        # alembic upgrade head + ingestion; prints manifest and DB state
python scripts/calibrate.py     # similarity calibration -> reports/calibration.md
python scripts/evaluate.py --repeat 3                     # 34 cases x 3 -> reports/eval_report.md
python scripts/evaluate.py --dataset holdout --repeat 3   # 20 held-out cases -> reports/eval_holdout.md
uvicorn app.main:app --port 8001                          # Swagger UI: http://localhost:8001/docs
python scripts/demo.py          # drives the running API (VECTRA_API_URL) -> reports/demo_transcript.md

pytest -m "not llm"             # offline suite (needs db; the Redis tests skip if Redis is down)
pytest -m llm                   # live regression over the evaluation set (needs the key)
```

Port 8001 is used locally because another container on this machine holds 8000; any free port works.

**Schema changes** go through Alembic (`migrations/versions/`). `init_db()` runs `upgrade head`. A database created by the old `create_all()` is stamped at `0001` and upgraded without data loss (tested). A test fails if the models and the migrations drift apart.

**Container**: `docker compose --profile api up --build` runs the API with Redis-backed rate limits and a healthcheck (one uvicorn worker per container; scale with replicas). **CI**: [.github/workflows/ci.yml](.github/workflows/ci.yml) runs the offline suite on every push with Postgres and Redis services. On demand (Actions → Run workflow) it also runs both live evaluations with `--repeat 3`, using the `OPENAI_API_KEY` secret.

## API

| Endpoint | Purpose | Protection |
| --- | --- | --- |
| `POST /ask` `{"question": "..."}` | Returns the `answer` / `citations` / `abstained` contract | SSO bearer token when `AUTH_MODE=oidc`; 30 req/min per employee (per IP without SSO); 1000-char limit; 8 KB body limit incl. chunked uploads; 30 s budget |
| `GET /health` | Liveness | public |
| `GET /ready` | `{"status":"ready"}` or 503 `{"status":"not_ready"}` | public, reveals nothing else |
| `GET /status` | DB, index, circuit breaker, PII engine, auth and rate-limit mode | admin |
| `GET /metrics` | Prometheus metrics | admin |
| `POST /ingest` | Re-run ingestion (idempotent) | admin |
| `POST /evaluate` `{"include_llm": true}` | Run the evaluation suite | admin |

Admin means the SSO role `it-kb-admin` (`ADMIN_ROLE`), or locally `Authorization: Bearer $ADMIN_API_TOKEN`. With neither configured, admin endpoints return 403. `ENVIRONMENT=production` refuses to start unless SSO, Redis rate limiting, an audit HMAC key and the OpenAI key are configured and the static admin token is unset. It also turns off `/docs`.

Errors share one shape, `{"error", "message", "request_id"}`, with no stack traces and no echo of the submitted input. Every response carries `X-Request-ID`.

```bash
curl -s localhost:8001/ask -H 'content-type: application/json' \
  -d '{"question":"My manager Rahul Verma says my VPN shows ZT-401. What should I do?"}'
# {"answer":"To resolve the ZT-401 error, which indicates that the SSO token has expired or the device is not enrolled,
#   you should sign out of ZenTunnel and then sign in again. ...","citations":["KB-007"],"abstained":false}
# The audit row stores: "My manager [PERSON] says my VPN shows ZT-401. What should I do?"
# (before NER, the held-out baseline stored the name: case H20)
```

## Key design decisions

**Ingestion and governance** ([app/ingestion/](app/ingestion/))
- Front matter is parsed by a strict `key: value` parser (no YAML evaluation), and metadata is validated with Pydantic (`KB-\d{3}` ids, real dates).
- Governance rules, in order: status must be approved; `superseded_by` set means excluded, whatever the status says; a document superseded by an accepted one is excluded; for duplicate ids, the newest wins; an approved document containing AI-directed instructions is **quarantined**.
- Excluded documents are still stored in `documents`, with `exclusion_reason`. Nothing is silently dropped. Every run writes a manifest to `ingestion_runs`.
- Chunking splits on `##` headings. Short articles with no sections stay whole. **Tables are atomic blocks**, so even an oversized section is packed block-by-block and a table never splits (tested with `max_chars=200`). Each chunk is prefixed `[KB-007] title > section` and carries full metadata.
- Chunk ids are `{doc_id}-{content_hash[:10]}-{index}`, so they're stable and versioned. An unchanged hash means no re-embedding and no duplicates.

**Document lifecycle** (tested in [tests/test_retrieval.py](tests/test_retrieval.py))
- Content change: the version number goes up, a `document_versions` row is added, old chunks get `is_active=false` (kept for history), and new chunks are embedded.
- Status changes to deprecated: chunks are deactivated immediately. A deleted file is retired.
- Even if a stale chunk were left active, the `content_hash` join in `servable_filter` hides it (also tested).

**Retrieval** ([app/retrieval/](app/retrieval/))
- Hybrid search: pgvector cosine for meaning, plus Postgres FTS for exact identifiers (`ZT-401`, `0x80070005`, `P2`, URLs). The FTS terms are OR-ed through `websearch_to_tsquery`, which never raises on user input, and the tokens are sanitised.
- **RRF** (k=60) fuses the two lists without having to normalise incomparable scores.
- **Reranker**: there's no cross-encoder here, so the baseline gives every exact identifier from the question that appears in a chunk one extra first-place vote. This fixed `0x80070005`, where `ts_rank` alone preferred KB-007's repeated "errors". The reranker is a protocol, so a cross-encoder can be swapped in.
- **Evidence validator** (deterministic, before the LLM):
  - re-checks governance and quarantines injected chunks;
  - applies the similarity gate;
  - keeps chunks within 0.15 of the best score;
  - removes superseded articles;
  - performs **definition expansion**: if the evidence uses a term that another approved table defines (KB-005 says "raise it as P1", and KB-003 defines P1), it adds that chunk. This is how the dock-printer answer gets ext. 4357.
- **Threshold `MIN_SIMILARITY=0.31` is calibrated, not "optimal"** ([reports/calibration.md](reports/calibration.md)). Answerable questions scored 0.334–0.653; out-of-KB questions scored 0.170–0.349. **They overlap**, so no single threshold separates them. 0.31 is recall-first: below it, abstention is deterministic. Above it, abstention relies on the LLM's own abstention plus citation validation, and those passed every out-of-KB case.

**Generation** ([app/generation/](app/generation/))
- The system prompt holds the rules, with a canary token. Retrieved text and the question sit in tagged blocks marked *untrusted data*, and tag-closing sequences inside them are escaped.
- Structured Outputs with a strict JSON schema, re-validated by Pydantic. The model has **no tools**.
- The model must give a **verbatim supporting quote** for every citation. A citation is accepted only if the doc was retrieved and approved, *and* the quote is really in that article (normalised exact or near-verbatim match). LLM citations are never trusted blindly.
- URLs, domains, extensions and error codes in the answer must appear in the evidence. This blocks invented details and the stale `vpn.vectralogistics.example`.
- **Numbers** in the answer (with their unit: "30 minutes", "5 attempts", "8 hours") must be stated in the evidence.
- **Sentence support**: each answer sentence of 4+ content words must share at least half of its word stems with the evidence. This is lexical, not semantic. Calibrated on the evaluation answers: correct sentences scored ≥ 0.60, invented ones ≤ 0.43 except one paraphrase at 0.67, which this check misses.
- On a soft failure the answer is regenerated once with feedback, then abstained. A prompt/secret leak or unsafe advice abstains immediately.

**Resilience and operations** ([app/resilience.py](app/resilience.py), [app/observability.py](app/observability.py))
- One **30 s deadline** per question. Each OpenAI call gets `min(20 s, time left)`; SDK retries are allowed only if the budget covers them. Out of time → "please raise a ticket", never a hang.
- **Circuit breaker** on OpenAI: 5 consecutive failures open it for 30 s (then one trial call). While open, employees get the ticket message at once instead of waiting. Database errors give the same fallback, not a 500.
- **Audit writes are asynchronous** (bounded queue, background thread), so a slow audit table can't slow answers; overflow is dropped with an error log and counted in `/metrics`. Queued rows are flushed at shutdown.
- **Prometheus** (`/metrics`): answers by outcome, abstentions by reason, validation problems by kind, latency per stage, OpenAI errors, circuit state, dropped audit rows. Labels are fixed codes only, never question text.

**Security: defence in depth, not a guarantee**

| Layer | Implementation |
| --- | --- |
| Instruction hierarchy | Rules only in the system message; question and KB in tagged untrusted blocks |
| Untrusted-content isolation | Tag escaping; KB-099 excluded at ingestion; injected chunks quarantined at ingestion *and* query time |
| Injection detection | Phrase-level patterns by category. `secret_exfiltration` is refused; override/role/policy sentences are stripped and the rest of the question is answered. Words like "ignore"/"system" alone don't trigger it (tested) |
| Tool isolation | Chat completion only: no tools, no DB writes, no shell |
| Output validation | Canary + rule-text leak check, secret patterns, unsafe-advice detector, citation/quote/specifics checks, PII masking |
| PII | Masked **before** embedding, the LLM, logs and audit. Regex for email, Indian mobile, Aadhaar, PAN, card, employee id (VX#####); **Presidio + spaCy NER for person names anywhere in the text** (words that occur in the KB, e.g. "ZenTunnel", are never masked). Falls back to regex-only if the model can't load. Raw questions are never stored |
| Identity | OIDC JWT verification (issuer, audience, expiry, signature via JWKS; `alg=none` and foreign keys rejected), per-employee rate limits, admin by SSO role. The audit stores an HMAC pseudonym of the employee id, never the id |
| Platform | Shared Redis rate limits (local fallback if Redis fails), body limit that also covers chunked uploads, X-Forwarded-For trusted only from `TRUSTED_PROXIES`, uniform errors, request ids, JSON logs, production config guard |
| Adversarial tests | 7 attack categories + PII cases in `data/eval/dataset.json` and `tests/` |

## Project layout

```
app/
  pipeline.py            answer(question) orchestration + Trace, deadline, circuit breaker
  config.py              all settings from env/.env; production guard; IST date
  resilience.py          Deadline, CircuitBreaker
  observability.py       Prometheus metrics
  ingestion/             parser, metadata, governance, chunker, loader (pipeline + lifecycle)
  retrieval/             embeddings, vector_store (servable filter), keyword_search, hybrid_search (RRF),
                         reranker, evidence_validator
  generation/            prompts, answer_generator (OpenAI), validators (citations, quotes, specifics,
                         numbers, sentence support)
  guardrails/            input, pii_detector (regex + Presidio NER), injection_detector, retrieval, output
  security/              authentication (OIDC, admin role/token, proxy-aware client IP, audit pseudonym),
                         rate_limiter (memory, Redis)
  database/              models, connection (pool, timeouts, Alembic init), repositories (async audit)
  evaluation/            dataset, metrics, runner (repeat runs, flaky detection)
  api/                   routes (/ask /health /ready), admin (/ingest /evaluate /status /metrics)
migrations/              Alembic: 0001 initial schema, 0002 audit requester_hash
data/kb/                 the 9 articles
data/eval/               dataset.json (34 cases), holdout.json (20 unseen cases)
scripts/                 ingest, calibrate, evaluate, demo
tests/                   143 offline tests + 34 live regression tests
reports/                 calibration, eval reports (incl. held-out baseline), demo transcript
.github/workflows/       ci.yml: offline suite on every push; live evaluations on demand
frontend/                web UI for the hosted demo (Vercel)        DEPLOY.md, render.yaml: hosting
```

`pipeline.py` is the one addition to the suggested structure. It keeps orchestration out of the API layer, so `answer()`, the API and the evaluator share exactly one code path.

## Verification status

| Status | Items |
| --- | --- |
| **Implemented and verified** | Everything in the results table, plus: OIDC verification and admin role (tests with a locally generated RSA key); per-employee limits; Redis limits shared across two limiter instances and through the API (real Redis); local fallback when Redis is down; chunked-upload 413; trusted-proxy handling; production guard (including a subprocess that refuses to start); deadline, circuit breaker, and fallbacks for OpenAI and DB outages; async audit including overflow; IST effective date at the UTC/IST boundary; Alembic fresh, idempotent and legacy-upgrade paths plus a model/migration drift check; metrics recorded and admin-only; the image builds and the container turns healthy and answers |
| **Implemented, not verified end to end** | SSO against a real identity provider (only locally signed tokens; it needs your tenant's issuer, audience and JWKS); the GitHub Actions workflow (no CI account here: the YAML parses and the steps mirror commands that were run locally); full `docker compose --profile api` (another stack uses port 8000 on this machine; the same image was run with `docker run`); scraping by a real Prometheus |
| **Not implemented** | Cross-encoder reranker (not needed at 13 chunks); OpenTelemetry tracing; an audit retention job; an automatic re-index trigger from the KB system |

## Known limitations

- **Evaluation data is hand-written.** The developer wrote all 54 cases (34 + 20 held-out). A trustworthy accuracy number and threshold need real tickets labelled by the service desk.
- **The sentence-support check is lexical.** It catches invented sentences that bring in new words. It misses a fluent paraphrase that reuses evidence words with a changed meaning (one calibration example scored 0.67 and would pass). NLI-based claim checking is the next step if real traffic shows this.
- **NER misses some names.** spaCy's small English model misses some Indian first names that appear alone (e.g. "Priya" without a surname, in some sentence shapes). The regex self-introduction rule still catches "I'm Priya". A larger or fine-tuned model would reduce this.
- **The similarity threshold overlaps** (answerable 0.334–0.653, out-of-KB 0.170–0.349). Out-of-KB questions that look like KB content depend on the LLM abstaining plus the output checks.
- **Injection detection is pattern-based**, so paraphrased or translated attacks can evade it. The other layers (no tools, governance filters, output validation) don't depend on detection. Prompt injection cannot be fully eliminated.
- **Stripping works on whole sentences.** If an attack and a real question share one sentence, the whole sentence is removed and the request is refused rather than partly answered.
- **The circuit breaker and metrics are per process.** Run one worker per container (the Dockerfile does) and read metrics per replica. The query-embedding LRU cache is also per process.
- **LLM behaviour shifts with prompt wording.** Repeat runs (`--repeat 3`) and the held-out set reduce this risk without removing it. Run both in CI on every prompt, model or KB change.
- **Infrastructure seen during this work:** something outside Docker killed the Docker Desktop backend three times (its logs show no shutdown). That's how the missing DB connect timeout was found. Restart Docker Desktop if the DB stops answering. The first OpenAI call from a fresh container failed once with a connection error; the fallback handled it, and later calls succeeded.

## Before going live to 3,000 staff (prioritised)

1. **Your identity provider**: register the app, set `OIDC_ISSUER`, `OIDC_AUDIENCE` and `OIDC_JWKS_URL`, assign `it-kb-admin`, and test with real tokens.
2. **Rotate the OpenAI key** that was pasted during development, and keep the new one (and `AUDIT_HMAC_KEY`) in a secret manager.
3. **Build a real test set from Vectra tickets** (several hundred, labelled by the service desk). Recalibrate `MIN_SIMILARITY` and `SENTENCE_MIN_SUPPORT` on it, and keep it in CI.
4. **Re-index automatically when an article changes status** (webhook or schedule from the KB system), and alert on `completed_with_errors`.
5. **Approval workflow at the source**, so unverified content like KB-099 never becomes `current`. The quarantine scan stays as a backstop.
6. **Shadow rollout to service-desk agents first**: watch `vectra_abstentions_total` and the validation problems in Grafana, then open to all staff.
7. **Data protection**: audit retention (e.g. 90 days), a DPDP Act review, and a P1 banner with ext. 4357 that doesn't depend on the model.
8. **Ops**: Postgres backups (PITR), 2+ API replicas behind the gateway (with its IPs in `TRUSTED_PROXIES`), alerts on circuit state and error rates, OpenTelemetry traces.

See [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) for the presentation walkthrough and interview Q&A.
