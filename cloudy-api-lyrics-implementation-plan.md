# Cloudy-API — Native Lyrics Extraction Implementation Plan

> Living repository document. Update it as implementation progresses; it is the durable handoff between coding-agent sessions.

| Field | Value |
|---|---|
| Project | Cloudy / Cloudy-API |
| Plan ID | LYR-001 |
| Repository | Cloudy-API (FastAPI, Python >=3.15, uv, Docker on Railway) |
| Companion plan | `cloudy-lyrics-implementation-plan.md` — **not found** in the sibling Nuxt checkout (`../skykids-produccion-app`) on 2026-12-01; treat as missing until located |
| Status | Implemented offline (B01, B04–B10 verified 2026-12-01). Not released: live provider access, permission, Railway and frontend gates are open (B02, B03, B11–B13) |
| Contract revision | v1, implemented at `POST /api/lyrics/extract`; not yet agreed with the frontend (R06) |
| Last updated | 2026-12-01 (offline implementation) |
| Current task | B02 (needs permission and live access), then B03 sign-off with the frontend |

## 1. Session continuity protocol

At the beginning of **every** session:

1. Read this entire plan, repository instructions (`AGENTS.md` or equivalent), and the latest session handoff below.
2. Inspect `git status --short`, the current branch, recent commits, and relevant diffs. Do not overwrite unrelated work.
3. Verify completed tasks against actual code and recorded evidence; a checkbox alone does not prove completion.
4. Review open blockers, architecture decisions, the current API contract, and companion-repository dependencies.
5. Resume the first incomplete task whose dependencies are satisfied, or the explicitly recorded next task. Reproduce relevant failures before fixing them.

Before ending **every** session, even if interrupted or blocked:

- Update the status, last-updated date, current task, and checklist. Mark `[x]` only when the task's acceptance criteria have been verified; retain `[ ]` and explain partial work otherwise.
- Record implementation decisions, changed paths, commands actually executed, results, remaining risks and the next concrete action in a dated handoff entry.
- Record the commit SHA if available, and distinguish committed from uncommitted changes. Never commit, push, deploy, rotate secrets or delete resources without the appropriate authorization.
- Update the contract snapshot and communicate any breaking change to the frontend plan; never silently diverge.
- Do not store tokens, personal data, full copyrighted lyrics or unredacted production responses in this document or test artifacts.

This file is the project memory, not a substitute for the code, OpenAPI schema, or test evidence. If they disagree, investigate and reconcile them. Repository instructions and explicit user direction take precedence.

## 2. Context and goal

Cloudy is a Nuxt/Vue application used by a church multimedia team, including children's meetings. Its Canciones page currently retrieves Letras.com pages through Apify's `apify/rag-web-browser` Actor (`server/utils/lyrics-crawler.ts` in the Nuxt repository, the only Apify boundary). Its own FastAPI service, Cloudy-API, runs on Railway and already provides YouTube downloads (pytubefix) and lyrics-to-PowerPoint conversion. Apify trial credits are expiring.

Labels used in this document: **Verified** = read in the repository source on the date given; **Proposed** = design not yet implemented; **Unverified** = needs a live, deployment or permission check that has not been performed.

Replace the lyrics scraping integration with a narrowly scoped backend feature. Cloudy submits only the lyrics page URL; Cloudy-API retrieves the permitted page, identifies the original lyrics container, extracts metadata where reliable, normalizes the lyrics and returns JSON. Provider HTML and selectors stay entirely on the backend.

```mermaid
flowchart LR
  A[Cloudy] -->|POST URL| B[FastAPI lyrics endpoint]
  B --> C[Validate URL and resolve provider]
  C --> D[Async HTTP client]
  D --> E[Letras.com]
  E --> F[Provider-specific HTML parser]
  F --> G[Normalize stanzas]
  G --> H[Typed JSON response]
  H --> A
```

### Scope and non-goals

- First provider: Letras.com only. Add other providers only in a later approved scope.
- Reuse the existing unversioned `/api` prefix, `X-API-Key` authentication, error envelope, logging, lifecycle, packaging and test conventions (§8).
- Use HTTPX and BeautifulSoup, both already declared in `pyproject.toml`; no Chromium, Selenium, proxy service, new Railway service, Redis or generic public scraping endpoint by default.
- Preserve YouTube functionality and resource availability.
- Additive only: the existing `POST /api/lyrics/pptx` and `POST /api/lyrics/pptx/batch` routes must keep their behavior and contract.
- This repository holds no Apify code or setting; the Apify integration and its cutover belong to the Nuxt repository.
- Do not circumvent CAPTCHA, access controls or rate limits. Verify provider terms and applicable copyright permissions for retrieval and display before production use; public availability is not itself permission.

### Consumer: Cloudy Canciones (verified in `../skykids-produccion-app`, branch `development`, commit `f880468`, 2026-12-01)

The backend feature must let the Nuxt app keep these behaviors; none of them moves into Cloudy-API in this plan.

