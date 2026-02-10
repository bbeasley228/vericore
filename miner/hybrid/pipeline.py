"""
Hybrid evidence pipeline: multi-query search → filter → concurrent fetch → extract → snippet selection → verify.
Aligns with vericore_miner_strategy.md and MINER_OUTPUT_SCHEMA.md.

Scoring alignment (documents/scoring_mechanics_subnet_70.md, shared/scores.py):
- Duplicate domains: validator applies domain_factor = 1/(2^(times_used-1)); we return at most ONE evidence per domain.
- Non-HTTPS URL: -2 → we filter to HTTPS only.
- Blacklisted domain: -5 → we support MINER_BLACKLISTED_DOMAINS and filter them out.
- Snippet not found in URL: -1 → we verify excerpt exists on page (same normalization as validator).
- Context too similar / snippet same as statement: -5 or -10 → we penalize parroting in relevance_score.
- Using search as evidence / search web page: -5 → we reject search-engine URLs.
- Fake snippet: -5 → we only return excerpts that pass substring verification on fetched page.
- Invalid excerpt (< 5 words): -5 → we enforce MIN_EXCERPT_WORDS.
- Approved URL multiplier 3x → we prefer .gov/.edu in ranking (domain_rank_score).
- Speed factor: faster responses get higher multiplier → we use tight timeouts and parallel fetch.
- Domain registered recently: -1 → validator checks; we cannot check in miner.
"""

import asyncio
import random
import re
import os
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import urlparse

import httpx
import bittensor as bt
from bs4 import BeautifulSoup
import tldextract
from tenacity import (
  AsyncRetrying,
  retry_if_exception_type,
  stop_after_attempt,
  wait_exponential,
)

try:
  import trafilatura
except ImportError:
  trafilatura = None

from shared.veridex_protocol import SourceEvidence

# --- Constants (schema + strategy) ---
MAX_EVIDENCE_ITEMS = 5
MIN_EXCERPT_WORDS = 5
CONNECT_TIMEOUT = 1.5
READ_TIMEOUT = 3.0
TOTAL_PIPELINE_TIMEOUT = 25.0  # end-to-end budget
MAX_SEARCH_RESULTS = 25  # max (url, snippet) from search before filter; larger pool = better domain diversity for fetch
MAX_URLS_TO_FETCH = 10  # fewer pages for ~half fetch time; still enough for 5+ domains
MAX_CONCURRENT_FETCHES = 8
FETCH_EXTRACT_TIMEOUT = 6.5  # cap fetch+extract so slow URLs don't block
MAX_HTML_BYTES = 500_000  # cap HTML size before extraction to speed parsing
RELEVANCE_MIN_SCORE = (
  0.10  # min word-overlap; lower so more pages yield at least one candidate
)

# Search engine hostnames to reject (validator penalty)
SEARCH_DOMAIN_SUBSTRINGS = (
  "google.com/search",
  "bing.com/search",
  "duckduckgo.com",
  "yahoo.com/search",
  "baidu.com",
  "yandex.",
)

# Prefer these TLDs for ranking (optional boost)
AUTHORITATIVE_TLDS = (".gov", ".edu", ".org")

# Rotating User-Agents to reduce 403s / bot blocking
USER_AGENTS = [
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0",
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2.1 Safari/605.1.15",
  "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
]


def _normalize_text_for_verify(text: str) -> str:
  """Match validator normalization so our verification aligns with theirs."""
  if not text:
    return ""
  text = re.sub(r"\[\s*\d+\s*\]", "", text)
  text = re.sub(r'["""' "`´]", "'", text)
  text = re.sub(r"[–—−]", "-", text)
  text = re.sub(r"[^\w\s'-]", "", text)
  text = text.lower()
  text = re.sub(r"\s+", " ", text).strip()
  return text


def _excerpt_verified_in_page(excerpt: str, page_text: str) -> bool:
  """True if excerpt exists in page after same normalization as validator."""
  if not excerpt or not page_text or len(excerpt.strip()) < 10:
    return False
  norm_excerpt = _normalize_text_for_verify(excerpt)
  norm_page = _normalize_text_for_verify(page_text)
  if len(norm_excerpt) < 15:  # avoid trivial matches
    return False
  return norm_excerpt in norm_page


