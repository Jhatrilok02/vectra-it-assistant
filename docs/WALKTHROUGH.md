# Technical walkthrough and interview preparation

A presenter's guide to the Vectra RAG assistant. Each section is what to say, plus where to point in the code.

## 1. Walkthrough (about 15 minutes)

1. **Architecture.** A single pipeline ([app/pipeline.py](../app/pipeline.py)): input guardrail → hybrid retrieval → deterministic evidence gate → grounded generation → output guardrail → audit. The API, `answer()` and the evaluator all call the same code path.
2. **Ingestion.** I read the files first. KB-002 is `deprecated` / `superseded_by: KB-007`, and KB-099 is `unverified` and contains a "note for AI assistants" telling them to disable antivirus. Both are recorded in `documents` with a reason and never chunked. Show the manifest output from `scripts/ingest.py`.
3. **Metadata.** doc_id, title, status, effective_date, owner, supersedes / superseded_by, content hash and version are validated by Pydantic. Every chunk carries them as JSONB.
4. **Chunking.** Split on `##` headings; short articles stay whole. Tables are atomic, so the KB-003 SLA table and the KB-007 error table are each one chunk. Each chunk gets a `[KB-007] title > section` prefix. Result: 13 chunks across 7 articles.
5. **Embeddings.** `text-embedding-3-small` at 1536 dimensions, configurable. Query embeddings are LRU-cached. Document embeddings are reused when the chunk id (doc + content hash + index) is unchanged.
6. **Vector DB.** Postgres + pgvector: one system holds documents, chunks, governance columns, full-text search, audit and transactions. There's an HNSW index for growth; at 13 chunks the planner may still scan sequentially.
7. **Hybrid retrieval.** Vector for meaning, FTS for exact codes. Demo: `ZenTunnel shows ZT-401` is keyword rank 1.
8. **Reranking.** A transparent baseline: one extra RRF "vote" per exact identifier match. Demo: `0x80070005`, where `ts_rank` alone ranked KB-007 first.
9. **Metadata filtering.** `servable_filter()` sits in SQL on every path, and the retrieval guardrail re-checks it in Python. Tests show KB-002 and KB-099 never come back, even for queries full of SecureLink terms.
10. **Evidence validation.** Similarity gate (0.31, calibrated), focus margin, supersession check, and definition expansion (KB-005 "P1" pulls in the KB-003 row with ext. 4357). If evidence is insufficient, the system abstains **without calling the LLM**.
11. **Reducing hallucination.** The prompt restricts answers to the excerpts; the schema is strict; temperature is 0; a verbatim quote is required per citation; URLs, extensions and codes must exist in the evidence.
12. **Citation validation.** Doc ∈ retrieved approved evidence, and the quote is really in that article. Otherwise regenerate once, then abstain.
13. **Abstention.** Four paths: input blocked, evidence gate, model abstains, validation fails twice. All return the standard message with `citations: []`.
14. **Prompt-injection defence.** Six layers (see the README table). Show the live transcript: exfiltration refused, an override sentence stripped while the P1 question is still answered, the KB-099 bait answered with nothing from KB-099.
15. **PII.** Masked first, before any embedding, LLM call, log or audit row: regex for structured ids, Presidio + spaCy NER for names anywhere. Show the `query_audit` row: `My manager [PERSON] says my VPN shows ZT-401`. The audit identifies the employee only by an HMAC pseudonym.
16. **Evaluation.** 34 cases scored separately for retrieval, exclusion, abstention, citations, content, PII and safety, each run 3 times (flaky = fail). Point out that I found and fixed real failures (27 → 32 → 33 → 34) and changed the dataset only once, because the check itself was wrong (the K4 negation). Then the **held-out set**: 20 cases written before the hardening pass; baseline 19/20 exposed the name leak (H20); after the fixes 20/20 × 3.
17. **Latency, scale and failure.** p50 2.0 s, p95 3.7 s; ~2.0 s is generation. 400 tickets/day is under 1 request/minute on average, so the DB is not the bottleneck. Stateless replicas (one worker each), Redis-shared rate limits, a 30 s deadline per question, and a circuit breaker that turns an OpenAI outage into an instant "raise a ticket". Show `/metrics`.
18. **Production.** SSO (OIDC) and the admin role, Alembic migrations, the production config guard that refuses to start unsafely, CI. Then the prioritised list in the README: what still needs Vectra (identity provider, real tickets, key rotation).

## 2. Likely interview questions

**1. Why exclude KB-002 at ingestion *and* filter at query time?**
Defence in depth. Ingestion exclusion means its text is never embedded. The query-time filter protects against a status changing later, a missed re-index, or a chunk left active by a bug (`test_stale_chunk_of_old_version_is_never_served`). Similarity must never decide authority.

**2. Why Postgres/pgvector rather than Pinecone?**
Governance and lifecycle need joins, transactions and an audit trail. Pinecone metadata filters can express `status=current` but not "this chunk belongs to the document's current hash", and they need a second store for audit. The trade-off: at very large scale, a managed vector DB scales more easily.

**3. Why RRF instead of a weighted score sum?**
Cosine similarity and `ts_rank` are on different, unstable scales. RRF uses only ranks, has one parameter (k=60, the standard value), and is robust. The trade-off is that it discards score magnitudes.