- `shared/validation/songs.ts` (`parseLetrasUrl`): accepts only `https`, exact hosts `letras.com` / `www.letras.com`, no port, no userinfo, exactly two path segments matching `[a-z0-9-]+`; canonicalizes to `https://letras.com/<artist>/<song>` (no `www.`, query, fragment or trailing slash; lowercase path). The request body allows `url` up to 2048 characters.
- `server/api/songs/fetch.post.ts`: requires the `editor` role; an invalid link is `400` with a `reason`; a song already stored under the canonical URL is opened **without crawling** (`crawled: false`); only a new URL is crawled, validated and saved (`201`, `crawled: true`). A failure writes nothing.
- `server/utils/songs.ts` (`readCrawledSong`): upstream `404`/`410` → `no_lyrics`; other status `>= 400` → `crawl_failed`; a final URL that is not a Letras song URL, or whose **normalized** form differs from the requested canonical URL → `no_lyrics` (Letras redirects a missing song to another song with `200`); unparseable or empty lyrics → `no_lyrics`. Title falls back to one derived from the URL slug; artist may be `null`. Limits: 300 lines and 500,000 characters of reconstructed HTML (`lyrics_too_long`, `422`). Lyrics are stored as stanzas (`string[][]`), never HTML.
- `server/api/songs/[id]/refresh.post.ts` / `replaceLyrics`: a failed refresh leaves the stored lyrics untouched.
- Error codes the UI maps today (`STATUS` in `server/utils/songs.ts`): `not_configured`, `misconfigured`, `quota`, `busy`, `crawl_failed`, `no_lyrics`, `lyrics_too_long`, `waking`, `invalid`.
- Boundaries: `server/utils/lyrics-crawler.ts` is the Apify boundary; `server/utils/cloudy-api.ts` is the Cloudy-API boundary (already calls `/api/lyrics/pptx` and `/api/lyrics/pptx/batch`). `server/utils/lyrics-parser.ts` parses the crawled HTML today.
- The Nuxt repository's `AGENTS.md` requires new work to be specified with its spec framework (`openspec/`) before implementation; the frontend cutover needs that spec change first.

## 3. Shared API contract (v1, implemented; frontend agreement pending)

**Route (implemented 2026-12-01, not deployed):** `POST /api/lyrics/extract` — `/extract` on the existing lyrics router (`src/cloudy_api/routers/lyrics.py`) under `API_PREFIX = "/api"` (`src/cloudy_api/main.py`). JSON request and response. It inherits the router's `X-API-Key` dependency (`401`, `detail.code = "unauthorized"`) and the shared body-size middleware (`413`, `request_too_large`). The existing routes `POST /api/lyrics/pptx` and `POST /api/lyrics/pptx/batch` are unchanged. The OpenAPI schema is served at `/openapi.json` and documented in Scalar at `/docs`; the deployed path is unverified.

```json
{"url":"https://www.letras.com/artist/song/"}
```

Success (`200`), synthetic content only:

```json
{
  "provider": "letras",
  "source_url": "https://www.letras.com/artist/song/",
  "title": "Example song",
  "artist": "Example artist",
  "lyrics": "First line\nSecond line\n\nThird line\nFourth line",
  "stanzas": [["First line", "Second line"], ["Third line", "Fourth line"]]
}
```

| Field | Type / invariant |
|---|---|
| `provider` | String; `letras` for initial implementation |
| `source_url` | HTTPS URL actually fetched after validated redirects (the final URL), never the request URL echoed back and never arbitrary canonical metadata. The consumer normalizes it with `parseLetrasUrl` and compares it with the requested canonical URL to detect a redirect to **another** song; the backend also performs that normalized comparison on every redirect and returns `song_not_found` (D08), so a successful response always carries the requested song. Compare normalized forms, not raw strings: `www.`, trailing slash and case differ legitimately |
| `title`, `artist` | Required keys, nullable strings; no invented metadata |
| `stanzas` | Non-empty array of non-empty arrays of non-empty strings; each string contains one lyric line |
| `lyrics` | Non-empty text, exactly `"\n\n".join("\n".join(s) for s in stanzas)` |

Return no raw HTML. Use Pydantic schemas and document response examples with synthetic content. Preserve accents, capitalization, punctuation, ordering and repetitions. No trailing blank stanza. Define maximum URL length and payload sizes consistent with repository policy (the consumer accepts URLs up to 2048 characters and lyrics up to 300 lines; the existing presentation parser also caps at 300 lines).

### Error contract (implemented; names provisional)

The service's existing envelope (verified) is `{"detail": {"code": "...", "message": "..."}}` with lowercase snake_case codes (`unauthorized`, `request_too_large`, `no_lyrics`, `lyrics_too_long`, `batch_too_large`, …). Proposed example: `{"detail":{"code":"lyrics_not_found","message":"Lyrics could not be extracted."}}`. Messages must not contain upstream HTML or infrastructure details. Frontend maps stable codes, not message text. Malformed request bodies keep FastAPI's standard `422` whose `detail` is a list, not this envelope (existing documented exception).