def _word_count(s: str) -> int:
  return len(s.split())


def _is_search_engine_url(url: str) -> bool:
  try:
    u = url.lower().strip()
    return any(part in u for part in SEARCH_DOMAIN_SUBSTRINGS)
  except Exception:
    return True


def _extract_domain(url: str) -> Optional[str]:
  try:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
      return None
    hostname = parsed.hostname or ""
    ext = tldextract.extract(hostname)
    return f"{ext.domain}.{ext.suffix}" if ext.suffix else ext.domain
  except Exception:
    return None


def _domain_rank_score(url: str) -> int:
  """Higher = more authoritative (for tie-breaking)."""
  try:
    hostname = (urlparse(url).hostname or "").lower()
    for tld in AUTHORITATIVE_TLDS:
      if hostname.endswith(tld):
        return 2
    if "wikipedia.org" in hostname:
      return 1
    return 0
  except Exception:
    return 0


# --- Query generation (strategy: multi-query) ---
def generate_queries(statement: str) -> List[str]:
  """Generate query variants for better coverage (claim, contradiction, fact-check, authoritative)."""
  s = statement.strip()
  if not s:
    return []
  words = s.split()[:8]
  keyword_phrase = " ".join(words) if words else s[:80]
  queries = [
    s,
    f'fact check "{keyword_phrase}"',
    f"{s} false debunked contradicted",
    f"site:wikipedia.org {keyword_phrase}",
    f'site:.gov OR site:.edu "{keyword_phrase}"',
  ]
  return [q.strip() for q in queries if q.strip()][:5]


# --- Search backends (sync httpx to avoid extra dependency) ---
def _serpapi_extract_url_snippet(
  item: dict, link_key: str = "link", snippet_keys: Optional[List[str]] = None
) -> Optional[Tuple[str, str]]:
  """Extract (url, snippet) from a SerpAPI result item. link_key and snippet_keys can vary by result type."""
  snippet_keys = snippet_keys or ["snippet", "answer", "description", "content"]
  link = (item.get(link_key) or item.get("redirect_link") or "").strip()
  if not link or not link.startswith("https://"):
    return None
  snippet = ""
  for k in snippet_keys:
    if item.get(k):
      snippet = (item.get(k) or "").strip()
      break
  return (link, snippet)


def _serpapi_parse_extra_sources(data: dict, seen_urls: set) -> List[Tuple[str, str]]:
  """Parse answer_box and knowledge_graph from SerpAPI response when they provide URLs."""
  extra: List[Tuple[str, str]] = []

  # answer_box: can have link + answer/snippet (e.g. type "organic_result" or direct answer with source link)
  answer_box = data.get("answer_box")
  if isinstance(answer_box, dict):
    link = (answer_box.get("link") or answer_box.get("redirect_link") or "").strip()
    if link and link.startswith("https://") and link not in seen_urls:
      snippet = (
        answer_box.get("answer")
        or answer_box.get("snippet")
        or answer_box.get("content")
        or ""
      ).strip()
      extra.append((link, snippet))
      seen_urls.add(link)

  # knowledge_graph: source (name/link), website, and sometimes related links
  kg = data.get("knowledge_graph")
  if isinstance(kg, dict):
    # Primary source link
    source = kg.get("source")
    if isinstance(source, dict):
      link = (source.get("link") or source.get("redirect_link") or "").strip()
      if link and link.startswith("https://") and link not in seen_urls:
        snippet = (kg.get("description") or source.get("name") or "").strip()
        extra.append((link, snippet))
        seen_urls.add(link)
    # Website (e.g. official site)
    website = kg.get("website")
    if isinstance(website, dict):
      link = (website.get("link") or website.get("redirect_link") or "").strip()
      if link and link.startswith("https://") and link not in seen_urls:
        snippet = (kg.get("description") or "").strip()
        extra.append((link, snippet))
        seen_urls.add(link)

  return extra


