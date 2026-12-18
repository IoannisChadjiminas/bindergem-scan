# BinderGem Scan

Visual identification experiment for **English Pokémon cards**. The browser UI captures or uploads a photograph; FastAPI runs DINOv2 Small (ONNX) retrieval with optional RapidOCR reranking. Each scan keeps the upload, the image used for retrieval, and the ranking result under `datasets/review/` so failures can be inspected. Model weights are used as published — nothing is trained here.

## Local Docker

```bash
cp .env.example .env
docker compose up --build -d
```

Open [http://localhost:8080](http://localhost:8080).

Catalogue download, embeddings, and extra-card import are **not** part of this app. They live in `catalogue/` and run separately (`compose.catalogue.yaml`), once per new set. See `catalogue/README.md`.

Later starts: `docker compose up -d`. `docker compose down` keeps catalogue and vector volumes.

## Layout

| Path | Role |
|---|---|
| `app/`, `components/` | Next.js App Router UI (static export) |
| `api/app/` | FastAPI recognition API |
| `catalogue/` | One-off set download, vectors, TCGdex URLs, extra photos, offload |
| `api/eval/` | Accuracy harness and optional Tesseract comparison |
| `datasets/review/` | Saved scan photos, sidecars, and `SUMMARY.md` for failure review |
| `docker/` | API and web images, Caddyfiles |
| `extension/` | Chrome helper: reads Cardmarket listings into the local API |

Runtime containers do not include Node.js, PyTorch, or PaddlePaddle. Those are only in the catalogue builder image.

## API

- `POST /api/v1/images/prepare` — JPEG preview for HEIC and other uploads the browser cannot show
- `POST /api/v1/scans` — recognize a card
- `GET /api/v1/cards?q=` — catalogue search
- `GET /api/v1/sets/{language}/{set_id}/checklist` — masterset checklist (see `docs/masterset-audit-20261207.md`)
- `POST /api/v1/scans/{id}/feedback` — confirm, correct, or reject
- `GET /api/v1/session/results` — anonymous session results
- `GET /api/v1/health` — catalogue and model readiness

`HEALTH_VECTOR_COVERAGE=true` adds `coverage.with_images` and
`coverage.vectors` to health responses. The existing `coverage.indexed` field
counts catalogue rows with images and is retained for compatibility. `vectors`
is the loaded recognition snapshot's vector count, or `null` when no snapshot
is loaded. The switch defaults to false in every deployment profile.
- `GET /api/v1/review` — saved scan photos and rankings (`needs_attention`, `status`, `limit`, `offset`)
- `GET /api/v1/review/summary` — markdown failure list
- `GET /api/v1/review/cases/{id}` — one scan sidecar
- `GET /api/v1/review/images/{id}.query.jpg` — image the model scored
- `GET /api/v1/review/labels` — confirmed/rejected eval labels
- `POST /api/v1/cardmarket/jobs` — queue a product page for the PC Chrome helper
- `GET /api/v1/cardmarket/prices?url=` — stored listings plus helper/job status
- `POST /api/v1/cardmarket/helper/claim` — helper claims or recovers one job
- `POST /api/v1/cardmarket/helper/renew` — extend the active claim
- `POST /api/v1/cardmarket/helper/complete` — save a sample of listings (idempotent by submission id)
- `POST /api/v1/cardmarket/helper/fail` — retry with backoff or fail the job
- `POST /api/v1/cardmarket/helper/release` — return a claim without burning an attempt
- `POST /api/v1/cardmarket/helper/status` — helper heartbeat and queue counts

Helper write routes require `Authorization: Bearer <token>` from `python -m app.helper_credential`. Review routes accept the same helper token, or `REVIEW_TOKEN` (`Authorization: Bearer` or `X-Review-Token`). Frontend types live in `lib/api-types.ts`. The PC Chrome helper lives in `extension/` (`extension/README.md`). A confident match or confirmation queues the product; the helper reads listings in one background tab.

PC extension and CDP helper price reads are temporarily disabled by default
(`CARDMARKET_HELPER_ENABLED=false`). The API advertises them as unavailable,
does not hand them jobs, and rejects renewals and price submissions. Stored
prices, phone reads, and the separately configured paid scraper remain available.
To restore PC reads, set `CARDMARKET_HELPER_ENABLED=true` in the API environment
and restart/redeploy the API. No Flutter rebuild is needed.

Phone WebViews default to on (`CARDMARKET_WEBVIEW_ENABLED=true`). To test the paid
scraper directly, set `CARDMARKET_WEBVIEW_ENABLED=false`, keep
`CARDMARKET_HELPER_ENABLED=false`, and configure `SCRAPER_ENABLED=true` with the
scraper credentials. Restart/redeploy the API. The updated Flutter app waits for
this policy before opening a WebView and requests paid reads only for stale cards.
Disabling WebViews removes the phone-challenge prerequisite; session validation,
rate limits, cooldowns, scraper health, and spend caps still apply. Set it back to
`true` to restore the WebView-first flow.

## Prices that need no browser

Every scan candidate carries the best price already on file, each tagged with
`source` (`live`, `cardmarket_file`, `tcgdex`, `tcgplayer`), `as_of` and `stale`.
Order: a listing sample inside the fresh window, then Cardmarket's public nightly
price file (`PRICE_GUIDE_URL`, imported into `cardmarket_guide`), then TCGdex
pricing (`tcgdex_prices`, refreshed for cards the file misses, `TCGDEX_PRICES_BATCH`
per night), then an older listing sample. A pass runs at start-up and shortly after
00:00 UTC. `PRICE_GUIDE_ENABLED=false` and `TCGDEX_PRICES_ENABLED=false` switch the
jobs off. A failed download keeps the previous data.

How long a listing sample stays fresh depends on the card's Cardmarket trend
(`CARDMARKET_FRESH_TIERS`, default `2:518400,20:172800,*:86400`: under EUR 2 six
days, under 20 two days, above that a day). A card with no known trend keeps
`CARDMARKET_PRICE_FRESH_MINUTES` (default 360: the card page asks the phone to
read again after six hours). `CARDMARKET_FRESH_BY_VALUE=false` turns the tiers
off. The price endpoint reports the window as `fresh_for_s`. A paid read queued
from a scan follows the same tiers; `SCAN_PRICE_SERVER_READ_MIN_TREND` is a flat
floor in EUR and is off at 0.

A listing read is a card's value for `CARDMARKET_LISTING_MAX_AGE_DAYS` (default
7, sent to the app as `listing_max_age_s` in `/config`). After that the app shows
the price file's trend.

