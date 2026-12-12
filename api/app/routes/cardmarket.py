from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import parse_qsl, urlparse

log = logging.getLogger("cardmarket.prices")

from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.cardmarket import (
    MappingError,
    import_expansion_products,
    is_job_url,
    is_verified_singles_url,
    list_expansion_crawls,
    list_unmatched_products,
    map_card_product,
    mark_expansion_complete,
    normalize_product_url,
    remember_listing_product,
    store_unmatched_product_image,
)
from app.cardmarket_events import notify_product, wait_for_product
from app.cardmarket_daily import replace_portfolio
from app.cardmarket_html import parse_cardmarket_html
from app.cardmarket import sample_key, snapshot_record
from app.price_sources import fresh_window
from app.cardmarket_budget import (
    begin_phone_scraper_fallback,
    has_recent_challenge,
    phone_scraper_fallback_active,
    record_escalation,
    record_phone_challenge,
    scraper_block_reason,
    url_on_cooldown,
)
from app.session import client_ip, existing_session, get_or_create_session
from app.config import get_settings
from app.subscription_client import SubscriptionClient, SubscriptionUnavailable
from app.live_permit import require_live_permit
from app.paid_refresh_requests import PriceRequestConflict, attach as attach_paid_request, register as register_paid_request
from app.cardmarket_queue import (
    AuthError,
    QueueError,
    authenticate_helper,
    claim_job,
    complete_job,
    enqueue_job,
    event_should_stop,
    _age_seconds,
    prices_payload,
    queue_counts,
    remember_phone_offers,
    recover_job,
    release_job,
    renew_claim,
    retry_or_fail_job,
    update_helper_status,
)

router = APIRouter()


@router.get("/cardmarket/listing-images/{product_id}.jpg")
def listing_image(product_id: str, request: Request) -> FileResponse:
    """Cardmarket product photo saved for a variant. The image host blocks other sites."""
    if not product_id.isdigit() or len(product_id) > 12:
        raise HTTPException(status_code=404, detail="Listing image not found")
    root = (Path(request.app.state.settings.data_dir) / "listing-images").resolve()
    path = (root / f"{product_id}.jpg").resolve()
    if path.parent != root:
        raise HTTPException(status_code=404, detail="Listing image not found")
    if not path.is_file():
        # A reverse pattern's photo is saved the first time it is asked for.
        from app.pattern_products import fetch_image, image_source

        source = image_source(request.app.state.dbs.catalog, int(product_id))
        if not source or not fetch_image(source, path):
            raise HTTPException(status_code=404, detail="Listing image not found")
    return FileResponse(path, media_type="image/jpeg")


class JobRequest(BaseModel):
    url: str
    card_id: str | None = None
    filters: dict[str, str] = Field(default_factory=dict)


class JobResponse(BaseModel):
    id: str
    url: str
    card_id: str = ""
    claim_token: str | None = None
    claim_expires_at: str | None = None
    filters: dict[str, str] = Field(default_factory=dict)
    product_identity: str | None = None
    attempts: int = 0
    status: str | None = None


class PriceItem(BaseModel):
    label: str
    amount: float
    currency: str = "EUR"


class CompleteRequest(BaseModel):
    job_id: str
    claim_token: str
    submission_id: str
    url: str
    prices: list[PriceItem] = Field(default_factory=list)
    empty: bool = False
    observed_at: str | None = None
    parser_version: str | None = None
    sampled_offer_count: int | None = None


class ClaimRequest(BaseModel):
    job_id: str | None = None
    claim_token: str | None = None


class MapRequest(BaseModel):
    url: str
    card_id: str
    cardmarket_id: int | None = None


class UnmatchedImageRequest(BaseModel):
    url: str
    name: str = ""
    image_url: str
    image_base64: str = ""
    mime: str = "image/jpeg"


class ExpansionProduct(BaseModel):
    url: str
    name: str = ""


class ExpansionImportRequest(BaseModel):
    page_url: str = ""
    products: list[ExpansionProduct] = Field(default_factory=list)
    source: str = "page"
    complete: bool = False
    replace: bool = False
    expansion_id: str = ""
    expansion: str = ""


class ClaimActionRequest(BaseModel):
    job_id: str
    claim_token: str


class ReleaseRequest(ClaimActionRequest):
    reason: str | None = None