def _search_serpapi(queries: List[str], api_key: str) -> List[Tuple[str, str]]:
  """Returns list of (url, snippet_from_search). Uses organic_results, answer_box, and knowledge_graph when they have URLs."""
  results: List[Tuple[str, str]] = []
  seen_urls: set = set()
  for q in queries[:3]:  # limit to 3 to stay within time
    try:
      with httpx.Client(timeout=5.0) as client:
        r = client.get(
          "https://serpapi.com/search",
          params={"q": q, "api_key": api_key, "num": 8},
        )
        r.raise_for_status()
        data = r.json()

      # 1) Organic results (main web results; always have link + snippet)
      organics = data.get("organic_results") or []
      for item in organics:
        pair = _serpapi_extract_url_snippet(item)
        if pair and pair[0] not in seen_urls:
          seen_urls.add(pair[0])
          results.append(pair)

      # 2) Answer box / knowledge graph when they provide a URL (adds diversity, often authoritative)
      results.extend(_serpapi_parse_extra_sources(data, seen_urls))
    except Exception as e:
      bt.logging.warning(f"SerpAPI query failed: {e}")
    if len(results) >= MAX_SEARCH_RESULTS:
      break
  return results[:MAX_SEARCH_RESULTS]


def _search_searxng(queries: List[str], base_url: str) -> List[Tuple[str, str]]:
  """Returns list of (url, snippet). base_url e.g. https://search.example.com."""
  results: List[Tuple[str, str]] = []
  seen_urls: set = set()
  search_url = base_url.rstrip("/") + "/search"
  for q in queries[:3]:
    try:
      with httpx.Client(timeout=6.0) as client:
        r = client.get(
          search_url,
          params={"q": q, "format": "json"},
        )
        r.raise_for_status()
        data = r.json()
      for item in (data.get("results") or [])[:8]:
        link = (item.get("url") or "").strip()
        snippet = (item.get("content") or "").strip()
        if link and link not in seen_urls and link.startswith("https://"):
          seen_urls.add(link)
          results.append((link, snippet))
    except Exception as e:
      bt.logging.warning(f"SearxNG query failed: {e}")
    if len(results) >= MAX_SEARCH_RESULTS:
      break
  return results[:MAX_SEARCH_RESULTS]


async def _serpapi_one_query(
  client: httpx.AsyncClient, query: str, api_key: str
) -> List[Tuple[str, str]]:
  """One SerpAPI request; returns (url, snippet) list for that query."""
  out: List[Tuple[str, str]] = []
  try:
    r = await client.get(
      "https://serpapi.com/search",
      params={"q": query, "api_key": api_key, "num": 8},
    )
    r.raise_for_status()
    data = r.json()
    seen: set = set()
    for item in data.get("organic_results") or []:
      pair = _serpapi_extract_url_snippet(item)
      if pair and pair[0] not in seen:
        seen.add(pair[0])
        out.append(pair)
    out.extend(_serpapi_parse_extra_sources(data, seen))
  except Exception as e:
    bt.logging.warning(f"SerpAPI query failed: {e}")
  return out


async def _searxng_one_query(
  client: httpx.AsyncClient, query: str, base_url: str
) -> List[Tuple[str, str]]:
  """One SearxNG request; returns (url, snippet) list for that query."""
  out: List[Tuple[str, str]] = []
  search_url = base_url.rstrip("/") + "/search"
  try:
    r = await client.get(
      search_url,
      params={"q": query, "format": "json"},
    )
    r.raise_for_status()
    data = r.json()
    for item in (data.get("results") or [])[:8]:
      link = (item.get("url") or "").strip()
      snippet = (item.get("content") or "").strip()
      if link and link.startswith("https://"):
        out.append((link, snippet))
  except Exception as e:
    bt.logging.warning(f"SearxNG query failed: {e}")
  return out


