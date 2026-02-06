# Building a High-Performance Vericore Miner in Python

## Introduction  
A **Vericore miner** is a node that processes input claims and returns evidence-backed validations on Bittensor Subnet-70 (Vericore). Miners must quickly find credible sources, extract relevant snippets that **support or refute** a claim, and format responses correctly.

This guide provides a practical strategy to build a high-performing miner in Python using existing frameworks, plus a hybrid approach for search + crawling, with implementation tips and monetization guidance.

---

## 1. Build on Existing Frameworks (Perplexity / Perplexica)

Vericore provides sample miners:
- **Perplexity Miner**: uses Perplexity’s search/API to retrieve answers + sources (fast baseline, less control).
- **Perplexica Miner**: open-source, self-hosted search assistant using meta-search (SearxNG) and optional LLM synthesis (more control, extensible).

### Recommended extensions
1. **Multi-query generation**
   - Query A: the claim as-is  
   - Query B: add “false”, “hoax”, “debunked”, “contradicted”  
   - Query C: “site:wikipedia.org <keywords>” (for stable facts)  
   - Query D: “site:.gov OR site:.edu <keywords>” (for authoritative references)

2. **Result filtering**
   - Drop non-HTTPS, junk domains, irrelevant content farms.
   - Prefer gov/edu, major news, official orgs, primary sources.

3. **Custom ranking**
   - Score results by: domain trust + keyword overlap + semantic similarity.

4. **LLM usage (optional)**
   - If you use an LLM to write the final explanation, constrain it to **only** use retrieved evidence.
   - Never allow the model to invent quotes.

---

## 2. Search Strategy Options: APIs vs Custom Crawling

| Approach | Advantages | Disadvantages |
|---|---|---|
| **Third-party Search APIs** (Bing, Google CSE, SerpAPI, Perplexity API) | Fast discovery, strong ranking, easy integration | Cost, rate limits, dependency on provider, TOS constraints |
| **Custom crawler + local index** | Independence, tunable corpus, lower recurring cost | Hard to match web-scale relevance, slow for real-time, heavy maintenance, compliance risks |
| **Hybrid (recommended)**: API discovery + your own fetch/parse | High relevance + quote authenticity; controllable; good latency if parallelized | More complex implementation; still some API dependence |

**Recommendation:** Use **hybrid** for competitive performance.

---

## 3. Hybrid Pipeline (Practical Implementation)

### Step 0: Time budget
Typical target end-to-end budget: **3–8 seconds** (depends on validator timeouts).  
Use per-stage timeouts so one bad site doesn’t stall the request.

### Step 1: Search (discovery)
- Call a search API (or SearxNG) using 2–4 query variants.
- Keep top **N=5–10** URLs.

### Step 2: Filter & rank URLs
- Enforce **HTTPS-only**.
- Remove blacklisted/low-quality domains.
- Prefer diverse domains (avoid duplicates).

### Step 3: Concurrent fetch
- Fetch top **K=3–6** pages in parallel using async HTTP (`httpx`/`aiohttp`).
- Use short timeouts (e.g., connect=2s, read=3s).

### Step 4: Extract main text
- Strip boilerplate; keep article body.
- Tools: `readability-lxml`, `trafilatura`, or custom BS4/lxml extraction.

### Step 5: Find candidate snippets
- Split into sentences/paragraphs.
- Candidate selection:
  - Keyword filter for named entities / key terms.
  - Semantic similarity using sentence embeddings.
- Keep top 3–10 candidates per page.

### Step 6: Determine stance (support/refute/neutral)
- Use lightweight NLI model (optional but effective), or heuristics.
- Prefer **strong support** or **strong contradiction** snippets.

### Step 7: Verify quote authenticity
- Ensure the exact quote exists in fetched page text.
- If not found (dynamic content), try:
  - Headless rendering (Playwright/Selenium) **only as fallback**
  - Or drop the source and try next candidate.

### Step 8: Select up to 5 evidence items
- Prefer domain diversity.
- Include support and contradiction if both exist and sources are credible.

### Step 9: Format response
Return evidence in the required schema:
- URL (HTTPS)
- Exact excerpt quote (minimum length, avoid near-identical parroting of claim)

---

## 4. Evidence and Formatting Best Practices (Score Optimization)

### Evidence quality
- Use quotes that directly mention the key fact, number, date, or causal statement.
- Avoid vague context or broad statements that don’t address the claim.

### Authenticity (critical)
- Do **not** paraphrase.
- Do **not** fabricate.
- Always verify quote substring exists in the downloaded page content.

### Domain diversity
- Avoid repeating the same domain multiple times.
- Prefer multiple independent sources when possible.

### Speed
- Parallel fetch.
- Early stopping: once you have 2–3 strong sources, return immediately.

---

## 5. Snippet Authenticity Automation

**Fast verification**
- Normalize whitespace (collapse runs, handle newlines)
- Ensure exact match exists in extracted text

**Fallback for JS-heavy pages**
- Playwright headless fetch:
  - Render page
  - Extract full DOM text or main content selector
  - Re-run match verification

**Optional snapshotting**
- Log a small window of text around the quote for debugging
- Store page HTML hash to detect source drift

---

## 6. Recommended Python Packages

### Networking
- `httpx` (async), `aiohttp` (async), `requests` (simple)
- `tenacity` (retries)

### Parsing / extraction
- `beautifulsoup4`, `lxml`
- `readability-lxml`, `trafilatura`

### URL / domain utilities
- `tldextract`, `validators`

### Semantic retrieval / stance
- `sentence-transformers` (fast embedding models)
- `transformers` (NLI / QA models)

### Headless rendering
- `playwright` (recommended)
- `selenium` (alternative)

---

## 7. Logging & Error Handling

### Logging
Log per request:
- request_id / claim hash
- queries used
- selected URLs (and why)
- latency per stage
- evidence chosen and verification status

### Error handling
- If search API fails, fall back to alternate provider or cached sources.
- If a page fails to fetch, skip quickly.
- If no valid evidence found, return empty evidence list (better than fake evidence).

---

## 8. Monetization & Ranking Strategy

### Why scoring matters
Rewards are driven by validator scoring and moving average performance. Consistency matters more than occasional spikes.

### Practical optimization rules
1. **Never fabricate** (one bad response can crush average).
2. **Prefer fewer, stronger snippets** over many weak ones.
3. **Use authoritative sources** (gov/edu/official orgs/major news).
4. **Keep latency low** with async and early stopping.
5. **Track rank** on subnet explorers / dashboards, plus local logs.

---

## 9. Benchmarking & Testing

### Datasets
- **FEVER**: claims labeled supported/refuted/NEI with evidence from Wikipedia.

### Local testing
- Write a harness that:
  - Sends claims to your miner
  - Fetches returned URLs
  - Confirms quote matches
  - Runs an NLI model to estimate support/refute strength
  - Measures latency

### Regression suite
- Maintain a curated set of ~200 diverse claims:
  - numeric facts, dates, “X founded Y”, medical claims, current events (be careful with time)

---

## Implementation Checklist (Quick)

- [ ] Start from Perplexica or existing sample miner structure  
- [ ] Add multi-query generation  
- [ ] Add URL filtering (HTTPS, domain quality, dedup)  
- [ ] Implement async fetching + strict timeouts  
- [ ] Extract main text (readability/trafilatura)  
- [ ] Candidate snippet selection + stance scoring  
- [ ] Quote authenticity verification (exact substring check)  
- [ ] Headless fallback for dynamic sites  
- [ ] Return up to 5 evidence items, domain-diverse  
- [ ] Strong logging + failure fallbacks  