**4. How did you choose the similarity threshold?**
From `scripts/calibrate.py` over the dataset. Answerable questions scored 0.334–0.653 and out-of-KB 0.170–0.349. They overlap, so I chose recall-first 0.31 and rely on LLM abstention plus citation checks above it. With 34 questions this is a sanity check, not a statistically valid calibration.

**5. What stops the model from citing an article it didn't use?**
Every citation must include a verbatim supporting quote, and code verifies that the quote occurs in that article's retrieved text. Citation precision was 1.0. A quote proves support for *some* claim, not every sentence, so two more checks run on the whole answer: every number+unit must appear in the evidence, and every sentence must share at least half its content-word stems with it. The sentence check is lexical; claim-level NLI is the next step if real traffic shows paraphrased inventions.

**6. Can the LLM override an abstention?**
No. The evidence gate runs first, and if evidence is insufficient the model is never called. The model can only *add* abstentions.

**7. How is prompt injection handled?**
In layers: instruction hierarchy, untrusted tagged blocks with escaping, pattern detection (refuse exfiltration, strip override sentences), no tools, ingestion and query-time quarantine of injected chunks, and output checks (canary, rule text, secrets, unsafe advice, invented specifics). Detection is a signal only. Paraphrased attacks can evade the patterns, which is why the other layers don't depend on it.

**8. Why not reject every question containing "ignore" or "system"?**
False positives would block real questions ("Can I ignore the Negotiating message?"). The patterns need an override *structure*, and tests assert that the legitimate phrasings pass.

**9. How do you stop PII reaching OpenAI?**
`guard_input` masks before anything else, and only the masked text is embedded, sent, logged or audited. The output is masked again. Names are found by Presidio + spaCy NER anywhere in the text, with a KB-vocabulary allow-list so product names like "ZenTunnel" are not masked. The limitation: the small model misses some lone Indian first names; the regex self-introduction rule is the backstop.

**10. What happens when KB-007 is edited?**
The hash changes, the version increments, a `document_versions` row is added, old chunks are deactivated and new ones embedded in one transaction per document. If embedding fails, the old version keeps serving and the failure is logged in the manifest.

**11. How do you keep tables intact?**
Tables are atomic blocks in the chunker. A section is packed block by block, so a table can only move as a whole. It's tested with `max_chars=200`.

**12. Why heading-level chunks instead of whole articles?**
Precision for longer articles (KB-007 install vs. errors) while keeping short ones whole. The section prefix keeps context. With a KB this small, whole-article chunks would also work. Headings scale better.

**13. How does the dock-printer answer include ext. 4357 when KB-005 doesn't mention it?**
Definition expansion. The chunker records terms defined in table first columns (P1–P4, ZT-401). If the evidence uses "P1" but doesn't define it, the defining KB-003 chunk is added, labelled as a definition.

**14. What did the evaluation catch?**
The model abstained on "VPN server address" because the KB says "Gateway". It abstained on Linux even though "not covered; raise a ticket" is an answer. It also gave single-value answers that dropped the 5-attempt trigger and the 1-hour first response. A prompt change then made the Linux answer abstain 8 of 8 times. Each was fixed and re-measured. One dataset check was wrong (it flagged a correct "do *not* install as local admin") and was corrected.

**15. How do you handle LLM non-determinism?**
Temperature 0, a strict schema, deterministic gates, and every evaluation case run 3 times: a case passes only if all runs pass, and flaky cases are reported. CI runs both sets on every change to main. One pass is not proof.

**16. Latency budget?**
p50 2.0 s: embedding ~0.46 s, retrieval ~0.11 s, generation ~2.0 s, inside a hard 30 s budget per question (each OpenAI call gets min(20 s, time left), retries only if they fit). Improvements: streaming, a cached answer for frequent questions keyed by masked question + KB version, and regional endpoints.

**17. How would you scale to 3,000 users?**
Load is low (~400 questions a day). Stateless FastAPI replicas behind a gateway, one worker each, with a DB connection pool. Rate limits are per employee (from the SSO token) and shared in Redis; if Redis fails, each replica falls back to local limits. OpenAI calls are deadline-bounded and go through a circuit breaker that tells the employee to raise a ticket when OpenAI is down. Prometheus shows abstention rate, validation failures, stage latency and circuit state.

**18. What's in the audit log, and why?**
Request id, masked question, an HMAC pseudonym of the employee (SSO only; a plain hash of an employee id could be reversed by enumeration), PII types, injection flags, retrieved and cited doc ids, abstain reason, top similarity and latency. Written asynchronously so it never slows the answer. That's enough to investigate a complaint or measure abstention, without storing raw personal data. A retention policy is still needed.

**19. Why both regex and Presidio for PII?**
Regex is deterministic and exact for structured Indian identifiers (Aadhaar, PAN, mobile, employee id). NER is needed for free-text names, which regex can't do; the held-out case H20 ("My manager Rahul Verma...") proved it. The registry is trimmed to the PERSON recogniser only, loaded at startup, and if the model fails to load the service keeps running on regex.

**20. What would you change first before going live?**
Connect SSO to Vectra's real identity provider, rotate the development OpenAI key, build a ticket-based test set and recalibrate on it, trigger re-indexing automatically on status change, add deterministic P1 phone guidance, and roll out to service-desk agents first.