class FailRequest(ReleaseRequest):
    reason: str
    terminal: bool = False


class HelperStatusRequest(BaseModel):
    ready: bool | None = None
    paused: bool | None = None
    attention: str | None = None
    current_job_id: str | None = None
    current_card: str | None = None
    success: bool | None = None
    failure_reason: str | None = None


class ParseOffer(BaseModel):
    price: str
    condition: str = ""
    language: str = ""
    variant: str = ""
    sales: str = ""
    seller: str = ""
    country: str = ""
    # The signed-in buyer whose page this is cannot buy from this seller
    # (no delivery to their country, or a blacklist). Told to that phone
    # only: the read kept for other collectors leaves it out.
    undeliverable: bool = False


class ChartPoint(BaseModel):
    date: str
    price: float


class ParseRequest(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    # About 300 listings when a signed-in phone loaded more of them.
    html: str = Field(min_length=1, max_length=4_000_000)
    # A collector's "Check live offers" read: spends a live-check permit once
    # the gate is ready. Background and scan-time parses leave it False.
    live: bool = False


class ParseResponse(BaseModel):
    url: str
    blocked: bool = False
    empty: bool = False
    pending: bool = False
    rows: list[ParseOffer] = Field(default_factory=list)
    header: dict[str, float | int] = Field(default_factory=dict)
    chart: list[ChartPoint] = Field(default_factory=list)
    title: str = ""
    parser: str = ""


class BatchPriceRequest(BaseModel):
    urls: list[str] = Field(default_factory=list, max_length=100)


class PriceResponse(BaseModel):
    webview_enabled: bool = True
    url: str | None = None
    prices: list[PriceItem] = Field(default_factory=list)
    status: str | None = None
    helper_online: bool = False
    helper_ready: bool = False
    helper_paused: bool = False
    helper_attention: str | None = None
    cdp_online: bool = False
    cdp_ready: bool = False
    observed_at: str | None = None
    sampled_offer_count: int | None = None
    freshness: str | None = None
    # How long a listing sample for this product counts as fresh, in seconds.
    fresh_for_s: int | None = None
    # The price file's Cardmarket trend for this product, for when no listing read counts.
    guide_trend: float | None = None
    guide_trend_at: str | None = None
    # "cardmarket_file", or "cardmarket_file_avg7" when the 7-day average
    # stands in for a trend Cardmarket published broken.
    guide_trend_source: str | None = None
    unlisted: bool = False
    scraper_ready: bool = False
    challenge_fallback_minutes: int = 10
    deadline_at: str | None = None
    queue_position: int | None = None
    queued: int | None = None
    pending: int | None = None
    claimed: int | None = None
    helper_id: str | None = None
    idempotent: bool | None = None


class BatchPriceResponse(BaseModel):
    webview_enabled: bool = True
    helper_online: bool = False
    helper_ready: bool = False
    helper_paused: bool = False
    scraper_ready: bool = False
    items: list[PriceResponse] = Field(default_factory=list)


class EscalationRequest(BaseModel):
    url: str


def _bearer_token(authorization: str | None) -> str | None:
    raw = (authorization or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return None


def _helper(conn, authorization: str | None) -> dict[str, str]:
    try:
        return authenticate_helper(conn, _bearer_token(authorization))
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _raise_queue(exc: QueueError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _job_response(job: dict[str, Any]) -> JobResponse:
    return JobResponse(
        id=str(job["id"]),
        url=str(job["url"]),
        card_id=str(job.get("card_id") or ""),
        claim_token=job.get("claim_token"),
        claim_expires_at=job.get("claim_expires_at"),
        filters=job.get("filters") or {},
        product_identity=job.get("product_identity"),
        attempts=int(job.get("attempts") or 0),
        status=job.get("status"),
    )


def _price_response(payload: dict[str, Any]) -> PriceResponse:
    prices = [PriceItem.model_validate(item) for item in payload.get("prices") or []]
    return PriceResponse(
        webview_enabled=payload.get("webview_enabled", get_settings().cardmarket_webview_enabled),
        url=payload.get("url"),
        prices=prices,
        status=payload.get("status"),
        helper_online=bool(payload.get("helper_online")),
        helper_ready=bool(payload.get("helper_ready")),
        helper_paused=bool(payload.get("helper_paused")),
        helper_attention=payload.get("helper_attention"),
        cdp_online=bool(payload.get("cdp_online")),
        cdp_ready=bool(payload.get("cdp_ready")),
        observed_at=payload.get("observed_at"),
        unlisted=bool(payload.get("unlisted")),
        scraper_ready=bool(payload.get("scraper_ready")),
        challenge_fallback_minutes=int(
            payload.get("challenge_fallback_minutes")
            or get_settings().cardmarket_challenge_fallback_minutes
        ),
        sampled_offer_count=payload.get("sampled_offer_count"),
        freshness=payload.get("freshness"),
        fresh_for_s=payload.get("fresh_for_s"),
        guide_trend=payload.get("guide_trend"),
        guide_trend_at=payload.get("guide_trend_at"),
        guide_trend_source=payload.get("guide_trend_source"),
        deadline_at=payload.get("deadline_at"),
        queue_position=payload.get("queue_position"),
        queued=payload.get("queued"),
        pending=payload.get("pending"),
        claimed=payload.get("claimed"),
        helper_id=payload.get("helper_id"),
        idempotent=payload.get("idempotent"),
    )


@router.post("/cardmarket/jobs", response_model=JobResponse)
def create_job(payload: JobRequest, request: Request) -> JobResponse:
    url = normalize_product_url(payload.url)
    if not is_job_url(url):
        raise HTTPException(status_code=400, detail="Need a Cardmarket product URL")
    try:
        job_id = enqueue_job(
            request.app.state.dbs.catalog,
            payload.url,
            payload.card_id,
            payload.filters or None,
        )
    except QueueError as exc:
        _raise_queue(exc)
    job = {
        "id": job_id,
        "url": url,
        "card_id": payload.card_id or "",
        "filters": payload.filters or {},
        "status": "pending",
    }
    return _job_response(job)


@router.post("/cardmarket/helper/claim", response_model=None)
def helper_claim(
    request: Request,
    payload: ClaimRequest | None = None,
    authorization: str | None = Header(default=None),
):
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    body = payload or ClaimRequest()
    try:
        job = claim_job(catalog, helper["helper_id"])
        if job is None:
            job = recover_job(catalog, helper["helper_id"], body.job_id, body.claim_token)
    except QueueError as exc:
        _raise_queue(exc)
    if job is None:
        counts = queue_counts(catalog)
        return _price_response({"status": "idle", **counts})
    return _job_response(job)


@router.post("/cardmarket/helper/map")
def helper_map(
    payload: MapRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    catalog = request.app.state.dbs.catalog
    _helper(catalog, authorization)
    try:
        mapped = map_card_product(
            catalog,
            request.app.state.settings.data_dir,
            payload.card_id,
            payload.url,
            payload.cardmarket_id,
        )
    except MappingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    notify_product(mapped.get("url"))
    return mapped


@router.post("/cardmarket/helper/unmatched-image")
def helper_unmatched_image(
    payload: UnmatchedImageRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    catalog = request.app.state.dbs.catalog
    _helper(catalog, authorization)
    try:
        result = store_unmatched_product_image(
            catalog,
            request.app.state.settings.data_dir,
            url=payload.url,
            image_url=payload.image_url,
            name=payload.name,
        )
    except MappingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return result


@router.get("/cardmarket/helper/unmatched-products")
def helper_unmatched_products(
    request: Request,
    authorization: str | None = Header(default=None),
    after: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    catalog = request.app.state.dbs.catalog
    _helper(catalog, authorization)
    return list_unmatched_products(catalog, after=after, limit=limit)


@router.get("/cardmarket/helper/expansion-crawls")
def helper_expansion_crawls(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    catalog = request.app.state.dbs.catalog
    _helper(catalog, authorization)
    return {"expansions": list_expansion_crawls(catalog)}


@router.post("/cardmarket/helper/expansion-import")
def helper_expansion_import(
    payload: ExpansionImportRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    catalog = request.app.state.dbs.catalog
    _helper(catalog, authorization)
    if payload.complete and not payload.products:
        return mark_expansion_complete(
            catalog,
            expansion=payload.expansion,
            expansion_id=payload.expansion_id,
            page_url=payload.page_url,
        )
    source = payload.source if payload.source in {"page", "crawl"} else "page"
    result = import_expansion_products(
        catalog,
        request.app.state.settings.data_dir,
        page_url=payload.page_url,
        products=[item.model_dump() for item in payload.products],
        source=source,
        replace=payload.replace,
    )
    if payload.complete:
        mark_expansion_complete(
            catalog,
            expansion=payload.expansion or str(result.get("expansion") or ""),
            expansion_id=payload.expansion_id,
            page_url=payload.page_url,
        )
        result["complete"] = True
    for item in result.get("links") or []:
        notify_product(item.get("url"))
    return result


@router.post("/cardmarket/helper/renew", response_model=JobResponse)
def helper_renew(
    payload: ClaimActionRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JobResponse:
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    if not get_settings().cardmarket_helper_enabled:
        raise HTTPException(status_code=503, detail="PC price helper is disabled")
    try:
        job = renew_claim(catalog, helper["helper_id"], payload.job_id, payload.claim_token)
    except QueueError as exc:
        _raise_queue(exc)
    return _job_response(job)


@router.post("/cardmarket/helper/complete", response_model=PriceResponse)
def helper_complete(
    payload: CompleteRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> PriceResponse:
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    if not get_settings().cardmarket_helper_enabled:
        raise HTTPException(status_code=503, detail="PC price helper is disabled")
    prices = [item.model_dump() for item in payload.prices[:8]]
    try:
        result = complete_job(
            catalog,
            helper["helper_id"],
            payload.job_id,
            payload.claim_token,
            submission_id=payload.submission_id,
            url=payload.url,
            prices=prices,
            empty=payload.empty,
            observed_at=payload.observed_at,
            parser_version=payload.parser_version,
            sampled_offer_count=payload.sampled_offer_count,
        )
    except QueueError as exc:
        _raise_queue(exc)
    update_helper_status(
        catalog,
        helper["helper_id"],
        ready=True,
        attention=None,
        current_job_id=None,
        success=True,
    )
    return _price_response(result)


@router.post("/cardmarket/helper/fail", response_model=PriceResponse)
def helper_fail(
    payload: FailRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> PriceResponse:
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    if payload.reason == "challenge":
        try:
            released = release_job(
                catalog,
                helper["helper_id"],
                payload.job_id,
                payload.claim_token,
                reason=payload.reason,
            )
        except QueueError as exc:
            _raise_queue(exc)
        update_helper_status(
            catalog,
            helper["helper_id"],
            ready=False,
            paused=True,
            attention="challenge",
            current_job_id=None,
            success=False,
            failure_reason="challenge",
        )
        return PriceResponse(url=released.get("url"), status=released.get("status"))
    try:
        status = retry_or_fail_job(
            catalog,
            payload.job_id,
            helper_id=helper["helper_id"],
            claim_token=payload.claim_token,
            reason=payload.reason,
            terminal=payload.terminal or payload.reason == "wrong_product",
        )
    except QueueError as exc:
        _raise_queue(exc)
    update_helper_status(
        catalog,
        helper["helper_id"],
        current_job_id=None,
        success=False,
        failure_reason=payload.reason,
        attention="challenge" if payload.reason == "challenge" else None,
    )
    return PriceResponse(status=status)


@router.post("/cardmarket/helper/release", response_model=PriceResponse)
def helper_release(
    payload: ReleaseRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> PriceResponse:
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    try:
        released = release_job(
            catalog,
            helper["helper_id"],
            payload.job_id,
            payload.claim_token,
            reason=payload.reason,
        )
    except QueueError as exc:
        _raise_queue(exc)
    return PriceResponse(url=released.get("url"), status=released.get("status"))


@router.post("/cardmarket/helper/status", response_model=PriceResponse)
def helper_status(
    payload: HelperStatusRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> PriceResponse:
    catalog = request.app.state.dbs.catalog
    helper = _helper(catalog, authorization)
    state = update_helper_status(
        catalog,
        helper["helper_id"],
        ready=payload.ready,
        paused=payload.paused,
        attention=payload.attention,
        current_job_id=payload.current_job_id,
        success=payload.success,
        failure_reason=payload.failure_reason,
    )
    return _price_response(state)


class PortfolioProductIn(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    opened_at: str = Field(min_length=10, max_length=40)


class PortfolioSyncIn(BaseModel):
    products: list[PortfolioProductIn] = Field(default_factory=list, max_length=500)


@router.post("/portfolio/products")
def sync_portfolio(
    payload: PortfolioSyncIn, request: Request, response: Response
) -> dict[str, int]:
    """Replace this session's holdings. The night job reads the distinct URLs."""
    settings = request.app.state.settings
    session = get_or_create_session(request, response, request.app.state.dbs, settings)
    count = replace_portfolio(
        request.app.state.dbs.portfolio,
        session,
        [(item.url, item.opened_at) for item in payload.products],
    )
    return {"count": count}


def _narrowed_by_seller(url: str) -> bool:
    return any(key == "sellerType" for key, _ in parse_qsl(urlparse(url).query))


@router.post("/cardmarket/parse", response_model=ParseResponse)
def parse_cardmarket_page(
    payload: ParseRequest, request: Request, response: Response
) -> ParseResponse:
    """Parse HTML the phone's WebView already loaded. Does not fetch the URL."""
    settings = request.app.state.settings
    if payload.live:
        # Checked before anything is kept: a refused live read stores nothing,
        # not even a session.
        if not is_verified_singles_url(payload.url):
            raise HTTPException(status_code=400, detail="Cardmarket product URL required")
        require_live_permit(request, 'cardmarket')
    session = get_or_create_session(request, response, request.app.state.dbs, settings)
    if not is_verified_singles_url(payload.url):
        raise HTTPException(status_code=400, detail="Cardmarket product URL required")
    parsed = parse_cardmarket_html(payload.url, payload.html)
    catalog = request.app.state.dbs.catalog
    if parsed.get("blocked"):
        record_phone_challenge(
            catalog,
            session_id=session,
            ip=client_ip(request),
            url=payload.url,
        )
    elif (parsed.get("rows") or parsed.get("empty")) and not _narrowed_by_seller(payload.url):
        # A page narrowed to some sellers (the app's own price setting) is
        # not the card's price: the phone gets its rows, nothing is kept.
        remember_phone_offers(
            catalog,
            payload.url,
            [] if parsed.get("empty") else list(parsed["rows"]),
            header=parsed.get("header"),
            chart=parsed.get("chart"),
        )
    if not parsed.get("blocked"):
        # The page names its own product: a listing other than the card's
        # main one can then be given its row of the price file.
        try:
            remember_listing_product(catalog, payload.url, parsed.get("image"))
        except Exception:  # noqa: BLE001 - never fail a read over this
            log.exception("listing product not kept")
    return ParseResponse.model_validate(parsed)


@router.post("/cardmarket/challenge-fallback")
def challenge_fallback(request: Request) -> dict[str, str]:
    """After a second failed check, this session uses the scraper for a while."""
    settings = request.app.state.settings
    session_id = existing_session(request, request.app.state.dbs, settings)
    if not session_id:
        raise HTTPException(status_code=401, detail="Session required")
    until = begin_phone_scraper_fallback(
        request.app.state.dbs.catalog,
        session_id,
        minutes=settings.cardmarket_challenge_fallback_minutes,
    )
    return {"until": until}


@router.post("/cardmarket/escalations", response_model=JobResponse)
def escalate_price(payload: EscalationRequest, request: Request) -> JobResponse:
    """Ask for a paid read after a challenge, or when phone reads are disabled."""
    settings = request.app.state.settings
    session_id = existing_session(request, request.app.state.dbs, settings)
    if not session_id:
        log.info("escalate refused reason=no-session url=%s", payload.url)
        raise HTTPException(status_code=401, detail="Session required")
    if not settings.scraper_enabled:
        log.info("escalate refused reason=disabled url=%s", payload.url)
        raise HTTPException(status_code=503, detail="Paid reads are off")
    sample = sample_key(payload.url)
    if not sample or not is_verified_singles_url(sample.split("?", 1)[0]):
        log.info("escalate refused reason=bad-url url=%s", payload.url)
        raise HTTPException(status_code=400, detail="Need a Cardmarket product URL")
    catalog = request.app.state.dbs.catalog
    paid_request_id = None
    if settings.product_api_paid_gate_ready:
        permit = request.headers.get('x-bindergem-price-permit') or request.headers.get('x-pokesingle-price-permit', '')
        if not 40 <= len(permit) <= 100:
            raise HTTPException(status_code=403, detail='Paid refresh permit required')
        try:
            paid_request_id, permit_id = SubscriptionClient(settings).claim_price(permit, sample)
            previous = register_paid_request(catalog, paid_request_id, permit_id, sample)
            if previous:
                row = catalog.execute('SELECT status FROM cardmarket_jobs WHERE id=?', (previous,)).fetchone()
                return JobResponse(id=previous, url=sample, status=row['status'] if row else 'pending')
        except PriceRequestConflict as exc:
            raise HTTPException(status_code=409, detail='Price request conflict') from exc
        except SubscriptionUnavailable as exc:
            raise HTTPException(status_code=503, detail='Paid refresh unavailable') from exc
    challenged = has_recent_challenge(catalog, session_id, payload.url)
    fallback = phone_scraper_fallback_active(catalog, session_id)
    if settings.cardmarket_webview_enabled and not challenged and not fallback:
        log.info("escalate refused reason=no-challenge url=%s", sample)
        raise HTTPException(status_code=403, detail="No recent phone challenge for this card")
    if url_on_cooldown(catalog, payload.url):
        log.info("escalate refused reason=cooldown url=%s", sample)
        raise HTTPException(status_code=429, detail="This card was tried recently")
    # A card's stored read counts for its value tier (cheap cards: six days).
    record = snapshot_record(catalog, payload.url)
    observed = (record or {}).get("observed_at") or (record or {}).get("fetched_at")
    age = _age_seconds(str(observed or ""))
    if (
        record
        and record.get("prices")
        and age is not None
        and age <= fresh_window(catalog, payload.url)
    ):
        log.info("escalate refused reason=within-tier url=%s", sample)
        raise HTTPException(status_code=429, detail="A recent read of this card is still current")
    block = scraper_block_reason(catalog)
    if block:
        log.info("escalate refused reason=%s url=%s", block, sample)
        raise HTTPException(status_code=429, detail="Paid read budget is exhausted")
    ip = client_ip(request)
    try:
        record_escalation(catalog, session_id=session_id, ip=ip, url=payload.url)
        job_id = enqueue_job(catalog, payload.url, tier="proxy")
        if paid_request_id is not None:
            attach_paid_request(catalog, paid_request_id, job_id)
    except QueueError as exc:
        log.info("escalate refused reason=%s url=%s", exc.detail, sample)
        _raise_queue(exc)
    log.info("escalate accepted source=paid job=%s url=%s", job_id, sample)
    return JobResponse(id=job_id, url=sample, status="pending")


@router.get("/cardmarket/prices", response_model=PriceResponse)
def get_prices(
    request: Request, url: str = Query(min_length=8, max_length=500)
) -> PriceResponse:
    return _price_response(prices_payload(request.app.state.dbs.catalog, url, announce=True))


@router.post("/cardmarket/prices/batch", response_model=BatchPriceResponse)
def get_prices_batch(payload: BatchPriceRequest, request: Request) -> BatchPriceResponse:
    conn = request.app.state.dbs.catalog
    seen: set[str] = set()
    items: list[PriceResponse] = []
    for url in payload.urls:
        sample = sample_key(url)
        product = (sample or "").split("?", 1)[0]
        if not sample or sample in seen or not is_verified_singles_url(product):
            continue
        seen.add(sample)
        items.append(_price_response(prices_payload(conn, url, announce=True)))
    state = items[0] if items else _price_response(prices_payload(conn, None))
    return BatchPriceResponse(
        webview_enabled=state.webview_enabled,
        helper_online=state.helper_online,
        helper_ready=state.helper_ready,
        helper_paused=state.helper_paused,
        scraper_ready=state.scraper_ready,
        items=items,
    )


@router.get("/cardmarket/prices/events")
async def price_events(
    request: Request,
    url: str = Query(min_length=8, max_length=500),
    since: str | None = Query(default=None, max_length=40),
) -> StreamingResponse:
    catalog = request.app.state.dbs.catalog

    async def events():
        deadline = time.monotonic() + 15 * 60
        while True:
            if await request.is_disconnected() or time.monotonic() > deadline:
                break
            payload = prices_payload(catalog, url)
            yield f"data: {json.dumps(payload)}\n\n"
            if event_should_stop(payload, since):
                break
            await wait_for_product(url, timeout=20.0)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