The nightly job reads each held card on its value tier (`DAILY_TIERS`, default
`2:6,20:2,*:1`: trend under EUR 2 every 6 days, under 20 every 2 days, above
that or unknown every night). A raw copy's condition listing worse than Near
Mint waits one tier longer and is skipped for a card whose trend is under
`CONDITION_READ_MIN_TREND` (2); unknown trends and 1st edition keys are kept.
A key not yet due is read early when its price file trend moved at least
`DAILY_MOVE_PCT` (10) and `DAILY_MOVE_FLOOR_EUR` (0.50) from the trend on its
last read, or during a spike: yesterday's average at least `DAILY_SPIKE_RATIO`
(1.5) times the 7-day average and `DAILY_SPIKE_FLOOR_EUR` (1) higher. A spike
is an episode per product and finish (`price_spike_episodes`); any accepted
read of a key after it began consumes it for that key, so it is read once until
the spike clears and a new one starts. Early reads use at most
`DAILY_EARLY_SHARE_PCT` (30) of the night's pages after the interactive
reserve, NM key first; while a key is moving its snapshot's `fresh_for_s` is
`MOVING_FRESH_S` (6 hours). Order: cards about to pass the listing age limit,
then early reads, then dearer cards, then the rest, shuffled within each group. Gaps are `DAILY_GAP_MIN_S` (5) to
`DAILY_GAP_MAX_S` with `DAILY_GAP_JITTER` (30%) of random spread, and shrink
toward the minimum when the night would not finish by `DAILY_DEADLINE_UTC`.
`DAILY_BROWSERS` (1) sets how many held browsers read at once, each on its own
scraper lane and exit IP; one lane always stays free for people, and the
workers share one queue so no product is read twice. Holdings of an install
that has not synced in `DAILY_INSTALL_MAX_AGE_DAYS` (30; 0 keeps all) are
skipped once `docs/sql/portfolio-synced-at.sql` has been applied to the
portfolio database; until then every holding is read.
The phone can log `price.first_shown` (`elapsed_ms`, `price_source`, `stored`,
`guessed`) through `/diagnostics`.

Regenerate the OpenAPI document with:

```bash
PYTHONPATH=api python -c "from app.main import app; import json; print(json.dumps(app.openapi(), indent=2))"
```

## Dokploy public URL

For the shared production PokeSingle host, use the dedicated configuration and
move procedure in [docs/production-single-server.md](docs/production-single-server.md).
The existing staging procedure below continues to use `compose.dokploy.yaml`.

For staging, use `compose.dokploy.yaml` only. Do not deploy `compose.override.yaml` or `compose.prod.yaml` through Dokploy. Attach the domain to service `web`, port `80`. Fill the catalogue volume from a local builder run (`./scripts/offload-local.sh`); see `catalogue/README.md`.

`npm run dev` only serves the UI on [http://localhost:3000](http://localhost:3000). It does not start FastAPI. Without the API you will see **Recognition API is not running**.

Use Docker for the full stack (`http://localhost:8080`), or run the API yourself and point the UI at it:

```bash
npm install
NEXT_PUBLIC_API_BASE=http://localhost:8000 npm run dev
```

The production path is the static export behind Caddy, which proxies `/api/v1` to FastAPI. Interactive camera and crop UI are Client Components; the page shell is a Server Component.

## Phone camera testing

Browsers require a secure context for `getUserMedia`. `localhost` works on the computer. A plain `http://LAN-IP` URL from a phone does not.

Local Compose publishes HTTPS on port `8443` with Caddy’s internal CA (`docker/Caddyfile.local`). On the phone, install and trust that certificate, then open `https://<computer-lan-ip>:8443`.

## Production

```bash
docker compose -f compose.yaml -f compose.prod.yaml up -d
```

Set `PUBLIC_HOST` to the public hostname. Caddy terminates HTTPS. The API is not published directly. Target runtime is one FastAPI worker on a 2 GiB Droplet; scans are serialized (one active, two waiting, then `503`).

## Evaluation

Python unit tests (no models required):

```bash
pip install -r api/requirements.txt -r api/requirements-dev.txt
pytest -c api/pytest.ini
```

Labeled development photographs go in `datasets/` as `images/` plus `labels.jsonl`. Live scans also write `datasets/review/` (`SUMMARY.md`, query JPEGs, and confirmed `labels.jsonl`). After artifacts exist:

```bash
PYTHONPATH=api python -m eval.harness --dataset datasets/review --preprocess pad --out eval-pad.json
```

Tesseract is only for a 50-image development comparison (`python -m eval.tesseract_compare`). Production OCR is RapidOCR.

The scanner returns the most likely card as `matched`, or `no_match` when visual score or the gap to the next card is too small.