Implemented as listed (`ERRORS` in `src/cloudy_api/services/lyrics_extractor.py`); still **provisional** until the frontend agrees (R06). `lyrics_too_long` was added to the original table.

| HTTP | Code (provisional) | Condition |
|---|---|---|
| 422 | `invalid_url` | Invalid URL (schema-level failures keep FastAPI's standard 422) |
| 422 | `unsupported_provider` | Host not supported |
| 403 | `disallowed_destination` | Unsafe scheme, port, credentials or resolved destination |
| 404 | `song_not_found` | Upstream 404/410, or a redirect to anything other than the requested song (decided in the backend; the other page is not fetched) |
| 422 | `lyrics_not_found` | Missing or empty original lyrics container |
| 422 | `lyrics_too_long` | More than 300 lines (same name and limit as the presentation routes) |
| 502 | `upstream_access_denied` | Upstream 401/403/451. A challenge served with `200` has no lyrics container and surfaces as `lyrics_not_found` |
| 503 | `upstream_rate_limited` | Upstream 429; `Retry-After` passed on only as whole seconds, capped at 3600 |
| 504 | `upstream_timeout` | Deadline exceeded |
| 502 | `upstream_invalid_response` | Not HTML, oversized, unexpected status, redirect off the allowed destination, or more than 3 redirects |
| 502 | `upstream_unavailable` | Upstream network/5xx failure |
| 500 | `extraction_failed` | Unexpected internal failure |

Open for B03 (R06): the presentation routes use `no_lyrics` and `lyrics_too_long` (both `422`), and the consumer maps `no_lyrics` and `crawl_failed` today. The implementation uses the names in this table; the frontend must either map them or ask for a rename before cutover.

Existing authentication (`401 unauthorized`) and body-size limit (`413 request_too_large`) keep their status and envelope. No request-rate limiter was added (none exists in the service; the route is API-key protected and called server-to-server); fetch concurrency is capped instead (D10). Frontend must follow the implemented contract.

## 4. Technical design

Follow the current layout (verified): routers in `src/cloudy_api/routers/`, Pydantic models in `src/cloudy_api/schemas.py`, services in `src/cloudy_api/services/`, settings in `src/cloudy_api/config.py`, dependencies in `src/cloudy_api/deps.py`, OpenAPI error helpers in `src/cloudy_api/routers/responses.py`. Services are built in `create_app` and stored on `app.state`. Do not impose a new folder hierarchy.

- Fetch with an async HTTPX client. The current lifespan (`main.lifespan`) only checks dependencies and starts/stops the `JobManager`; **no HTTP client exists there**. Implemented with one client per request instead (D09), so the lifespan is unchanged. Set connect/read/pool and total deadlines, connection limits and bounded concurrency. Stream and cap decoded bytes (initial candidate 2 MiB, 20 seconds total; adjust on evidence). Validate HTML content type and decoding. Do not retry denial/challenge; only bounded transient retries if justified within deadline.
- Allow exact approved hosts (`letras.com`, `www.letras.com` as candidates), HTTPS only, port 443/default, no userinfo; reject unsafe URLs, private/loopback/link-local/reserved destinations including IPv6 and mapped addresses. DNS lookup precheck alone is insufficient: enforce destination policy at connection time via a vetted transport or enforced egress policy. Keep TLS verification enabled. Document proxy/environment behavior. Disable redirects initially or validate and cap every hop using the same policy. Fail closed if connection-time enforcement cannot be verified; do not expose an unsafe endpoint.
- Verify actual Letras HTML with approved live access. Historical fixture evidence only: the Nuxt parser (`server/utils/lyrics-parser.ts`) documents, from its recorded fixtures, a `<div class="lyric-original">` with one `<p>` per stanza and `<br>` between lines, the title in the only `<h1>`, the artist in the `<h2>` of `a.title-secondary`, and `<title>` shaped `TITLE - Artist - LETRAS.COM` as a fallback. That is not proof of the current live markup. Select original lyrics rather than translation or page wrapper; identify verified metadata sources.
- Do not reuse `parse_lyrics_html` (`src/cloudy_api/services/lyrics_parser.py`) as is: it serves the presentation routes, tries `.lyric-original`, `.cnt-letra`, `.lyric`, `[itemprop=text]` and then **falls back to the whole document's text**, reads only the title (first `<h1>`), and has no artist extraction. That fallback suits client-supplied fragments but would return page chrome for a fetched page. A generic whole-page text fallback is not acceptable for extraction; its presentation behavior must not change.
- Parse structural boundaries (`p`, `br` or verified equivalents); distinguish HTML formatting whitespace from real line breaks. Keep nested inline nodes in the same line. Remove only demonstrably unrelated nodes. Decode entities once, normalize NFC, non-breaking spaces and formatting whitespace without modifying meaningful characters. Preserve stanza order and repeated chorus. Fail explicitly on missing/empty lyrics or challenge pages.
- Follow existing auth (`require_api_key` on the lyrics router); cap request rates and scraping concurrency to protect YouTube operations. Avoid blocking event loop on expensive parsing; bound input and offload if profiling warrants it. Log provider, duration, status and stable error code without sensitive URLs or full lyrics. No cache required initially; if introduced, define TTL, permission, privacy and invalidation separately.

## 5. Implementation checklist

Checked tasks were verified on 2026-12-01 with the evidence in §6 and §9. Unchecked tasks carry a note on what is still missing. Use these IDs in session logs.

### Phase A — Discovery and feasibility

- [x] **B01 — Repository audit.** Locate entrypoint, routing, dependencies/lockfile, test fixtures, auth, logging, Railway config and existing YouTube tests. Record paths, commands, baseline test results, branch and constraints in §8. Dependency: none. **Done 2026-12-01:** paths and conventions in §8; baseline `bun run test` = 375 passed, 100% coverage at `8bd5d02`.
- [ ] **B02 — Provider feasibility.** Review provider policy/permissions; run limited direct HTTP checks against approved real song URLs locally and from a Railway staging/service network if authorized. Record status, MIME, response size, selector evidence and latency without storing full lyrics. Verify original vs translated blocks and stanza markup. If access is blocked, record it; no evasion. Dependency: B01. Gate: viable permitted retrieval or explicit blocker; deterministic implementation can continue but rollout cannot. **Not started:** no request has been sent to Letras.com from anywhere.
- [ ] **B03 — Contract and design.** Finalize route, schema, stable errors, security design, resource limits and dependencies. Share contract with frontend and record decisions. Dependency: B01, B02 findings as available. **Partial:** route, schema, errors, limits and security design are implemented and recorded (§3, §8). Not shared with or agreed by the frontend; R06 open.

### Phase B — Build

- [x] **B04 — Retrieval and security.** Implement validated provider resolution, safe transport, bounded streaming, deadlines, redirect policy, auth and concurrency/rate controls. Dependency: B03. Verify malicious URLs, DNS rebinding mitigation, redirect policy and resource caps. **Done 2026-12-01:** `services/safe_fetch.py` and the link policy in `services/letras.py`. No request-rate limiter by decision (D10).
- [x] **B05 — Provider parser.** Implement verified selectors and reliable metadata extraction; synthetic fixtures for original lyrics, translation, inline markup, repeated choruses, missing and malformed markup. Dependency: B03; mark live selector verification pending if B02 blocked. **Done 2026-12-01 against synthetic fixtures:** `services/letras.py`. Live selector verification pending (B02, R01).
- [x] **B06 — Normalizer.** Implement deterministic line/stanza cleanup and plain-text derivation; preserve linguistic content. Dependency: B03. **Done 2026-12-01:** `normalize_line` and `lyrics_text` in `services/letras.py`.
- [x] **B07 — API integration.** Wire service, typed router, error mapping, OpenAPI and existing auth/lifecycle. Dependency: B04–B06. Confirm no raw HTML response. **Done 2026-12-01:** `routers/lyrics.py`, `schemas.py`, `deps.py`, `main.py`, `config.py`.

### Phase C — Verification and release

- [x] **B08 — Unit tests.** Run parser, normalization, metadata, URL/provider and security tests in §6. Dependency: B04–B06. **Done 2026-12-01:** `tests/unit/test_letras.py`, `tests/unit/test_safe_fetch.py`.
- [x] **B09 — Integration/HTTP E2E.** Run real FastAPI request lifecycle against controlled upstream, contract and failure cases in §6. Dependency: B07. **Done 2026-12-01:** `tests/unit/test_routes_lyrics_extract.py` (in-process) plus a one-off run on a real uvicorn socket with a controlled upstream (§6).
- [x] **B10 — Regression and quality.** Run existing backend suite, YouTube regressions, lint/type checks/build/startup as supported; record baseline vs introduced failures. Dependency: B07. **Done 2026-12-01:** 602 passed, 100% coverage; startup smoke on a real server. The repository has no lint or type-check configuration; `ruff` reports nothing in the new or changed files.
- [ ] **B11 — Live smoke/Railway.** Execute authorized opt-in smoke suite with several permitted Letras song URLs from local and Railway runtime; verify content, performance and deployment compatibility. Dependency: B08–B10, permission and environment access. **Not started.**
- [ ] **B12 — Handoff and docs.** Update README/config/test instructions and the Scalar/OpenAPI docs (`API_DESCRIPTION` and `OPENAPI_TAGS` in `main.py`); publish actual OpenAPI snapshot, error matrix, test evidence and staging endpoint details (no secrets). `NUXT_INTEGRATION.md` is referenced by `README.md` and `AGENTS.md` but is missing from this repository (removed in commit `8bd5d02`); decide where the Nuxt-side contract lives rather than assuming that file. Notify frontend of readiness. Dependency: B07–B11; explicitly mark any blocked checks. **Partial:** `README.md`, `.env.example`, `AGENTS.md` and the Scalar/OpenAPI docs are updated. No staging details, no frontend notification, and the `NUXT_INTEGRATION.md` question is undecided.
- [ ] **B13 — Joint release verification.** Coordinate frontend real-browser full-stack test (F10/F11 in the companion plan, currently missing). Confirm lyrics flow has zero Apify requests and existing YouTube service remains functional. There is no Apify configuration in this repository to remove; Apify credentials and code live in the Nuxt app and are removed there, after authorized cutover and its own spec change. Dependency: frontend F10/F11 and B11. **Not started.**

## 6. Verification matrix

Use the established test tools: pytest with FastAPI `TestClient` and the fixtures in `tests/conftest.py` (`settings`, `app`, `client`, fakes); tests live in `tests/unit/`. HTTPX `MockTransport` needs no new dependency; `respx` is not installed. Keep standard CI offline and deterministic. A mock transport bypasses actual network policy; separately exercise the real transport or egress enforcement in a controlled test environment. Never use an unrestricted production endpoint as a test harness.

| Layer | Required scenarios | Evidence / status |
|---|---|---|
| Unit: URL/provider | Allowed host, invalid scheme/port, userinfo, deceptive host suffix, trailing dot/IDNA policy, malformed URL, private IPv4/IPv6, DNS changes, redirects | Pass — `test_letras.py` (link policy), `test_safe_fetch.py` (addresses, DNS change), `test_routes_lyrics_extract.py` (redirects) |
| Unit: parser | Original vs translated lyrics, paragraph and BR boundaries, CRLF/indentation, inline spans, entities, metadata present/missing, repeated chorus, missing/empty container, unrelated markup/challenge | Pass — `test_letras.py`, synthetic pages only |
| Unit: normalization | Spanish accents/NFC, nonbreaking spaces, blank lines, punctuation, repeated lines, text/stanza invariant | Pass — `test_letras.py` |
| Integration | Auth, valid response schema, invalid inputs, upstream 403/404/429/5xx, timeout, network failure, invalid MIME, byte cap, redirects, concurrency limit | Pass — `test_routes_lyrics_extract.py` (TestClient, `httpx.MockTransport` upstream, fake DNS) |
| HTTP E2E | Run actual ASGI server and issue HTTP request, controlled upstream fixture, full validation-to-JSON path; test-only injection cannot be enabled in production | Pass, one-off (not in the suite) — real uvicorn socket + curl; controlled upstream injected through the `LyricsExtractor` constructor, which no setting or request can reach |
| Security | Connection-time SSRF defense, no internal traffic via redirects or DNS change, no secrets or upstream HTML in error/logs | Pass offline — pinned-address policy in the suite; real TLS transport checked one-off against local servers (registry below). Not yet exercised from Railway (R04) |
| Regression | Existing suite and YouTube routes, application startup, lint/type checks where supported | Pass — full suite 602 passed (375 before), 100% coverage; server starts, `/healthz` and `/docs` answer 200 |
| Live local | Opt-in permitted URLs; verify expected lyrics container, metadata, stanza count, status, elapsed time | Pending |
| Live Railway | Same checks from deployed service network, record deployed revision; check resource impact during normal workloads | Pending |
| Joint browser | Frontend real browser → Nuxt → actual API → Letras.com; see companion F10 | Pending |

Use synthetic fixtures for normal tests; do not commit full real song lyrics. Live checks must be opt-in, bounded, low-volume, and respect permissions. Record sanitized evidence, not full lyric bodies. Do not conflate a mocked success with real provider connectivity. Do not disable tests, weaken assertions or silently skip failing checks.

### Commands and evidence registry

Actual commands (verified in `package.json` and `pyproject.toml`; `bun run test` executed 2026-12-01, see the registry below):

```bash
bun run test          # uv run pytest; fails below 90% branch coverage (fail_under = 90)
bun run dev           # uv run fastapi dev src/cloudy_api/main.py
bun run check:deps    # uv run python scripts/check_deps.py
```

The only registered pytest marker is `integration` ("real pytubefix/ffmpeg/network"); no test uses it today and `addopts` does not deselect it. A `live` marker does not exist: an opt-in live suite needs a marker registered in `pyproject.toml` (`--strict-markers` is on) and an explicit deselection by default. New code counts toward the 90% gate.

Example smoke request. The endpoint is implemented but **not deployed**, and a live request is gated on provider permission (B02). Authentication is required: supply the key from the environment and never write it into this document, shell history files or test artifacts. Substitute an authorized URL and inspect output without persisting lyrics:

```bash
curl --fail-with-body --max-time 30 \
  -H 'Content-Type: application/json' \
  -H "X-API-Key: $CLOUDY_API_KEY" \
  --data '{"url":"https://www.letras.com/artist/song/"}' \
  "$CLOUDY_API_BASE_URL/api/lyrics/extract"
```

| Check / command | Environment / revision | Result / evidence | Date |
|---|---|---|---|
| Baseline tests (`bun run test`) | Local Windows, Python 3.15.0rc2, `development` @ `8bd5d02`, before any change | 375 passed, 100% coverage | 2026-12-01 |
| Backend suite (`uv run pytest`) | Same, with the uncommitted implementation | 602 passed, 100% line and branch coverage (gate 90%) | 2026-12-01 |
| Startup smoke (`fastapi run`, curl) | Local, real uvicorn socket | `/healthz` 200, `/docs` 200, route in `/openapi.json`; no key → 401; rejected links → 422/403 with the envelope; malformed body → FastAPI 422 list. No request left the machine | 2026-12-01 |
| HTTP E2E with controlled upstream (one-off script, uvicorn + curl) | Local | 200 with lyrics after a `letras.com` → `www.letras.com/…/` redirect; redirect to another song → 404 `song_not_found`; upstream 429 → 503 with `Retry-After: 12`; upstream 404 → 404 | 2026-12-01 |
| Real-transport TLS check (one-off script, local TLS servers, self-signed certificates) | Local, httpx 0.28.1 | URL is an IP literal with `Host` and the `sni_hostname` extension: server saw SNI and Host `www.letras.com`; matching certificate accepted; certificate for another name refused (hostname mismatch); untrusted certificate refused with default verification | 2026-12-01 |
| Live provider | — | Not run | — |
| Railway smoke | — | Not run | — |

## 7. Release gates and rollback

- Backend can be shipped additively before frontend cutover, subject to deployment authorization and security/provider permission gates.
- Publish final OpenAPI contract and verified endpoint to frontend; keep error mapping synchronized.
- No production cutover until permitted live Letras retrieval succeeds from Railway and the actual browser workflow passes, including editing/persistence and regressions.
- Retain the previous release as the authorized rollback during validation: the endpoint is additive, so redeploying the prior backend revision removes it without affecting YouTube or presentation routes. The frontend rollback is the Nuxt app's own previous release (Apify path), which stops working when the credits expire; do not rely on it as a guaranteed rollback. No verified manual-entry fallback exists. Do not silently retry Apify or bypass provider restrictions.
- This repository has no Apify credentials or settings. Obsolete Apify configuration is removed in the Nuxt repository only after joint acceptance; never delete shared integration settings still in use (the Nuxt app still needs its Cloudy-API key and base URL). Monitor sanitized failure rates and latency after authorized release.

## 8. Persistent decisions and discovered context

| ID | Decision | State / rationale |
|---|---|---|
| D01 | Backend owns extraction; frontend consumes structured text | Proposed architecture agreed in planning |
| D02 | HTTPX + BeautifulSoup (`html.parser`), no browser | Implemented; provider access unverified |
| D03 | Plain text derived from stanzas | Implemented (`lyrics_text`); invariant tested |
| D04 | Provider allowlist, connection-time SSRF enforcement | Implemented: the service resolves the host, requires every address to be public, and connects to that address with SNI and certificate verification for the hostname. `trust_env=False`, so environment proxies are ignored. Verified offline; Railway check open (R04) |
| D05 | Deterministic CI; separate live checks | Suite is offline. No live suite or `live` marker exists yet |
| D06 | API route/error envelope | Implemented: `POST /api/lyrics/extract`, lowercase codes in the existing `detail.code` envelope, fixed messages. Names provisional until the frontend agrees (R06) |
| D07 | Extraction does not reuse the presentation parser's whole-document fallback | Implemented: separate `services/letras.py`, `.lyric-original` only; `lyrics_parser.py` untouched |
| D08 | `source_url` is the final fetched URL, and the backend itself compares normalized song identity on every redirect | Implemented: a redirect is followed only when it is the same song (`https://letras.com/<artist>/<song>` form equal); otherwise `song_not_found` without fetching. The Nuxt comparison keeps working unchanged |
| D09 | One HTTP client per request, not a shared client in the lifespan | Implemented: low volume, no lifecycle to manage, no reuse of a connection pinned to an old address. Revisit only if latency evidence asks for it |
| D10 | Concurrency cap instead of a request-rate limiter | Implemented: `LYRICS_EXTRACT_CONCURRENCY` (default 2); waiting counts against the single deadline `LYRICS_FETCH_TIMEOUT_SECONDS` (20 s). Page cap `LYRICS_FETCH_MAX_BYTES` (2 MiB, decompressed) |
| D11 | The fetch URL is rebuilt from validated parts | Implemented: host from the allowlist, two lowercased `[a-z0-9-]` segments, optional trailing slash; query and fragment dropped. Port 443 is accepted as the default |
| D12 | No retries; honest `User-Agent` (`cloudy-api/0.2 (lyrics)`) | Implemented. Denials and challenges are reported, never worked around |
| D13 | Parsing runs in a worker thread | Implemented (`asyncio.to_thread`) so a large page does not block job polling |

Verified by reading source on 2026-12-01 unless marked otherwise; do not invent values:

| Context item | Current value |
|---|---|
| Repository root / branch / last verified commit | `cloudy-api`, branch `development`, HEAD `8bd5d02`; the implementation and both plan documents are uncommitted |
| Python version / dependency manager | Python `>=3.15` (`pyproject.toml`), uv with `uv.lock`; scripts run through bun (`package.json`). `httpx>=0.28.1` and `beautifulsoup4>=4.15.0` are already dependencies |
| API entrypoint / route prefix | `cloudy_api.main:app` (`create_app`); `API_PREFIX = "/api"`, unversioned; `/healthz`, `/docs` (Scalar) and `/openapi.json` at the root |
| Lyrics routes | `POST /api/lyrics/extract` (implemented 2026-12-01, not deployed), `POST /api/lyrics/pptx`, `POST /api/lyrics/pptx/batch`, all in `src/cloudy_api/routers/lyrics.py` |
| Auth / error envelope | `X-API-Key` via `require_api_key` (`src/cloudy_api/security.py`), router-level dependency; `401` with `detail.code = "unauthorized"` and `WWW-Authenticate: APIKey`. Envelope `{"detail": {"code", "message"}}`; FastAPI's standard list-shaped `422` for malformed bodies |
| Shared middleware / HTTP lifecycle | `BodySizeLimitMiddleware` (`src/cloudy_api/middleware.py`): `413 request_too_large` above `MAX_REQUEST_BYTES` (default 4 MiB). CORS allows `GET` only (the Nuxt server calls server-to-server). Lifespan starts/stops `JobManager`; no shared HTTP client exists |
| Existing parser | `src/cloudy_api/services/lyrics_parser.py`: for supplied HTML/plain text, whole-document fallback, title only, 300-line cap. Unchanged; extraction imports only its constants (`MAX_LINES`, `MAX_TITLE_CHARS`, `Stanza`) |
| Extraction modules | `services/letras.py` (links, page parser, normalization), `services/safe_fetch.py` (pinned, capped fetch), `services/lyrics_extractor.py` (orchestration, `ERRORS`); built in `create_app` as `app.state.extractor`, injected with `ExtractorDep` |
| Actual parser selectors / metadata source | Implemented from historical fixture evidence only: lyrics `.lyric-original`; title first `<h1>`; artist `.title-secondary`; both fall back to a `<title>` ending in `LETRAS.COM`. **Unverified against live Letras** |
| Test commands / fixture locations | `bun run test` → `uv run pytest`, branch coverage gate 90%; tests in `tests/unit/`, fixtures in `tests/conftest.py`. Extraction fixtures are synthetic pages inside the test modules |
| Railway staging/service configuration | `railway.json`: Dockerfile build, health check `/healthz`, one worker (`Dockerfile` CMD). Staging environment, egress policy and access: unverified |
| Consumer | `../skykids-produccion-app` (Nuxt), `development` @ `f880468`; behaviors in §2 |
| Frontend contract handoff location / revision | Pending. Companion plan `cloudy-lyrics-implementation-plan.md` not found; `NUXT_INTEGRATION.md` missing from this repository though still referenced by `README.md` and `AGENTS.md` |
| Provider permission / live accessibility | Unverified |

### Open blockers and risks

| ID | Item | Status / next action |
|---|---|---|
| R01 | Current Letras.com DOM and permission | Open — B02 |
| R02 | Railway IP accessibility | Open — B02/B11 |
| R03 | Existing API conventions and dependencies | Closed 2026-12-01 (B01) |
| R04 | Connection-time SSRF enforcement | Implemented and verified offline (D04, §6). Still to confirm from the Railway runtime during B11: outbound DNS and TLS behave the same there, and no platform proxy is in the path. Release blocker until then |
| R05 | Cross-repo contract synchronization | Open — B03/B12. Companion plan and `NUXT_INTEGRATION.md` are missing; the Nuxt cutover needs a spec change in that repository first |
| R06 | Error-code naming versus codes the consumer already maps (`no_lyrics`, `crawl_failed`, `lyrics_too_long`) | Open — B03 |

## 9. Session handoff log (append newest entry at top)

### 2026-12-01 — Offline implementation (B01, B04–B10)

- Branch / commit / working tree: `development` @ `8bd5d02`; everything below is **uncommitted**. Nothing pushed or deployed.
- Completed and verified: B01, B04, B05, B06, B07, B08, B09, B10 (evidence in §6). Partial: B03, B12. Not started: B02, B11, B13.
- New files: `src/cloudy_api/services/letras.py`, `safe_fetch.py`, `lyrics_extractor.py`; `tests/unit/test_letras.py`, `test_safe_fetch.py`, `test_routes_lyrics_extract.py`.
- Changed files: `src/cloudy_api/schemas.py` (`LyricsExtractRequest`, `ExtractedLyrics`), `config.py` (three settings), `deps.py` (`ExtractorDep`), `routers/lyrics.py` (`POST /extract`), `main.py` (wiring, Scalar description and tag), `tests/unit/test_app.py` (route and operation-id lists), `README.md`, `.env.example`, `AGENTS.md`, this plan. `lyrics_parser.py` and the presentation routes are untouched.
- Commands actually executed: `bun run test` before (375 passed) and `uv run pytest` after (602 passed, 100% coverage); `uvx ruff check` (nothing in new or changed files; the repository has pre-existing findings in other files); `fastapi run` + curl startup smoke; one-off uvicorn + curl E2E with a controlled upstream; one-off real-TLS check of address pinning. The one-off scripts were not added to the repository.
- Live checks: **none.** No request was sent to Letras.com or to any deployed service.
- Decisions: D09–D13 added; D02–D08 updated. Contract changes versus the earlier proposal: `lyrics_too_long` (422) added; redirect-to-another-song is decided by the backend (`song_not_found`) and the other page is never fetched.
- Open risks: R01 (live markup and permission), R02 (Railway reachability), R04 (confirm from Railway), R05 (no companion plan, `NUXT_INTEGRATION.md` missing), R06 (code names versus what the frontend maps).
- Next action: B02 once permission is confirmed: a few permitted song URLs, locally then from Railway; record status, MIME, size, latency and whether `.lyric-original`, `<h1>` and `.title-secondary` still hold, without storing lyrics. Then agree the contract with the frontend (B03, R06) through a spec change in the Nuxt repository.

### 2026-12-01 — Document-only audit against both repositories

- Branch / commit / working tree: `cloudy-api` `development` @ `8bd5d02`; this plan and `LETRAS_EXTRACTION_PLAN.md` untracked, nothing else modified. Nothing committed.
- Goal: align this plan with the actual service and the Cloudy Canciones consumer. No task ID completed; B01 stays unchecked (no baseline or other audit evidence).
- Done: replaced generic discovery statements with facts read from `src/cloudy_api/main.py`, `routers/lyrics.py`, `routers/responses.py`, `security.py`, `middleware.py`, `config.py`, `services/lyrics_parser.py`, `pyproject.toml`, `package.json`, `railway.json`, `Dockerfile`, and from the Nuxt checkout `shared/validation/songs.ts`, `server/api/songs/fetch.post.ts`, `server/utils/songs.ts`, `server/utils/lyrics-crawler.ts`, `server/utils/lyrics-parser.ts`, `server/utils/cloudy-api.ts`. Route corrected to the proposed `/api/lyrics/extract`; error codes made lowercase and provisional; commands and smoke example corrected; backend Apify-setting and manual-entry rollback claims removed.
- Changed files: this plan only. No source, test, configuration or companion-repository change.
- Commands actually executed: read-only inspection (`git status`, `git log`, `ls`, `cat`, `grep`, `find`) in both checkouts. **No tests, no dev server, no HTTP request to Letras.com, Railway or any deployed endpoint.**
- Still unverified: baseline test result, current Letras markup and selectors, provider permission, Railway access and egress, connection-time SSRF enforcement, deployed endpoint behavior.
- Missing documents: companion plan `cloudy-lyrics-implementation-plan.md` (not in the Nuxt checkout) and `NUXT_INTEGRATION.md` (not in this repository). Neither was created.
- Next action: B01 — run `bun run test` for the baseline and record it in §6; then B02 feasibility with permitted URLs, and B03 to settle error-code naming (R06) and who performs the final-URL comparison (D08).

### 2026-11-30 — Plan initialized

- Status: Not started. No repository access, code modifications, deployments or test executions have been performed in the planning session.
- Completed: planning document only; no implementation task checked off.
- Changed files: this plan only (not yet installed in repository).
- Commands/results: none against target repository.
- Next action: B01 — inspect repository and record baseline, then B02 feasibility checks.
- Blockers: repository conventions, current Letras markup, access permissions, Railway connectivity and SSRF implementation unverified.

### Session entry template (copy for each new session)

```text
Date / session:
Branch / commit / working-tree state:
Goal and task IDs:
Completed and verified (evidence):
Partial work and changed paths:
Commands actually executed / pass-fail-skip counts:
Live checks / environment / deployed revision:
Decisions and contract changes (notify companion if needed):
Open defects / blockers / risks:
Next concrete action and dependencies:
```

## 10. Definition of done

B01–B13 complete with evidence; safe and permitted live retrieval; stable documented API; deterministic unit/integration/HTTP E2E suite passes; Railway smoke and real frontend full-stack browser pass; existing YouTube functionality preserved; no Apify dependency for lyrics; obsolete config removed only when safe; plan and handoff current. Any unexecuted release-gate test means implementation is not yet verified for production cutover.