async def search_discovery_async(statement: str) -> List[Tuple[str, str]]:
  """Run multi-query search in parallel; return (url, search_snippet) list. ~half the time of sequential."""
  queries = generate_queries(statement)
  if not queries:
    return []
  to_run = queries[:3]
  api_key = os.environ.get("SERPAPI_KEY", "").strip()
  if api_key:
    async with httpx.AsyncClient(timeout=5.0) as client:
      tasks = [_serpapi_one_query(client, q, api_key) for q in to_run]
      per_query = await asyncio.gather(*tasks, return_exceptions=True)
    results: List[Tuple[str, str]] = []
    seen_urls: set = set()
    for x in per_query:
      if isinstance(x, Exception):
        bt.logging.warning(f"SerpAPI parallel query failed: {x}")
        continue
      for url, snippet in x:
        if url not in seen_urls:
          seen_urls.add(url)
          results.append((url, snippet))
    return results[:MAX_SEARCH_RESULTS]
  searx_url = os.environ.get("SEARXNG_URL", "").strip()
  if searx_url:
    async with httpx.AsyncClient(timeout=6.0) as client:
      tasks = [_searxng_one_query(client, q, searx_url) for q in to_run]
      per_query = await asyncio.gather(*tasks, return_exceptions=True)
    results = []
    seen_urls = set()
    for x in per_query:
      if isinstance(x, Exception):
        bt.logging.warning(f"SearxNG parallel query failed: {x}")
        continue
      for url, snippet in x:
        if url not in seen_urls:
          seen_urls.add(url)
          results.append((url, snippet))
    return results[:MAX_SEARCH_RESULTS]
  bt.logging.warning("No SERPAPI_KEY or SEARXNG_URL set; search discovery skipped.")
  return []


# --- URL filter and rank ---
def filter_and_rank_urls(
  url_snippets: List[Tuple[str, str]],
  blacklisted_domains: Optional[set] = None,
) -> List[Tuple[str, str]]:
  """HTTPS only, no search URLs, optional blacklist, dedup by domain, rank by authority."""
  blacklisted_domains = blacklisted_domains or set()
  by_domain: dict = {}
  for url, snippet in url_snippets:
    if not url or not url.strip().lower().startswith("https://"):
      continue
    if _is_search_engine_url(url):
      continue
    domain = _extract_domain(url)
    if not domain or domain in blacklisted_domains:
      continue
    if domain not in by_domain:
      by_domain[domain] = (url, snippet, _domain_rank_score(url))
  # One URL per domain, sort by rank then order
  ordered = sorted(by_domain.values(), key=lambda x: (-x[2], x[0]))
  return [(u, s) for u, s, _ in ordered]


# --- Fetch and extract ---
def _extract_main_text(html: str) -> str:
  """Extract main article content. Prefer trafilatura, fallback to BeautifulSoup."""
  if not html or len(html.strip()) < 100:
    return ""
  if len(html) > MAX_HTML_BYTES:
    html = html[:MAX_HTML_BYTES]
  try:
    if trafilatura is not None:
      text = trafilatura.extract(
        html, include_comments=False, include_tables=False, no_fallback=True
      )
      if text and len(text.strip()) >= 50:
        return text.strip()
  except Exception:
    pass
  try:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.select("script, style, nav, iframe, noscript, aside"):
      tag.decompose()
    body = soup.find("body") or soup
    return body.get_text(separator=" ", strip=True) if body else ""
  except Exception:
    return ""


def _sentences_from_text(text: str, max_chars: int = 600) -> List[str]:
  """Split into sentences; cap length per sentence for excerpt size."""
  if not text:
    return []
  # Simple sentence split
  parts = re.split(r"(?<=[.!?])\s+", text)
  out = []
  for p in parts:
    p = p.strip()
    if not p or len(p) < 20:
      continue
    if len(p) > max_chars:
      # Split by clause
      for sub in re.split(r"\s*[,;]\s+", p):
        sub = sub.strip()
        if len(sub) >= 20:
          out.append(sub[:max_chars])
    else:
      out.append(p)
  return out


def _relevance_score(statement: str, sentence: str) -> float:
  """Word overlap (normalized); avoid snippet too similar to statement."""
  a = set(re.findall(r"[\w']+", statement.lower()))
  b = set(re.findall(r"[\w']+", sentence.lower()))
  if not a:
    return 0.0
  overlap = len(a & b) / len(a)
  # Penalize if sentence is almost the same as statement (parroting)
  if len(b) <= len(a) + 3 and overlap > 0.85:
    return 0.0
  return overlap


async def _fetch_one(
  client: httpx.AsyncClient,
  url: str,
  sem: asyncio.Semaphore,
) -> Tuple[str, str]:
  """Fetch URL and return (url, main_text). Retries on transient failures; rotates User-Agent."""
  async with sem:
    headers = {"User-Agent": random.choice(USER_AGENTS)}
    timeout = httpx.Timeout(CONNECT_TIMEOUT, read=READ_TIMEOUT)
    try:
      async for attempt in AsyncRetrying(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type((httpx.TimeoutException, httpx.ConnectError)),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=2),
        reraise=True,
      ):
        with attempt:
          r = await client.get(url, timeout=timeout, headers=headers)
          if r.status_code != 200:
            return (url, "")
          text = await asyncio.to_thread(_extract_main_text, r.text)
          return (url, text)
    except Exception:
      return (url, "")


async def fetch_and_extract(
  url_snippets: List[Tuple[str, str]],
  request_id: str,
  timeout_s: Optional[float] = None,
) -> List[Tuple[str, str, str]]:
  """Returns list of (url, search_snippet, page_text). If timeout_s is set, returns partial results when deadline is hit."""
  to_fetch = url_snippets[:MAX_URLS_TO_FETCH]
  sem = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)
  results: List[Tuple[str, str, str]] = []
  async with httpx.AsyncClient(
    follow_redirects=True,
    headers={"User-Agent": "Mozilla/5.0 (compatible; VericoreMiner/1.0)"},
  ) as client:
    task_list = [
      asyncio.create_task(_fetch_one(client, url, sem)) for url, _ in to_fetch
    ]
    if timeout_s is not None and timeout_s > 0:
      done_set, pending = await asyncio.wait(
        task_list, timeout=timeout_s, return_when=asyncio.ALL_COMPLETED
      )
      for t in pending:
        t.cancel()
      # Preserve order: iterate by index and collect completed results
      for i, t in enumerate(task_list):
        if t in done_set and not t.cancelled():
          try:
            url, page_text = t.result()
            search_snippet = to_fetch[i][1] if i < len(to_fetch) else ""
            results.append((url, search_snippet, page_text or ""))
          except Exception:
            pass
      if pending:
        bt.logging.debug(
          f"{request_id} | Fetch timeout: {len(results)}/{len(to_fetch)} pages in time"
        )
    else:
      done = await asyncio.gather(*task_list, return_exceptions=True)
      for i, d in enumerate(done):
        if isinstance(d, Exception):
          continue
        url, page_text = d
        search_snippet = to_fetch[i][1] if i < len(to_fetch) else ""
        results.append((url, search_snippet, page_text or ""))
  return results


# --- Snippet selection and verification ---
@dataclass
class Candidate:
  url: str
  excerpt: str
  score: float
  domain: str = ""


def select_and_verify_candidates(
  statement: str,
  fetched: List[Tuple[str, str, str]],
  request_id: str,
) -> List[Candidate]:
  """From each page pick best sentence(s), verify in page, return scored candidates."""
  candidates: List[Candidate] = []
  for url, search_snippet, page_text in fetched:
    if not page_text or len(page_text) < 50:
      continue
    domain = _extract_domain(url) or ""
    sentences = _sentences_from_text(page_text)
    for sent in sentences:
      if _word_count(sent) < MIN_EXCERPT_WORDS:
        continue
      score = _relevance_score(statement, sent)
      if score < RELEVANCE_MIN_SCORE:
        continue
      if not _excerpt_verified_in_page(sent, page_text):
        continue
      candidates.append(Candidate(url=url, excerpt=sent, score=score, domain=domain))
    # If we have a good search snippet and it appears on page, add it
    if search_snippet and _word_count(search_snippet) >= MIN_EXCERPT_WORDS:
      if _excerpt_verified_in_page(search_snippet, page_text):
        sc = _relevance_score(statement, search_snippet)
        if sc >= RELEVANCE_MIN_SCORE:
          candidates.append(
            Candidate(url=url, excerpt=search_snippet, score=sc, domain=domain)
          )
  # Dedup by (url, normalized excerpt)
  seen = set()
  unique = []
  for c in candidates:
    key = (c.url, _normalize_text_for_verify(c.excerpt))
    if key not in seen:
      seen.add(key)
      unique.append(c)
  return unique


def select_final_evidence(
  candidates: List[Candidate],
  max_items: int = MAX_EVIDENCE_ITEMS,
) -> List[SourceEvidence]:
  """
  Select up to max_items evidence with strict one-per-domain.
  Validator applies domain_factor = 1.0 / (2^(times_used-1)): duplicate domains
  get 0.5x, 0.25x, etc. So we never return more than one snippet per domain.
  """

  def sort_key(c: Candidate):
    return (-c.score, -_domain_rank_score(c.url))

  sorted_c = sorted(candidates, key=sort_key)
  chosen: List[SourceEvidence] = []
  used_domains: set = set()
  for c in sorted_c:
    if len(chosen) >= max_items:
      break
    if c.domain in used_domains:
      continue  # strict one per domain to avoid validator domain_factor penalty
    chosen.append(SourceEvidence(url=c.url, excerpt=c.excerpt))
    used_domains.add(c.domain)
  return chosen[:max_items]


# --- Top-level async pipeline ---
def _empty_timings() -> dict:
  return {
    "search_s": 0.0,
    "filter_s": 0.0,
    "fetch_s": 0.0,
    "select_verify_s": 0.0,
    "total_s": 0.0,
    "urls_from_search": 0,
    "urls_after_filter": 0,
    "urls_fetched": 0,
    "candidates_count": 0,
  }


async def _pipeline_core(
  statement: str,
  request_id: str,
  preferred_sources: List,
  blacklisted_domains: Optional[set],
) -> Tuple[List[SourceEvidence], dict]:
  """Inner pipeline; run under asyncio.wait_for for timeout."""
  timings = _empty_timings()
  t0 = time.perf_counter()

  t1 = time.perf_counter()
  url_snippets = await search_discovery_async(statement)
  if preferred_sources:
    for u in preferred_sources:
      if (
        u and u.strip().lower().startswith("https://") and not _is_search_engine_url(u)
      ):
        url_snippets.insert(0, (u.strip(), ""))
  timings["search_s"] = time.perf_counter() - t1
  timings["urls_from_search"] = len(url_snippets)
  if not url_snippets:
    bt.logging.info(f"{request_id} | No URLs from search")
    timings["total_s"] = time.perf_counter() - t0
    return [], timings

  t2 = time.perf_counter()
  url_snippets = filter_and_rank_urls(url_snippets, blacklisted_domains)
  timings["filter_s"] = time.perf_counter() - t2
  timings["urls_after_filter"] = len(url_snippets)
  if not url_snippets:
    timings["total_s"] = time.perf_counter() - t0
    return [], timings

  t3 = time.perf_counter()
  fetched = await fetch_and_extract(
    url_snippets, request_id, timeout_s=FETCH_EXTRACT_TIMEOUT
  )
  timings["fetch_s"] = time.perf_counter() - t3
  timings["urls_fetched"] = len(fetched)

  t4 = time.perf_counter()
  candidates = select_and_verify_candidates(statement, fetched, request_id)
  evidence = select_final_evidence(candidates)
  timings["select_verify_s"] = time.perf_counter() - t4
  timings["candidates_count"] = len(candidates)

  timings["total_s"] = time.perf_counter() - t0
  bt.logging.info(
    f"{request_id} | Hybrid pipeline: {len(evidence)} evidence in {timings['total_s']:.2f}s"
  )
  return evidence, timings


async def run_pipeline_async(
  statement: str,
  request_id: str,
  preferred_sources: Optional[List[str]] = None,
  blacklisted_domains: Optional[set] = None,
) -> List[SourceEvidence]:
  """Full pipeline: search → filter → fetch → extract → select → verify → format."""
  result, _ = await run_pipeline_async_with_timing(
    statement, request_id, preferred_sources, blacklisted_domains
  )
  return result


async def run_pipeline_async_with_timing(
  statement: str,
  request_id: str,
  preferred_sources: Optional[List[str]] = None,
  blacklisted_domains: Optional[set] = None,
) -> Tuple[List[SourceEvidence], dict]:
  """
  Full pipeline with per-stage timing. Enforces TOTAL_PIPELINE_TIMEOUT; on timeout returns [].
  Returns (evidence_list, timings_dict).
  """
  preferred_sources = preferred_sources or []
  try:
    return await asyncio.wait_for(
      _pipeline_core(statement, request_id, preferred_sources, blacklisted_domains),
      timeout=TOTAL_PIPELINE_TIMEOUT,
    )
  except asyncio.TimeoutError:
    bt.logging.warning(
      f"{request_id} | Pipeline timeout after {TOTAL_PIPELINE_TIMEOUT}s"
    )
    t = _empty_timings()
    t["total_s"] = TOTAL_PIPELINE_TIMEOUT
    return [], t
