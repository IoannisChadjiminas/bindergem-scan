from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urlparse, urlunparse

_PRODUCT_SLUG_RE = re.compile(r"/Products/Singles/[^/]+/([^/?#]+)", re.I)
_SLUG_CODE_RE = re.compile(r"-([A-Za-z0-9]*[A-Za-z])(\d+)$")
PROMO_SLUG_CODES = (
    "XYPR",
    "SWSH",
    "SM-P",
    "SV-P",
    "XY-P",
    "SVP",
    "S-P",
    "M-P",
)
_PROMO_SLUG_RE = re.compile(
    r"-(" + "|".join(re.escape(code) for code in PROMO_SLUG_CODES) + r")(\d+)$",
    re.I,
)
_PRICE_TAIL_RE = re.compile(r"From\s+[\d.,]+\s*€.*$", re.I)
_LISTING_FROM_TAIL_RE = re.compile(r"\s*From\s+.*$", re.I)
_LATIN_SLUG_RE = re.compile(r"[a-z0-9]+")
_SPECIES_SUFFIX_RE = re.compile(
    r"\s+(ex|gx|v|vmax|vstar|v-union)\s*$",
    re.I,
)
_JA_TITLE_GLOSSARY = (
    ("エネルギー", "energy"),
    ("フェアリー", "fairy"),
    ("ドラゴン", "dragon"),
    ("シール", "sticker"),
    ("基本", "basic"),
    ("草", "grass"),
    ("炎", "fire"),
    ("水", "water"),
    ("雷", "lightning"),
    ("超", "psychic"),
    ("闘", "fighting"),
    ("悪", "darkness"),
    ("鋼", "metal"),
)
_POKEAPI_SKIP = ("energy", "sticker", "trainer")
_species_ja_names: dict[str, frozenset[str]] = {}
_PROTECTED_PROVENANCE = {"helper-map", "manifest-url"}
JA_COLLECTOR_PROVENANCE = "ja-collector"
SET_COLLECTOR_NAME_PROVENANCE = "set-collector-name"
_LISTING_SET_COLLECTOR_RE = re.compile(
    r"\(([A-Za-z][A-Za-z0-9.\-]*)\s+([^)]+)\)"
)
_WEAK_LATIN_NAME_SLUGS = frozenset(
    {"ex", "gx", "v", "vmax", "vstar", "lv", "lvx", "break", "tag"}
)
_LOCALIZED_EXPANSION_RE = re.compile(
    r"(?:"
    r"-idth|"
    r"-jp|"
    r"-ja|"
    r"-indonesian(?:-promos)?|"
    r"-simplified-chinese(?:-promos?)?|"
    r"-traditional-chinese(?:-promos?)?"
    r")$",
    re.I,
)
# Cardmarket keeps prints sold outside the booster packs in a side expansion
# such as "Mega-Evolution-Additionals" (codes like xMEG034). They share the
# set's name and numbers but are different products from the pack print.
_SIDE_EXPANSION_RE = re.compile(r"-additionals$", re.I)
_PROMO_SET_EXPANSIONS = {
    "swshp": {"swsh-black-star-promos"},
    "s-p": {"sword-shield-promos"},
    "svp": {"svp-black-star-promos", "sv-black-star-promos"},
    "smp": {"sm-black-star-promos"},
    "xyp": {"xy-black-star-promos"},
    "sv-p": {"sv-promos", "scarlet-violet-promos"},
    "m-p": {"m-p-promos", "mega-promos"},
}

CARDMARKET_LOCALES = {"en", "de", "fr", "es", "it"}
LANGUAGE_DIRS = {"en", "ja", "zh-cn", "zh-tw", "ko", "fr", "de", "es", "it", "pt"}


def parse_product_id(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer():
        parsed = int(value)
        return parsed if parsed > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def cardmarket_locale(language: str | None) -> str:
    raw = (language or "en").lower()
    if raw in CARDMARKET_LOCALES:
        return raw
    return "en"


def cardmarket_slug(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.replace("&", " ").replace("'", "")
    text = re.sub(r"[^A-Za-z0-9]+", "-", text)
    return text.strip("-")


def collector_digits(collector_number: str) -> str:
    head = (collector_number or "").split("/")[0].strip()
    return re.sub(r"\D", "", head)


def cardmarket_singles_url(
    *,
    name: str,
    expansion: str,
    set_code: str,
    collector_number: str = "",
    language: str | None = "en",
) -> str | None:
    """Canonical Cardmarket product page: /Singles/{expansion}/{Name}-{CODE}{number}."""
    expansion_slug = cardmarket_slug(expansion)
    name_slug = cardmarket_slug(name)
    code = re.sub(r"[^A-Za-z0-9]", "", set_code or "").upper()
    number = collector_digits(collector_number)
    if not expansion_slug or not name_slug or not code or not number:
        return None
    locale = cardmarket_locale(language)
    return (
        f"https://www.cardmarket.com/{locale}/Pokemon/Products/Singles/"
        f"{expansion_slug}/{name_slug}-{code}{number}"
    )


def is_verified_singles_url(url: str | None) -> bool:
    raw = (url or "").strip()
    if not raw.startswith("https://"):
        return False
    host = urlparse(raw).netloc.lower()
    path = urlparse(raw).path
    if host not in {"www.cardmarket.com", "cardmarket.com"}:
        return False
    return "/Products/Singles/" in path and path.rstrip("/").count("/") >= 6


@dataclass(frozen=True)
class CardmarketMapping:
    product_id: int | None
    url: str | None
    verified: bool
    provenance: str
    verified_at: str | None = None

    def public_url(self) -> str | None:
        if self.verified and self.url:
            return self.url
        return None


def cardmarket_product_url(
    product_id: object = None,
    *,
    provider_id: str | None = None,
    name: str | None = None,
    set_name: str | None = None,
    language: str | None = "en",
    expansion: str | None = None,
    set_code: str | None = None,
    collector_number: str | None = None,
) -> str | None:
    del product_id, provider_id
    return cardmarket_singles_url(
        name=name or "",
        expansion=expansion or set_name or "",
        set_code=set_code or "",
        collector_number=collector_number or "",
        language=language,
    )


def mapping_from_payload(
    payload: dict[str, Any], *, language: str | None = "en"
) -> CardmarketMapping:
    product_id = extract_cardmarket_id(payload)
    pricing = payload.get("pricing") if isinstance(payload, dict) else None
    if isinstance(pricing, dict):
        market = pricing.get("cardmarket")
        if isinstance(market, dict) and isinstance(market.get("url"), str):
            candidate = market["url"].strip()
            if is_verified_singles_url(candidate):
                return CardmarketMapping(
                    product_id=product_id,
                    url=candidate,
                    verified=True,
                    provenance="tcgdex-singles-url",
                    verified_at=datetime_now(),
                )
    return CardmarketMapping(
        product_id=product_id,
        url=None,
        verified=False,
        provenance="tcgdex-id" if product_id else "none",
        verified_at=None,
    )


def mapping_from_manifest(card: dict[str, Any]) -> CardmarketMapping:
    language = str(card.get("language") or "en")
    product_id = parse_product_id(card.get("cardmarket_id"))
    raw = card.get("cardmarket_url")
    if isinstance(raw, str) and raw.strip():
        url = raw.strip()
        verified = is_verified_singles_url(url)
        return CardmarketMapping(
            product_id=product_id,
            url=url,
            verified=verified,
            provenance="manifest-url" if verified else "manifest-unverified",
            verified_at=datetime_now() if verified else None,
        )
    generated = cardmarket_singles_url(
        name=str(card.get("name") or ""),
        expansion=str(card.get("cardmarket_expansion") or ""),
        set_code=str(card.get("cardmarket_set_code") or ""),
        collector_number=str(card.get("collector_number") or ""),
        language=language,
    )
    return CardmarketMapping(
        product_id=product_id,
        url=generated,
        verified=False,
        provenance="generated-singles" if generated else "none",
        verified_at=None,
    )


def url_from_manifest_card(card: dict[str, Any]) -> tuple[int | None, str | None]:
    mapping = mapping_from_manifest(card)
    return mapping.product_id, mapping.url


def fields_from_payload(
    payload: dict[str, Any], *, language: str | None = "en"
) -> tuple[int | None, str | None]:
    mapping = mapping_from_payload(payload, language=language)
    return mapping.product_id, mapping.public_url()


def mapping_from_row(row: Any) -> CardmarketMapping:
    if isinstance(row, dict):
        keys = set(row)
        get = row.get
    else:
        try:
            keys = set(row.keys())
        except Exception:
            keys = set()
        get = lambda key, default=None: row[key] if key in keys else default  # noqa: E731
    url = str(get("cardmarket_url") or "") or None
    product_id = parse_product_id(get("cardmarket_id"))
    verified = bool(int(get("cardmarket_verified") or 0)) if "cardmarket_verified" in keys else False
    provenance = str(get("cardmarket_provenance") or "") or "unknown"
    verified_at = str(get("cardmarket_verified_at") or "") or None
    if not verified and is_verified_singles_url(url) and "cardmarket_verified" not in keys:
        verified = True
        provenance = "legacy-singles"
    return CardmarketMapping(
        product_id=product_id,
        url=url,
        verified=verified,
        provenance=provenance,
        verified_at=verified_at,
    )


def url_for_row(row: sqlite3.Row) -> str | None:
    return mapping_from_row(row).public_url()


def cardmarket_search_url(
    name: str,
    collector_number: str = "",
    *,
    language: str | None = "en",
) -> str | None:
    query = " ".join(
        part.strip()
        for part in (name, collector_number)
        if part and str(part).strip()
    )
    if not query:
        return None
    locale = cardmarket_locale(language)
    return (
        "https://www.cardmarket.com/"
        f"{locale}/Pokemon/Products/Search?searchString={quote_plus(query)}"
    )


def extract_cardmarket_id(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    pricing = payload.get("pricing")
    if isinstance(pricing, dict):
        market = pricing.get("cardmarket")
        if isinstance(market, dict):
            found = parse_product_id(market.get("idProduct"))
            if found:
                return found
    third = payload.get("thirdParty")
    if isinstance(third, dict):
        found = parse_product_id(third.get("cardmarket"))
        if found:
            return found
    for variant in payload.get("variants_detailed") or []:
        if not isinstance(variant, dict):
            continue
        nested = extract_cardmarket_id(variant)
        if nested:
            return nested
        nested_third = variant.get("thirdParty")
        if isinstance(nested_third, dict):
            found = parse_product_id(nested_third.get("cardmarket"))
            if found:
                return found
    return None


def datetime_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def normalize_product_url(url: str | None) -> str | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parts = urlparse(raw)
    path = (parts.path or "").rstrip("/")
    host = (parts.netloc or "").lower()
    if "cardmarket.com" in host and path:
        return urlunparse(("https", "www.cardmarket.com", path, "", "", ""))
    if path:
        return f"{parts.scheme}://{parts.netloc}{path}" if parts.netloc else raw.split("#")[0].split("?")[0]
    return raw.split("#")[0].split("?")[0]


def is_job_url(url: str | None) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    lowered = raw.lower()
    if "prices.pokemontcg.io/cardmarket/" in lowered:
        return True
    parts = urlparse(raw)
    host = (parts.netloc or "").lower()
    if host not in {"www.cardmarket.com", "cardmarket.com"}:
        return False
    bits = [bit for bit in (parts.path or "").split("/") if bit]
    if len(bits) < 6:
        return False
    return (
        bits[1].lower() == "pokemon"
        and bits[2].lower() == "products"
        and bits[3].lower() == "singles"
        and bool(bits[4] and bits[5])
    )


def is_expansion_list_url(url: str | None) -> bool:
    raw = (url or "").strip()
    if not raw:
        return False
    parts = urlparse(raw)
    host = (parts.netloc or "").lower()
    if host not in {"www.cardmarket.com", "cardmarket.com"}:
        return False
    bits = [bit for bit in (parts.path or "").split("/") if bit]
    return (
        len(bits) == 5
        and bits[1].lower() == "pokemon"
        and bits[2].lower() == "products"
        and bits[3].lower() == "singles"
        and bool(bits[4])
    )


class MappingError(Exception):
    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def helper_maps_path(data_dir: Path) -> Path:
    return Path(data_dir) / "cardmarket-maps.json"


def _read_helper_maps(data_dir: Path) -> dict[str, dict[str, Any]]:
    path = helper_maps_path(data_dir)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    cards = payload.get("cards") if isinstance(payload, dict) else None
    if not isinstance(cards, dict):
        return {}
    return {
        str(card_id): item
        for card_id, item in cards.items()
        if isinstance(item, dict)
    }


def _write_helper_maps(data_dir: Path, cards: dict[str, dict[str, Any]]) -> None:
    path = helper_maps_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"cards": cards}, indent=2) + "\n")
    tmp.replace(path)


def apply_helper_maps(conn: sqlite3.Connection, data_dir: Path) -> int:
    updated = 0
    for card_id, item in _read_helper_maps(data_dir).items():
        url = str(item.get("cardmarket_url") or item.get("url") or "")
        if not is_verified_singles_url(url):
            continue
        mapping = CardmarketMapping(
            product_id=parse_product_id(item.get("cardmarket_id")),
            url=normalize_product_url(url) or url,
            verified=True,
            provenance=str(item.get("provenance") or "helper-map"),
            verified_at=str(item.get("verified_at") or datetime_now()),
        )
        cursor = conn.execute(
            """
            UPDATE cards
            SET cardmarket_id = COALESCE(?, cardmarket_id),
                cardmarket_url = ?,
                cardmarket_verified = 1,
                cardmarket_provenance = ?,
                cardmarket_verified_at = ?
            WHERE id = ?
            """,
            (
                mapping.product_id,
                mapping.url,
                mapping.provenance,
                mapping.verified_at,
                card_id,
            ),
        )
        updated += int(cursor.rowcount or 0)
    return updated


def map_card_product(
    conn: sqlite3.Connection,
    data_dir: Path,
    card_id: str,
    url: str,
    product_id: object = None,
    *,
    provenance: str = "helper-map",
    commit: bool = True,
) -> dict[str, Any]:
    key = (card_id or "").strip()
    product = normalize_product_url(url)
    if not key:
        raise MappingError("Need a catalogue card id")
    if not is_verified_singles_url(product):
        raise MappingError("Need a Cardmarket Singles product URL")
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise MappingError("Unknown card", status_code=404)
    mapping = CardmarketMapping(
        product_id=parse_product_id(product_id) or parse_product_id(row["cardmarket_id"]),
        url=product,
        verified=True,
        provenance=provenance or "helper-map",
        verified_at=datetime_now(),
    )
    conn.execute(
        """
        UPDATE cards
        SET cardmarket_id = COALESCE(?, cardmarket_id),
            cardmarket_url = ?,
            cardmarket_verified = 1,
            cardmarket_provenance = ?,
            cardmarket_verified_at = ?
        WHERE id = ?
        """,
        (
            mapping.product_id,
            mapping.url,
            mapping.provenance,
            mapping.verified_at,
            key,
        ),
    )
    stored = _read_helper_maps(data_dir)
    stored[key] = {
        "card_id": key,
        "cardmarket_url": mapping.url,
        "cardmarket_id": mapping.product_id,
        "verified_at": mapping.verified_at,
        "provenance": mapping.provenance,
    }
    _write_helper_maps(data_dir, stored)
    if commit:
        conn.commit()
    return {
        "card_id": key,
        "name": str(row["name"] or ""),
        "url": mapping.url,
        "cardmarket_id": mapping.product_id,
        "verified": True,
        "provenance": mapping.provenance,
    }


def is_official_catalogue_id(card_id: str) -> bool:
    ident = str(card_id or "")
    return ":" in ident and not ident.startswith(("extra-", "cm-"))


def official_cover_for_listing(
    conn: sqlite3.Connection, url: str, name: str = ""
) -> sqlite3.Row | None:
    """Official TCGdex print that already covers this Cardmarket SKU (including V2 siblings)."""
    product = normalize_product_url(url) or url
    if not is_verified_singles_url(product):
        return None
    owner = conn.execute(
        """
        SELECT * FROM cards
        WHERE cardmarket_url = ?
        """,
        (product,),
    ).fetchone()
    if owner is not None and is_official_catalogue_id(str(owner["id"])):
        return owner
    coded = singles_code_and_number(product)
    expansion = _expansion_from_url(product)
    if coded and expansion:
        _code, number = coded
        slug_number = str(number).lstrip("0") or "0"
        padded = slug_number.zfill(3)
        rows = conn.execute(
            """
            SELECT * FROM cards
            WHERE (has_image = 1 OR remote_image_url LIKE 'https://%')
              AND (
                collector_number = ?
                OR collector_number = ?
                OR collector_number LIKE ?
                OR collector_number LIKE ?
              )
            """,
            (slug_number, padded, f"{slug_number}/%", f"{padded}/%"),
        ).fetchall()
        hits: list[sqlite3.Row] = []
        for row in rows:
            if not is_official_catalogue_id(str(row["id"])):
                continue
            if not set_fits_expansion(
                str(row["set_id"] or ""),
                str(row["set_name"] or ""),
                expansion,
            ):
                continue
            hits.append(row)
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            named = [
                row
                for row in hits
                if name_fits_product_slug(
                    latin_name_slug(str(row["name"] or "")),
                    product_slug(product).lower(),
                )
            ]
            if len(named) == 1:
                return named[0]
            if named:
                return named[0]
            return hits[0]
    unique = _unique_card_for_product(conn, product, name)
    if unique is not None and is_official_catalogue_id(str(unique["id"])):
        return unique
    return None


def unmatched_listing_id(url: str) -> str:
    slug = product_slug(url).lower()
    safe = re.sub(r"[^a-z0-9._-]+", "-", slug).strip("-") or "listing"
    return f"cm-{safe[:96]}"


def _listing_image_host_ok(src: str) -> bool:
    host = urlparse(src).netloc.lower()
    return host.endswith("cardmarket.com") or host.endswith(".cardmarket.com")


def save_listing_image_url(conn: sqlite3.Connection, url: str, image_url: str) -> str:
    product = normalize_product_url(url) or url
    src = str(image_url or "").strip()
    if not src or not _listing_image_host_ok(src):
        return ""
    conn.execute(
        """
        UPDATE cardmarket_expansion_products
        SET listing_image_url = ?
        WHERE url = ?
        """,
        (src, product),
    )
    return src


def store_unmatched_product_image(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    url: str,
    image_url: str,
    name: str = "",
) -> dict[str, Any]:
    """Store the Cardmarket listing image URL next to the product URL. No image file."""
    del data_dir
    product = normalize_product_url(url)
    if not is_verified_singles_url(product):
        raise MappingError("Need a Cardmarket Singles product URL")
    src = str(image_url or "").strip()
    if not src or not _listing_image_host_ok(src):
        raise MappingError("Need a Cardmarket listing image URL")
    expansion = _expansion_from_url(product)
    label = (name or "").strip()
    stamp = datetime_now()
    conn.execute(
        """
        INSERT INTO cardmarket_expansion_products (
            url, expansion, name, source, page_url, card_id, matched,
            imported_at, listing_image_url
        ) VALUES (?, ?, ?, 'helper-image', ?, NULL, 0, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            listing_image_url = excluded.listing_image_url,
            name = CASE
                WHEN excluded.name != '' THEN excluded.name
                ELSE cardmarket_expansion_products.name
            END
        """,
        (product, expansion, label, product, stamp, src),
    )
    conn.commit()
    return {
        "stored": True,
        "reason": "url",
        "url": product,
        "image_url": src,
    }


def list_unmatched_products(
    conn: sqlite3.Connection,
    *,
    after: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Page Cardmarket URLs that still need a listing image URL (not official TCGdex)."""
    limit = min(max(int(limit or 50), 1), 200)
    cursor = str(after or "")
    total_row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM cardmarket_expansion_products
        WHERE (matched = 0 OR card_id IS NULL OR card_id = '')
          AND IFNULL(listing_image_url, '') = ''
        """
    ).fetchone()
    total = int(total_row["n"] if total_row is not None else 0)
    products: list[dict[str, str]] = []
    examined = cursor
    scanned = 0
    exhausted = False
    max_scan = 2000
    while len(products) < limit and scanned < max_scan:
        take = min(80, max_scan - scanned)
        rows = conn.execute(
            """
            SELECT url, name, expansion
            FROM cardmarket_expansion_products
            WHERE (matched = 0 OR card_id IS NULL OR card_id = '')
              AND IFNULL(listing_image_url, '') = ''
              AND url > ?
              AND url NOT IN (
                SELECT cardmarket_url FROM cards
                WHERE cardmarket_url IS NOT NULL AND cardmarket_url != ''
              )
            ORDER BY url
            LIMIT ?
            """,
            (examined, take),
        ).fetchall()
        if not rows:
            exhausted = True
            break
        for row in rows:
            scanned += 1
            url = normalize_product_url(str(row["url"] or "")) or str(row["url"] or "")
            examined = url or str(row["url"] or examined)
            if not is_verified_singles_url(url):
                continue
            if official_cover_for_listing(conn, url, str(row["name"] or "")) is not None:
                continue
            products.append(
                {
                    "url": url,
                    "name": str(row["name"] or ""),
                    "expansion": str(row["expansion"] or ""),
                }
            )
            if len(products) >= limit:
                break
        if len(rows) < take:
            exhausted = True
            break
    return {
        "total": total,
        "after": cursor,
        "examined": examined,
        "has_more": not exhausted,
        "products": products,
    }


def _expansion_from_url(url: str | None) -> str:
    parts = urlparse(url or "")
    bits = [bit for bit in (parts.path or "").split("/") if bit]
    if len(bits) >= 5:
        return bits[4]
    return ""


def product_slug(url: str | None) -> str:
    parts = urlparse(url or "")
    bits = [bit for bit in (parts.path or "").split("/") if bit]
    return bits[-1] if bits else ""


def set_fits_expansion(
    set_id: str,
    set_name: str,
    expansion: str,
    *,
    strict: bool = False,
) -> bool:
    exp = (expansion or "").lower()
    set_slug = cardmarket_slug(set_name or "").lower()
    if not exp:
        return False
    if _LOCALIZED_EXPANSION_RE.search(exp) and set_slug != exp:
        return False
    if _SIDE_EXPANSION_RE.search(exp) and set_slug != exp:
        return False
    if set_slug == exp:
        return True
    allowed = _PROMO_SET_EXPANSIONS.get((set_id or "").lower())
    if allowed and exp in allowed:
        return True
    if strict:
        return False
    if set_slug and (set_slug in exp or exp in set_slug):
        return True
    return False


def latin_name_slug(name: str) -> str | None:
    """Name slug usable for unique-link. CJK leftovers like 'ex'/'vmax' are ignored."""
    slug = cardmarket_slug(name).lower()
    if not slug:
        return None
    letters = "".join(_LATIN_SLUG_RE.findall(slug))
    if len(letters) < 3:
        return None
    if slug in _WEAK_LATIN_NAME_SLUGS or letters in _WEAK_LATIN_NAME_SLUGS:
        return None
    return slug


def listing_set_collector(name: str) -> tuple[str, str] | None:
    """Set code and collector as written in a Cardmarket label, e.g. (s8a 014)."""
    text = _PRICE_TAIL_RE.sub("", str(name or "")).strip()
    match = None
    for match in _LISTING_SET_COLLECTOR_RE.finditer(text):
        pass
    if match is None:
        return None
    set_id = match.group(1).strip()
    collector = match.group(2).strip()
    if not set_id or not collector:
        return None
    return set_id, collector


def listing_product_title(name: str) -> str:
    """Cardmarket label without price tail or trailing (set collector)."""
    text = _LISTING_FROM_TAIL_RE.sub("", str(name or "")).strip()
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    return text


def _title_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("é", "e").replace("É", "E").casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def glossary_english_title(ja_name: str) -> str | None:
    """Translate TCG-only Japanese titles like 基本闘エネルギー → basic fighting energy."""
    raw = str(ja_name or "").strip()
    if not raw:
        return None
    index = 0
    words: list[str] = []
    while index < len(raw):
        hit: tuple[str, str] | None = None
        for token, english in sorted(_JA_TITLE_GLOSSARY, key=lambda item: -len(item[0])):
            if raw.startswith(token, index):
                hit = (token, english)
                break
        if hit is None:
            return None
        words.append(hit[1])
        index += len(hit[0])
    return " ".join(words) if words else None


def _species_slug(title: str) -> str:
    text = _SPECIES_SUFFIX_RE.sub("", listing_product_title(title) or title).strip()
    text = text.casefold().replace(".", "").replace("'", "")
    text = re.sub(r"\s+", "-", text)
    return re.sub(r"[^a-z0-9-]", "", text)


def ja_names_for_english_title(title: str) -> frozenset[str]:
    """Japanese Pokédex names for an English Cardmarket title, via PokéAPI."""
    if os.environ.get("JA_TITLE_POKEAPI", "1").strip().lower() in {"0", "false", "no"}:
        return frozenset()
    slug = _species_slug(title)
    if not slug or any(part in slug for part in _POKEAPI_SKIP):
        return frozenset()
    cached = _species_ja_names.get(slug)
    if cached is not None:
        return cached
    names: frozenset[str] = frozenset()
    url = f"https://pokeapi.co/api/v2/pokemon-species/{slug}"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "bindergem-scan-catalogue/1.0"})
        with urllib.request.urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
        names = frozenset(
            str(item.get("name") or "").strip()
            for item in (payload.get("names") or [])
            if str(item.get("name") or "").strip()
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        names = frozenset()
    _species_ja_names[slug] = names
    return names


def ja_listing_title_aliases(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """English Cardmarket titles already attached to Japanese catalogue names."""
    aliases: dict[str, set[str]] = {}
    rows = conn.execute(
        """
        SELECT c.name AS ja_name, p.name AS listing
        FROM cards c
        JOIN cardmarket_expansion_products p ON p.url = c.cardmarket_url
        WHERE c.language = 'ja'
          AND c.id LIKE 'ja:%'
          AND IFNULL(c.cardmarket_url, '') != ''
        """
    ).fetchall()
    for row in rows:
        ja_name = str(row["ja_name"] or "").strip()
        title = listing_product_title(str(row["listing"] or ""))
        if ja_name and title:
            aliases.setdefault(ja_name, set()).add(title)
    return aliases


def pick_ja_listing_by_title(
    card_name: str,
    products: list,
    aliases: dict[str, set[str]],
):
    """Pick the unique Cardmarket title that matches this Japanese print."""
    wanted = str(card_name or "").strip()
    if not wanted or len(products) < 2:
        return None
    accepted = {_title_key(item) for item in aliases.get(wanted, set())}
    accepted.add(_title_key(wanted))
    gloss = glossary_english_title(wanted)
    if gloss:
        accepted.add(_title_key(gloss))
    accepted.discard("")
    matches = []
    for product in products:
        title = listing_product_title(str(product["name"] or ""))
        key = _title_key(title)
        if key and key in accepted:
            matches.append(product)
            continue
        if wanted in ja_names_for_english_title(title):
            matches.append(product)
    unique = []
    seen: set[str] = set()
    for product in matches:
        url = str(product["url"] or "")
        if not url or url in seen:
            continue
        seen.add(url)
        unique.append(product)
    if len(unique) != 1:
        return None
    return unique[0]


def name_fits_product_slug(name_slug: str | None, product_path: str) -> bool:
    """True when the card name is a hyphen-bounded token in the listing slug."""
    if not name_slug or not product_path:
        return False
    return f"-{name_slug}-" in f"-{product_path.lower()}-"


def product_sku_key(url: str | None) -> tuple[str, str, str] | None:
    product = normalize_product_url(url) or url
    if not is_verified_singles_url(product):
        return None
    coded = singles_code_and_number(product)
    expansion = _expansion_from_url(product)
    if not coded or not expansion:
        return None
    code, number = coded
    return expansion.lower(), code.upper(), str(number)


_VARIANT_TAIL_RE = re.compile(r"(?:^|-)(V\d+-[A-Za-z0-9]+)$")


def variant_slug_tail(url: str) -> str:
    """Distinguishing slug ending, e.g. Mew-ex-V3-MEW205 → V3-MEW205."""
    slug = product_slug(url)
    match = _VARIANT_TAIL_RE.search(slug)
    return match.group(1) if match else slug


def clean_product_label(name: str, url: str) -> str:
    text = listing_product_title(name)
    if text and "cosmos holo" in text.lower():
        return text
    tail = variant_slug_tail(url)
    if text and tail and tail.lower() not in text.lower().replace(" ", "-"):
        return f"{text} ({tail})"
    return text or tail


def listing_choice_message(status: str, candidate: dict[str, Any] | None) -> str:
    """Copy for a matched or uncertain print, including a required SKU choice."""
    item = candidate or {}
    variants = item.get("cardmarket_variants") or []
    if len(variants) >= 2:
        if status == "uncertain":
            return "Closest print is identified. Choose which Cardmarket listing."
        return "This print is identified. Choose which Cardmarket listing."
    if not item.get("cardmarket_url"):
        if status == "uncertain":
            return "Closest print. Cardmarket link unavailable."
        return "This is the most likely match. Cardmarket link unavailable."
    if status == "uncertain":
        return "Closest print. Confirm if this is the card."
    return "This is the most likely match."


def grouped_expansion_skus(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str, str], list[sqlite3.Row]]:
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    rows = conn.execute(
        """
        SELECT url, name, expansion, card_id, matched, listing_image_url
        FROM cardmarket_expansion_products
        ORDER BY url
        """
    ).fetchall()
    for row in rows:
        key = product_sku_key(str(row["url"] or ""))
        if key is None:
            continue
        groups.setdefault(key, []).append(row)
    return groups


def ambiguous_sku_keys(
    conn: sqlite3.Connection,
) -> set[tuple[str, str, str]]:
    return {key for key, rows in grouped_expansion_skus(conn).items() if len(rows) >= 2}


def _variant_label_from_card(row: sqlite3.Row | None) -> str | None:
    if row is None:
        return None
    raw = row["variants_json"] if "variants_json" in row.keys() else ""
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    label = str(payload.get("variant_label") or "").strip()
    return label or None


def listing_price_text(name: str) -> str:
    match = _PRICE_TAIL_RE.search(str(name or ""))
    return match.group(0).strip() if match else ""


def expansion_display(expansion: str) -> str:
    raw = str(expansion or "").strip()
    if not raw:
        return ""
    suffix = "-additionals"
    if raw.lower().endswith(suffix):
        base = raw[: -len(suffix)].strip("-")
        return f"{base.replace('-', ' ')}: Additionals"
    return raw.replace("-", " ")


_CARDMARKET_IMAGE_ID = re.compile(
    r"product-images\.s3\.cardmarket\.com/.+/(\d+)/\1\.(?:jpe?g|png|webp)",
    re.I,
)


def listing_product_id(src: str | None) -> int | None:
    """Cardmarket's product number, read from a product photo address.

    The photo of a product is stored at .../<idProduct>/<idProduct>.jpg, so the
    address of a listing's own photo names the product. Any other address
    (a placeholder, another host) gives None.
    """
    match = _CARDMARKET_IMAGE_ID.search(str(src or "").strip())
    return int(match.group(1)) if match else None


def remember_listing_product(conn: sqlite3.Connection, url: str, image_url: str | None) -> None:
    """Keep the product number a read page showed, by its page.

    The page of a card names the card's own product; that settles whose a
    number shared by several cards is (`app/card_products.py`).
    """
    product_id = listing_product_id(image_url)
    product = normalize_product_url(url)
    if not product_id or not product:
        return
    # In the server's own table: the catalogue is published separately and
    # is not written here.
    from app.card_products import remember_page

    remember_page(conn, product, product_id)


def public_listing_image(src: str) -> str:
    """Serve a cached Cardmarket product photo. The image host refuses other sites."""
    text = str(src or "").strip()
    match = _CARDMARKET_IMAGE_ID.search(text)
    if not match:
        return text
    product_id = match.group(1)
    cached = Path(os.environ.get("DATA_DIR", "/data")) / "listing-images" / f"{product_id}.jpg"
    if not cached.is_file():
        return text
    return f"/api/v1/cardmarket/listing-images/{product_id}.jpg"


def variant_metadata(row: Any) -> dict[str, str]:
    name = str(_row_value(row, "name") or "")
    coded = listing_set_collector(name)
    code, number = coded if coded else ("", "")
    return {
        "expansion": expansion_display(str(_row_value(row, "expansion") or "")),
        "code": code,
        "number": number,
        "price_text": listing_price_text(name),
        "image": public_listing_image(str(_row_value(row, "listing_image_url") or "").strip()),
    }


_LISTING_LABELS_FILE = Path(__file__).with_name("cardmarket_listing_labels.csv")
_listing_labels_cache: dict[str, str] | None = None


def listing_labels() -> dict[str, str]:
    """Reviewed names for listings Cardmarket only numbers (V1, V2), such as the
    tinsel copies of the Scarlet & Violet basic Energy cards."""
    global _listing_labels_cache
    if _listing_labels_cache is None:
        import csv

        try:
            with open(_LISTING_LABELS_FILE, newline="", encoding="utf-8") as handle:
                _listing_labels_cache = {
                    row["url"].strip(): row["label"].strip()
                    for row in csv.DictReader(handle)
                    if (row.get("url") or "").strip() and (row.get("label") or "").strip()
                }
        except FileNotFoundError:
            _listing_labels_cache = {}
    return _listing_labels_cache


def variant_record(row: Any, owner: Any = None) -> dict[str, Any]:
    url = str(_row_value(row, "url") or "")
    label = listing_labels().get(url) or _variant_label_from_card(owner) or clean_product_label(
        str(_row_value(row, "name") or ""),
        url,
    )
    card_id = str(owner["id"]) if owner is not None else None
    if not card_id:
        linked = str(_row_value(row, "card_id") or "").strip()
        card_id = linked or None
    return {
        "url": url,
        "slug": product_slug(url),
        "label": label,
        "card_id": card_id,
        **variant_metadata(row),
    }


def _expansion_family(expansion: str) -> str:
    text = str(expansion or "").strip().lower()
    suffix = "-additionals"
    if text.endswith(suffix):
        return text[: -len(suffix)].strip("-")
    return text


def _collector_key(number: str) -> str:
    digits = collector_digits(number)
    return digits.lstrip("0") or "0"


def linked_same_print_variants(
    conn: sqlite3.Connection,
    row: Any,
) -> list[dict[str, Any]]:
    """Main-set and Additionals listings already linked to this one catalogue card."""
    card_id = str(_row_value(row, "id") or "").strip()
    if not card_id:
        return []
    products = conn.execute(
        """
        SELECT url, name, expansion, card_id, matched, listing_image_url
        FROM cardmarket_expansion_products
        WHERE card_id = ? AND matched = 1
        ORDER BY url
        """,
        (card_id,),
    ).fetchall()
    if len(products) < 2:
        return []
    families = {_expansion_family(str(item["expansion"] or "")) for item in products}
    families.discard("")
    if len(families) != 1:
        return []
    base = next(iter(families))
    names = {str(item["expansion"] or "").strip().lower() for item in products}
    if base not in names or f"{base}-additionals" not in names:
        return []
    card_number = _collector_key(str(_row_value(row, "collector_number") or ""))
    kept = []
    for item in products:
        coded = listing_set_collector(str(item["name"] or ""))
        if coded is None or _collector_key(coded[1]) != card_number:
            continue
        kept.append(item)
    if len(kept) < 2:
        return []
    return [variant_record(item) for item in kept]


def linked_same_listing_variants(
    conn: sqlite3.Connection,
    row: Any,
) -> list[dict[str, Any]]:
    """Same-expansion listings of this card whose label number matches, even if the slug does not."""
    card_id = str(_row_value(row, "id") or "").strip()
    if not card_id:
        return []
    card_number = _collector_key(str(_row_value(row, "collector_number") or ""))
    products = conn.execute(
        """
        SELECT url, name, expansion, card_id, matched, listing_image_url
        FROM cardmarket_expansion_products
        WHERE card_id = ? AND matched = 1
        ORDER BY url
        """,
        (card_id,),
    ).fetchall()
    by_expansion: dict[str, list[Any]] = {}
    for item in products:
        coded = listing_set_collector(str(item["name"] or ""))
        expansion = str(item["expansion"] or "").strip().lower()
        if not expansion or coded is None or _collector_key(coded[1]) != card_number:
            continue
        by_expansion.setdefault(expansion, []).append(item)
    kept = [item for group in by_expansion.values() if len(group) >= 2 for item in group]
    if len(kept) < 2:
        return []
    return [variant_record(item) for item in kept]


def _merge_variants(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            url = str(item.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            merged.append(item)
    return merged


def _finish_variants(
    conn: sqlite3.Connection,
    row: Any,
    variants: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged = _merge_variants(
        variants,
        linked_same_print_variants(conn, row),
        linked_same_listing_variants(conn, row),
    )
    return merged if len(merged) >= 2 else []


def _variants_share_sku(variants: list[dict[str, Any]]) -> bool:
    keys = {product_sku_key(str(item.get("url") or "")) for item in variants}
    return len(keys) == 1 and None not in keys


def _same_card_finishes(variants: list[dict[str, Any]], card_id: str) -> bool:
    """True when every listing in the group is already this catalogue card."""
    if not card_id:
        return False
    owners = {str(item.get("card_id") or "").strip() for item in variants}
    return owners == {card_id}


def variants_for_key(
    conn: sqlite3.Connection,
    key: tuple[str, str, str],
    *,
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] | None = None,
    owners: dict[str, sqlite3.Row] | None = None,
) -> list[dict[str, Any]]:
    grouped = groups if groups is not None else grouped_expansion_skus(conn)
    if owners is None:
        owners = {
            str(row["cardmarket_url"] or ""): row
            for row in conn.execute(
                """
                SELECT id, variants_json, cardmarket_url
                FROM cards
                WHERE cardmarket_url IS NOT NULL AND TRIM(cardmarket_url) != ''
                """
            ).fetchall()
        }
    variants: list[dict[str, Any]] = []
    for row in grouped.get(key, []):
        url = str(row["url"] or "")
        variants.append(variant_record(row, owners.get(url)))
    return variants


def _card_owners(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        str(row["cardmarket_url"] or ""): row
        for row in conn.execute(
            """
            SELECT id, variants_json, cardmarket_url
            FROM cards
            WHERE cardmarket_url IS NOT NULL AND TRIM(cardmarket_url) != ''
            """
        ).fetchall()
    }


def _identity_filtered_products(row: Any, products: list[Any]) -> list[Any]:
    primary = str(_row_value(row, "cardmarket_url") or "")
    anchor = next((item for item in products if str(item["url"]) == primary), None)
    title = (listing_product_title(str(anchor["name"] or "")) if anchor is not None
             else str(_row_value(row, "name") or ""))

    def identity(value: str) -> str:
        return _title_key(re.sub(r"\s+cosmos[- ]holo$", "", value, flags=re.I))

    wanted = identity(title)
    if not wanted:
        return []
    return [item for item in products
            if identity(listing_product_title(str(item["name"] or ""))) == wanted]


def variants_for_row(
    conn: sqlite3.Connection,
    row: Any,
    *,
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] | None = None,
    owners: dict[str, sqlite3.Row] | None = None,
) -> list[dict[str, Any]]:
    """Listings saved on this catalogue card.

    A shared number at the end of another address is not a variant. Two finishes
    appear together only after both URLs are stored on this card.
    """
    del groups, owners
    card_id = str(_row_value(row, "id") or "").strip()
    if not card_id:
        return []
    products = conn.execute(
        """
        SELECT url, name, expansion, card_id, matched, listing_image_url
        FROM cardmarket_expansion_products
        WHERE card_id = ? AND matched = 1
        ORDER BY url
        """,
        (card_id,),
    ).fetchall()
    # Stored ownership is necessary but not sufficient: an erroneous imported
    # owner must not turn a different Pokemon into a selectable finish. Use the
    # existing primary listing's title for Japanese names, without a network
    # translation or learning aliases from the suspect sibling itself.
    valid = _identity_filtered_products(row, products) if len(products) >= 2 else []
    listed = [variant_record(item) for item in valid] if len(valid) >= 2 else []
    patterns = _pattern_variants(conn, row, card_id)
    if not patterns:
        return listed
    # The card's own listing comes first: the plain card (and its plain
    # reverse holo, where there is one), then each pattern.
    if not listed:
        listed = [{**main, "label": "Normal"} for main in _main_listing(conn, row, products)]
    return [*listed, *patterns] if listed else []


def _pattern_variants(conn: sqlite3.Connection, row: Any, card_id: str) -> list[dict[str, Any]]:
    from app.config import get_settings
    from app.pattern_products import variants

    if not get_settings().pattern_versions:
        return []
    return variants(conn, card_id)


def _main_listing(conn: sqlite3.Connection, row: Any, products: list[Any]) -> list[dict[str, Any]]:
    """The card's own Cardmarket listing as a version record."""
    url = str(_row_value(row, "cardmarket_url") or "").strip()
    if not url:
        return []
    own = next((item for item in products if str(item["url"]) == url), None)
    if own is None:
        own = conn.execute(
            "SELECT url, name, expansion, card_id, matched, listing_image_url "
            "FROM cardmarket_expansion_products WHERE url = ?", (url,),
        ).fetchone()
    if own is not None:
        return [variant_record(own)]
    return [{"url": url, "slug": product_slug(url), "label": "", "card_id": str(_row_value(row, "id"))}]


def apply_variants_to_candidate(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    *,
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] | None = None,
    owners: dict[str, sqlite3.Row] | None = None,
) -> None:
    card_id = str(item.get("card_id") or "")
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    from app.price_sources import trend_for_url

    variants = (
        variants_for_row(conn, row, groups=groups, owners=owners)
        if row is not None
        else []
    )
    # Each version with its own price file trend, as GET /cards/{id} sends
    # them: a scan answered here prices every version the app offers.
    item["cardmarket_variants"] = [
        {**variant, "trend": trend_for_url(conn, variant.get("url"))} for variant in variants
    ]


def _clear_auto_product_url(conn: sqlite3.Connection, card_id: str, url: str) -> None:
    conn.execute(
        """
        UPDATE cards
        SET cardmarket_url = NULL,
            cardmarket_verified = 0,
            cardmarket_provenance = NULL,
            cardmarket_verified_at = NULL
        WHERE id = ?
        """,
        (card_id,),
    )
    conn.execute(
        """
        UPDATE cardmarket_expansion_products
        SET card_id = NULL, matched = 0
        WHERE url = ?
        """,
        (url,),
    )


def clear_ambiguous_auto_links(conn: sqlite3.Connection) -> int:
    """Drop an automatic URL while another listing of that number is unassigned.

    Listings stored on a card are left in place, including when a different card
    owns another address that ends in the same number.
    """
    groups = grouped_expansion_skus(conn)
    ambiguous = {key for key, rows in groups.items() if len(rows) >= 2}
    if not ambiguous:
        return 0
    cleared = 0
    rows = conn.execute(
        """
        SELECT id, cardmarket_url, cardmarket_provenance
        FROM cards
        WHERE cardmarket_url IS NOT NULL AND TRIM(cardmarket_url) != ''
        """
    ).fetchall()
    for row in rows:
        url = str(row["cardmarket_url"] or "")
        key = product_sku_key(url)
        provenance = str(row["cardmarket_provenance"] or "")
        if (
            key not in ambiguous
            or provenance in _PROTECTED_PROVENANCE
            or provenance == JA_COLLECTOR_PROVENANCE
        ):
            continue
        owners = {str(item["card_id"] or "").strip() for item in groups[key]}
        if "" not in owners or owners == {str(row["id"])}:
            continue
        _clear_auto_product_url(conn, str(row["id"]), url)
        cleared += 1
    return cleared


def _products_by_number(conn: sqlite3.Connection) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for row in conn.execute("SELECT url FROM cardmarket_expansion_products"):
        url = str(row["url"] or "")
        coded = singles_code_and_number(url)
        if coded:
            grouped.setdefault(coded[1], []).append(url)
    return grouped


def _has_own_set_listing(
    row: Any, current: str, products_by_number: dict[str, list[str]]
) -> bool:
    """True when the card's own expansion lists this name and number."""
    name = latin_name_slug(str(row["name"] or ""))
    number = _collector_number_key(str(row["collector_number"] or ""))
    if not name or number is None:
        return False
    for url in products_by_number.get(number, []):
        if url == current or not name_fits_product_slug(name, product_slug(url)):
            continue
        if set_fits_expansion(
            str(row["set_id"] or ""),
            str(row["set_name"] or ""),
            _expansion_from_url(url),
            strict=True,
        ):
            return True
    return False


def clear_mismatched_auto_links(conn: sqlite3.Connection) -> int:
    """Drop helper-expansion URLs that are a different language set or a wrong name.

    A URL from a related expansion (Pokemon-GO-Enhanced-Expansion-Pack for
    Pokemon GO) is dropped too when the card's own expansion lists the card.
    """
    cleared = 0
    products_by_number = _products_by_number(conn)
    rows = conn.execute(
        """
        SELECT id, name, set_id, set_name, collector_number, cardmarket_url,
               cardmarket_provenance
        FROM cards
        WHERE cardmarket_url IS NOT NULL AND TRIM(cardmarket_url) != ''
        """
    ).fetchall()
    for row in rows:
        provenance = str(row["cardmarket_provenance"] or "")
        if (
            provenance in _PROTECTED_PROVENANCE
            or provenance == JA_COLLECTOR_PROVENANCE
            or provenance != "helper-expansion"
        ):
            continue
        url = str(row["cardmarket_url"] or "")
        expansion = _expansion_from_url(url)
        name_ok = name_fits_product_slug(
            latin_name_slug(str(row["name"] or "")),
            product_slug(url),
        )
        set_ok = set_fits_expansion(
            str(row["set_id"] or ""),
            str(row["set_name"] or ""),
            expansion,
        )
        if name_ok and set_ok:
            own_set = set_fits_expansion(
                str(row["set_id"] or ""),
                str(row["set_name"] or ""),
                expansion,
                strict=True,
            )
            if own_set or not _has_own_set_listing(row, url, products_by_number):
                continue
        _clear_auto_product_url(conn, str(row["id"]), url)
        cleared += 1
    return cleared


def resolve_variant_choice(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    scanned_card_id: str,
    url: str,
) -> dict[str, Any]:
    """Map a user-picked listing onto the owning extra, or Save onto the scanned print.

    If several SKUs share the identity and none is owned yet, store the choice on the
    scan only so a metal/UPC listing cannot overwrite the pack print.
    """
    product = normalize_product_url(url) or url
    if not is_verified_singles_url(product):
        raise MappingError("Need a Cardmarket Singles product URL")
    owner = conn.execute(
        """
        SELECT id, name, language FROM cards
        WHERE cardmarket_url = ?
        """,
        (product,),
    ).fetchone()
    if owner is not None:
        scanned = conn.execute(
            "SELECT name,language FROM cards WHERE id=?", (scanned_card_id,),
        ).fetchone()
        def normalized_name(card: Any) -> str:
            return unicodedata.normalize("NFKC", str(card["name"] or "")).strip().casefold()
        if (scanned is None or not normalized_name(scanned)
                or normalized_name(owner) != normalized_name(scanned)
                or str(owner["language"] or "") != str(scanned["language"] or "")):
            raise MappingError("Listing owner identity disagrees with the confirmed card", status_code=409)
        return {
            "card_id": str(owner["id"]),
            "url": product,
            "mapped": False,
        }
    # Cloud catalogues only permit explicit, identity-checked links. Do this
    # before the legacy unowned-group shortcut used by editable catalogues.
    if getattr(conn, "catalogue_readonly", False):
        linked = conn.execute(
            "SELECT card_id FROM cardmarket_expansion_products WHERE url = ? AND card_id = ? AND matched = 1",
            (product, scanned_card_id),
        ).fetchone()
        if linked is None:
            raise MappingError("Listing is not linked in the read-only catalogue", status_code=409)
        scanned = conn.execute("SELECT * FROM cards WHERE id=?", (scanned_card_id,)).fetchone()
        products = conn.execute(
            "SELECT url,name FROM cardmarket_expansion_products WHERE card_id=? AND matched=1",
            (scanned_card_id,),
        ).fetchall()
        valid = _identity_filtered_products(scanned, products) if scanned is not None else []
        if product not in {str(item["url"]) for item in valid}:
            raise MappingError("Listing identity disagrees with the catalogue card", status_code=409)
        return {"card_id": scanned_card_id, "url": product, "mapped": False}
    key = product_sku_key(product)
    grouped = grouped_expansion_skus(conn)
    group = grouped.get(key, []) if key is not None else []
    owners = _card_owners(conn)
    sibling_owned = any(
        owners.get(str(row["url"] or "")) is not None
        and str(row["url"] or "") != product
        for row in group
    )
    if len(group) >= 2 and not sibling_owned:
        return {
            "card_id": scanned_card_id,
            "url": product,
            "mapped": False,
        }
    mapped = map_card_product(
        conn,
        data_dir,
        scanned_card_id,
        product,
        provenance="helper-map",
    )
    return {
        "card_id": str(mapped["card_id"]),
        "url": product,
        "mapped": True,
    }


def unmatched_cards_by_collector(
    conn: sqlite3.Connection,
) -> dict[str, list[sqlite3.Row]]:
    grouped: dict[str, list[sqlite3.Row]] = {}
    rows = conn.execute(
        """
        SELECT * FROM cards
        WHERE cardmarket_verified = 0
           OR cardmarket_url IS NULL
           OR cardmarket_url = ''
        """
    ).fetchall()
    for row in rows:
        number = collector_digits(str(row["collector_number"] or "")).lstrip("0") or "0"
        grouped.setdefault(number, []).append(row)
    return grouped


def unmatched_cards_by_name(
    conn: sqlite3.Connection,
) -> dict[str, list[sqlite3.Row]]:
    grouped: dict[str, list[sqlite3.Row]] = {}
    rows = conn.execute(
        """
        SELECT * FROM cards
        WHERE cardmarket_verified = 0
           OR cardmarket_url IS NULL
           OR cardmarket_url = ''
        """
    ).fetchall()
    for row in rows:
        name = latin_name_slug(str(row["name"] or ""))
        if name:
            grouped.setdefault(name, []).append(row)
    return grouped


def _drop_indexed_card(
    cards_by_number: dict[str, list[sqlite3.Row]], card_id: str, number: str
) -> None:
    bucket = cards_by_number.get(number)
    if not bucket:
        return
    cards_by_number[number] = [row for row in bucket if str(row["id"]) != card_id]


def _drop_indexed_name(
    cards_by_name: dict[str, list[sqlite3.Row]], card_id: str, name_slug: str | None
) -> None:
    if not name_slug:
        return
    bucket = cards_by_name.get(name_slug)
    if not bucket:
        return
    cards_by_name[name_slug] = [row for row in bucket if str(row["id"]) != card_id]


def _unique_card_for_uncoded_product(
    conn: sqlite3.Connection,
    product: str,
    *,
    cards_by_name: dict[str, list[sqlite3.Row]] | None = None,
) -> sqlite3.Row | None:
    expansion_slug = _expansion_from_url(product).lower()
    path = product_slug(product).lower()
    if not expansion_slug or not path or latin_name_slug(path) != path:
        return None
    if cards_by_name is not None:
        rows = cards_by_name.get(path, [])
    else:
        rows = [
            row
            for row in conn.execute(
                """
                SELECT * FROM cards
                WHERE cardmarket_verified = 0
                   OR cardmarket_url IS NULL
                   OR cardmarket_url = ''
                """
            ).fetchall()
            if latin_name_slug(str(row["name"] or "")) == path
        ]
    hits = [
        row
        for row in rows
        if set_fits_expansion(
            str(row["set_id"] or ""),
            str(row["set_name"] or ""),
            expansion_slug,
            strict=True,
        )
    ]
    if len(hits) != 1:
        return None
    return hits[0]


def _unique_card_for_product(
    conn: sqlite3.Connection,
    url: str,
    name_hint: str = "",
    *,
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] | None = None,
    cards_by_number: dict[str, list[sqlite3.Row]] | None = None,
    cards_by_name: dict[str, list[sqlite3.Row]] | None = None,
    strict: bool = False,
) -> sqlite3.Row | None:
    del name_hint
    product = normalize_product_url(url) or url
    if not is_verified_singles_url(product):
        return None
    key = product_sku_key(product)
    if key is None:
        return _unique_card_for_uncoded_product(
            conn, product, cards_by_name=cards_by_name
        )
    grouped = groups if groups is not None else grouped_expansion_skus(conn)
    if len(grouped.get(key, [])) >= 2:
        return None
    coded = singles_code_and_number(product)
    if not coded:
        return None
    _code, number = coded
    expansion_slug = key[0]
    product_path = product_slug(product).lower()
    slug_number = str(number).lstrip("0") or "0"
    if not product_path or not slug_number:
        return None
    hits: list[sqlite3.Row] = []
    rows = (
        cards_by_number.get(slug_number, [])
        if cards_by_number is not None
        else conn.execute(
            """
            SELECT * FROM cards
            WHERE cardmarket_verified = 0
               OR cardmarket_url IS NULL
               OR cardmarket_url = ''
            """
        ).fetchall()
    )
    for row in rows:
        card_name = latin_name_slug(str(row["name"] or ""))
        if not name_fits_product_slug(card_name, product_path):
            continue
        card_number = collector_digits(str(row["collector_number"] or "")).lstrip(
            "0"
        ) or "0"
        if card_number != slug_number:
            continue
        if not set_fits_expansion(
            str(row["set_id"] or ""),
            str(row["set_name"] or ""),
            expansion_slug,
            strict=strict,
        ):
            continue
        hits.append(row)
    if len(hits) != 1:
        return None
    return hits[0]


def _touch_expansion_crawl(
    conn: sqlite3.Connection,
    *,
    expansion: str = "",
    expansion_id: str = "",
    complete: bool = False,
) -> None:
    slug = str(expansion or "").strip()
    ident = str(expansion_id or "").strip()
    keys = [key for key in (ident, slug) if key]
    if not keys:
        return
    stamp = datetime_now()
    products = 0
    if slug:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM cardmarket_expansion_products WHERE expansion = ?",
            (slug,),
        ).fetchone()
        products = int(row["n"] if row is not None else 0)
    for key in keys:
        conn.execute(
            """
            INSERT INTO cardmarket_expansion_crawls (
                key, expansion, expansion_id, products, complete, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                expansion = COALESCE(NULLIF(excluded.expansion, ''), cardmarket_expansion_crawls.expansion),
                expansion_id = COALESCE(NULLIF(excluded.expansion_id, ''), cardmarket_expansion_crawls.expansion_id),
                products = MAX(cardmarket_expansion_crawls.products, excluded.products),
                complete = CASE
                    WHEN excluded.complete > 0 THEN 1
                    ELSE cardmarket_expansion_crawls.complete
                END,
                updated_at = excluded.updated_at
            """,
            (key, slug, ident, products, 1 if complete else 0, stamp),
        )


def _backfill_expansion_crawls(conn: sqlite3.Connection) -> None:
    grouped = conn.execute(
        """
        SELECT expansion, COUNT(*) AS products, MAX(rowid) AS last_row
        FROM cardmarket_expansion_products
        WHERE expansion IS NOT NULL AND TRIM(expansion) != ''
        GROUP BY expansion
        """
    ).fetchall()
    if not grouped:
        return
    latest = max(grouped, key=lambda row: int(row["last_row"] or 0))
    latest_slug = str(latest["expansion"] or "")
    for row in grouped:
        slug = str(row["expansion"] or "")
        if not slug:
            continue
        marked = conn.execute(
            "SELECT complete FROM cardmarket_expansion_crawls WHERE key = ?",
            (slug,),
        ).fetchone()
        already_done = bool(marked["complete"]) if marked is not None else False
        done = already_done or slug != latest_slug
        _touch_expansion_crawl(conn, expansion=slug, complete=done)
    conn.commit()


def list_expansion_crawls(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    _backfill_expansion_crawls(conn)
    rows = conn.execute(
        """
        SELECT key, expansion, expansion_id, products, complete, updated_at
        FROM cardmarket_expansion_crawls
        ORDER BY updated_at DESC
        """
    ).fetchall()
    return [
        {
            "key": str(row["key"] or ""),
            "expansion": str(row["expansion"] or ""),
            "expansion_id": str(row["expansion_id"] or ""),
            "products": int(row["products"] or 0),
            "complete": bool(row["complete"]),
            "updated_at": str(row["updated_at"] or ""),
        }
        for row in rows
    ]


def mark_expansion_complete(
    conn: sqlite3.Connection,
    *,
    expansion: str = "",
    expansion_id: str = "",
    page_url: str = "",
) -> dict[str, Any]:
    slug = str(expansion or "").strip() or _expansion_from_url(page_url)
    ident = str(expansion_id or "").strip()
    url_slug = _expansion_from_url(page_url)
    _touch_expansion_crawl(conn, expansion=slug, expansion_id=ident, complete=True)
    if url_slug and url_slug != slug:
        _touch_expansion_crawl(conn, expansion=url_slug, expansion_id=ident, complete=True)
    conn.commit()
    return {
        "expansion": slug,
        "expansion_id": ident,
        "complete": True,
        "stored": 0,
        "linked": 0,
        "unmatched": 0,
        "products": 0,
        "source": "crawl",
    }


def import_expansion_products(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    page_url: str,
    products: list[dict[str, Any]],
    source: str = "page",
    replace: bool = False,
) -> dict[str, Any]:
    stamp = datetime_now()
    expansion = _expansion_from_url(page_url)
    stored_n = 0
    linked: list[dict[str, str]] = []
    unmatched: list[str] = []
    seen: set[str] = set()
    for item in products:
        raw = item.get("url") if isinstance(item, dict) else item
        name = str(item.get("name") or "") if isinstance(item, dict) else ""
        product = normalize_product_url(str(raw or ""))
        if not product or product in seen or not is_verified_singles_url(product):
            continue
        seen.add(product)
        if not expansion:
            expansion = _expansion_from_url(product)
        row = _unique_card_for_product(conn, product, name)
        card_id = str(row["id"]) if row is not None else None
        matched = 0
        if row is not None:
            map_card_product(
                conn,
                data_dir,
                card_id or "",
                product,
                provenance="helper-expansion",
                commit=False,
            )
            matched = 1
            linked.append({"card_id": card_id or "", "url": product})
        else:
            unmatched.append(product)
        conn.execute(
            """
            INSERT INTO cardmarket_expansion_products (
                url, expansion, name, source, page_url, card_id, matched, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                expansion = excluded.expansion,
                name = COALESCE(excluded.name, cardmarket_expansion_products.name),
                source = excluded.source,
                page_url = excluded.page_url,
                card_id = COALESCE(excluded.card_id, cardmarket_expansion_products.card_id),
                matched = CASE
                    WHEN excluded.matched > cardmarket_expansion_products.matched
                    THEN excluded.matched
                    ELSE cardmarket_expansion_products.matched
                END,
                imported_at = excluded.imported_at
            """,
            (
                product,
                expansion,
                name,
                source if source in {"page", "crawl"} else "page",
                normalize_product_url(page_url) or page_url,
                card_id,
                matched,
                stamp,
            ),
        )
        stored_n += 1
    removed = 0
    if replace and expansion and seen:
        for row in conn.execute(
            "SELECT url FROM cardmarket_expansion_products WHERE expansion = ?",
            (expansion,),
        ).fetchall():
            url = str(row["url"] or "")
            if url and url not in seen:
                conn.execute("DELETE FROM cardmarket_expansion_products WHERE url = ?", (url,))
                removed += 1
    _touch_expansion_crawl(conn, expansion=expansion or "", complete=bool(replace and seen))
    clear_ambiguous_auto_links(conn)
    conn.commit()
    dump_dir = Path(data_dir) / "expansion-imports"
    dump_dir.mkdir(parents=True, exist_ok=True)
    dump_path = dump_dir / f"{expansion or 'set'}-{source}-{stamp.replace(':', '').replace('+', '')}.json"
    dump_path.write_text(
        json.dumps(
            {
                "page_url": page_url,
                "source": source,
                "expansion": expansion,
                "imported_at": stamp,
                "products": list(seen),
                "linked": linked,
                "unmatched": unmatched,
            },
            indent=2,
        )
        + "\n"
    )
    return {
        "expansion": expansion,
        "source": source,
        "products": len(seen),
        "stored": stored_n,
        "linked": len(linked),
        "unmatched": len(unmatched),
        "links": linked,
        "unmatched_urls": unmatched[:20],
        "removed": removed,
        "replaced": bool(replace and seen),
        "dump": str(dump_path),
    }


def expansion_imports_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "expansion-imports"


def ingest_expansion_dumps(conn: sqlite3.Connection, data_dir: Path) -> int:
    dump_dir = expansion_imports_dir(data_dir)
    if not dump_dir.is_dir():
        return 0
    added = 0
    for path in sorted(dump_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        page_url = str(payload.get("page_url") or "")
        source = str(payload.get("source") or "page")
        if source not in {"page", "crawl"}:
            source = "page"
        expansion = str(payload.get("expansion") or _expansion_from_url(page_url))
        imported_at = str(payload.get("imported_at") or datetime_now())
        for item in payload.get("products") or []:
            if isinstance(item, dict):
                raw = item.get("url")
                name = str(item.get("name") or "")
            else:
                raw = item
                name = ""
            product = normalize_product_url(str(raw or ""))
            if not product or not is_verified_singles_url(product):
                continue
            if not expansion:
                expansion = _expansion_from_url(product)
            cursor = conn.execute(
                """
                INSERT INTO cardmarket_expansion_products (
                    url, expansion, name, source, page_url, card_id, matched, imported_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 0, ?)
                ON CONFLICT(url) DO NOTHING
                """,
                (
                    product,
                    expansion,
                    name,
                    source,
                    normalize_product_url(page_url) or page_url,
                    imported_at,
                ),
            )
            added += int(cursor.rowcount or 0)
    return added


def link_stored_expansion_products(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    codes: set[str] | frozenset[str] | None = None,
) -> dict[str, int]:
    wanted = {code.upper() for code in codes} if codes is not None else None
    rows = conn.execute(
        """
        SELECT url, name
        FROM cardmarket_expansion_products
        WHERE matched = 0 OR card_id IS NULL OR card_id = ''
        ORDER BY url
        """
    ).fetchall()
    print(f"unique-link unmatched products {len(rows)}", flush=True)
    groups = grouped_expansion_skus(conn)
    cards_by_number = unmatched_cards_by_collector(conn)
    cards_by_name = unmatched_cards_by_name(conn)
    linked = 0
    unmatched = 0
    skipped_variants = 0
    considered = 0
    candidates: list[tuple[str, str, tuple[str, str] | None]] = []
    for row in rows:
        url = str(row["url"] or "")
        coded = singles_code_and_number(url)
        if wanted is not None and (
            coded is None or coded[0].upper() not in wanted
        ):
            continue
        considered += 1
        key = product_sku_key(url)
        if key is not None and len(groups.get(key, [])) >= 2:
            skipped_variants += 1
            unmatched += 1
            continue
        candidates.append((url, str(row["name"] or ""), coded))
    # A product in the card's own expansion goes first. Only then may a card
    # take a listing from a related expansion (EX-Deoxys for Deoxys), so
    # Base-Set-2 never takes a Base Set card whose own listing is unclaimed.
    pending = candidates
    for strict in (True, False):
        left: list[tuple[str, str, tuple[str, str] | None]] = []
        for url, name, coded in pending:
            hit = _unique_card_for_product(
                conn,
                url,
                name,
                groups=groups,
                cards_by_number=cards_by_number,
                cards_by_name=cards_by_name,
                strict=strict,
            )
            if hit is None:
                left.append((url, name, coded))
                continue
            card_id = str(hit["id"])
            map_card_product(
                conn,
                data_dir,
                card_id,
                url,
                provenance="helper-expansion",
                commit=False,
            )
            conn.execute(
                """
                UPDATE cardmarket_expansion_products
                SET card_id = ?, matched = 1
                WHERE url = ?
                """,
                (card_id, url),
            )
            number = coded[1] if coded else collector_digits(
                str(hit["collector_number"] or "")
            )
            _drop_indexed_card(cards_by_number, card_id, str(number).lstrip("0") or "0")
            _drop_indexed_name(cards_by_name, card_id, latin_name_slug(str(hit["name"] or "")))
            linked += 1
        pending = left
    unmatched += len(pending)
    print(
        f"  done considered {considered}, linked {linked}, "
        f"variant-sku skipped {skipped_variants}",
        flush=True,
    )
    return {
        "linked": linked,
        "unmatched": unmatched,
        "skipped_variants": skipped_variants,
        "considered": considered,
    }


def _collector_number_key(value: str) -> str | None:
    digits = collector_digits(value)
    if not digits:
        return None
    return digits.lstrip("0") or "0"


def link_named_set_collectors(conn: sqlite3.Connection) -> dict[str, int]:
    """Link a product when its label names one card in that set and number.

    Leading zeros do not matter, so listing 002 can attach to collector 2.
    The name has to agree too: Aerodactyl 056 must not attach to Tyranitar 56.
    The Cardmarket expansion must be that catalogue set. A shared code such as
    XY10 must not attach a Japanese Awakening Psychic King listing to English
    Fates Collide. An existing Cardmarket URL on the card is left as it is.
    """
    cards_by_key: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in conn.execute(
        """
        SELECT id, name, set_id, set_name, collector_number, cardmarket_url,
               cardmarket_provenance
        FROM cards
        """
    ):
        number = _collector_number_key(str(row["collector_number"] or ""))
        set_id = str(row["set_id"] or "").strip().lower()
        if number is None or not set_id:
            continue
        cards_by_key.setdefault((set_id, number), []).append(row)

    grouped: dict[str, list[sqlite3.Row]] = {}
    skipped = 0
    products = conn.execute(
        """
        SELECT url, name, expansion
        FROM cardmarket_expansion_products
        WHERE matched = 0 OR card_id IS NULL OR card_id = ''
        ORDER BY url
        """
    ).fetchall()
    for product in products:
        parsed = listing_set_collector(str(product["name"] or ""))
        if parsed is None:
            skipped += 1
            continue
        set_id, collector = parsed
        number = _collector_number_key(collector)
        if number is None:
            skipped += 1
            continue
        hits = cards_by_key.get((set_id.lower(), number), [])
        expansion = str(product["expansion"] or "")
        title = _title_key(listing_product_title(str(product["name"] or "")))
        named = [
            row
            for row in hits
            if _title_key(str(row["name"] or "")) == title
            and set_fits_expansion(
                str(row["set_id"] or ""),
                str(row["set_name"] or ""),
                expansion,
                strict=True,
            )
        ]
        if len(named) != 1 or not title:
            skipped += 1
            continue
        grouped.setdefault(str(named[0]["id"]), []).append(product)

    linked = 0
    urls_written = 0
    for card_id, matches in grouped.items():
        card = conn.execute(
            """
            SELECT cardmarket_url, cardmarket_provenance
            FROM cards WHERE id = ?
            """,
            (card_id,),
        ).fetchone()
        if card is None:
            continue
        current = str(card["cardmarket_url"] or "").strip()
        provenance = str(card["cardmarket_provenance"] or "")
        urls = [
            normalize_product_url(str(row["url"] or "")) or str(row["url"] or "")
            for row in matches
        ]
        for url in urls:
            conn.execute(
                """
                UPDATE cardmarket_expansion_products
                SET card_id = ?, matched = 1
                WHERE url = ?
                """,
                (card_id, url),
            )
            linked += 1
        if not current and urls and provenance not in _PROTECTED_PROVENANCE:
            conn.execute(
                """
                UPDATE cards
                SET cardmarket_url = ?,
                    cardmarket_verified = 1,
                    cardmarket_provenance = ?,
                    cardmarket_verified_at = ?
                WHERE id = ?
                """,
                (
                    sorted(urls)[0],
                    SET_COLLECTOR_NAME_PROVENANCE,
                    datetime_now(),
                    card_id,
                ),
            )
            urls_written += 1
    print(
        f"named-set linked {linked}, urls {urls_written}, skipped {skipped}",
        flush=True,
    )
    return {"linked": linked, "urls_written": urls_written, "skipped": skipped}


def link_japanese_listing_codes(
    conn: sqlite3.Connection,
    data_dir: Path,
) -> dict[str, int]:
    """Attach unique (set collector) Singles URLs to Japanese prints only."""
    ja_by_key: dict[tuple[str, str], list[sqlite3.Row]] = {}
    rows = conn.execute(
        """
        SELECT id, name, set_id, collector_number, language,
               cardmarket_url, cardmarket_provenance, cardmarket_verified
        FROM cards
        WHERE language = 'ja' AND id LIKE 'ja:%'
        """
    ).fetchall()
    for row in rows:
        set_id = str(row["set_id"] or "").strip()
        collector = str(row["collector_number"] or "").strip()
        if not set_id or not collector:
            continue
        ja_by_key.setdefault((set_id.lower(), collector), []).append(row)

    products_by_key: dict[tuple[str, str], list[sqlite3.Row]] = {}
    products = conn.execute(
        """
        SELECT url, name, card_id, matched
        FROM cardmarket_expansion_products
        WHERE matched = 0 OR card_id IS NULL OR card_id = ''
        ORDER BY url
        """
    ).fetchall()
    skipped = 0
    for product in products:
        url = str(product["url"] or "")
        if not is_verified_singles_url(url):
            skipped += 1
            continue
        parsed = listing_set_collector(str(product["name"] or ""))
        if parsed is None:
            skipped += 1
            continue
        set_id, collector = parsed
        products_by_key.setdefault((set_id.lower(), collector), []).append(product)

    aliases = ja_listing_title_aliases(conn)
    linked = 0
    replaced = 0
    already = 0
    ambiguous = 0
    title_linked = 0
    for key, candidates in products_by_key.items():
        cards = ja_by_key.get(key, [])
        if len(cards) != 1:
            if cards and candidates:
                ambiguous += 1
            continue
        card = cards[0]
        used_title = False
        if len(candidates) == 1:
            product = candidates[0]
        else:
            product = pick_ja_listing_by_title(
                str(card["name"] or ""), candidates, aliases
            )
            if product is None:
                ambiguous += 1
                continue
            used_title = True
        url = normalize_product_url(str(product["url"] or "")) or str(product["url"] or "")
        provenance = str(card["cardmarket_provenance"] or "")
        if provenance in _PROTECTED_PROVENANCE:
            skipped += 1
            continue
        current = str(card["cardmarket_url"] or "").strip()
        if (
            provenance == JA_COLLECTOR_PROVENANCE
            and current
            and current != url
        ):
            skipped += 1
            continue
        if current == url:
            conn.execute(
                """
                UPDATE cardmarket_expansion_products
                SET card_id = ?, matched = 1
                WHERE url = ?
                """,
                (str(card["id"]), url),
            )
            already += 1
            continue
        if current:
            conn.execute(
                """
                UPDATE cardmarket_expansion_products
                SET card_id = NULL, matched = 0
                WHERE url = ?
                  AND (card_id = ? OR card_id IS NULL OR card_id = '')
                """,
                (current, str(card["id"])),
            )
            replaced += 1
        conn.execute(
            """
            UPDATE cards
            SET cardmarket_url = ?,
                cardmarket_verified = 1,
                cardmarket_provenance = ?,
                cardmarket_verified_at = ?
            WHERE id = ?
            """,
            (url, JA_COLLECTOR_PROVENANCE, datetime_now(), str(card["id"])),
        )
        conn.execute(
            """
            UPDATE cardmarket_expansion_products
            SET card_id = ?, matched = 1
            WHERE url = ?
            """,
            (str(card["id"]), url),
        )
        linked += 1
        if used_title:
            title_linked += 1
    print(
        f"ja-collector linked {linked}, replaced {replaced}, "
        f"already {already}, ambiguous {ambiguous}, skipped {skipped}, "
        f"title-matched {title_linked}",
        flush=True,
    )
    return {
        "linked": linked,
        "replaced": replaced,
        "already": already,
        "ambiguous": ambiguous,
        "skipped": skipped,
        "title_linked": title_linked,
    }


def prune_cleared_helper_maps(conn: sqlite3.Connection, data_dir: Path) -> int:
    """Forget stored helper-expansion links the catalogue no longer carries.

    Without this a link dropped as mismatched comes back on the next start,
    since startup re-applies every stored link.
    """
    stored = _read_helper_maps(data_dir)
    if not stored:
        return 0
    kept: dict[str, dict[str, Any]] = {}
    for card_id, item in stored.items():
        if str(item.get("provenance") or "") == "helper-expansion":
            row = conn.execute(
                "SELECT cardmarket_url FROM cards WHERE id = ?", (card_id,)
            ).fetchone()
            url = normalize_product_url(
                str(item.get("cardmarket_url") or item.get("url") or "")
            )
            if row is not None and str(row["cardmarket_url"] or "") != url:
                continue
        kept[card_id] = item
    dropped = len(stored) - len(kept)
    if dropped:
        _write_helper_maps(data_dir, kept)
    return dropped


def apply_cardmarket_links(
    conn: sqlite3.Connection,
    data_dir: Path,
    *,
    codes: set[str] | frozenset[str] | None = None,
) -> dict[str, int]:
    """Write helper maps and stored set-list URLs onto catalogue cards."""
    dumps = ingest_expansion_dumps(conn, data_dir)
    maps = apply_helper_maps(conn, data_dir)
    mismatched = clear_mismatched_auto_links(conn)
    expansion = link_stored_expansion_products(conn, data_dir, codes=codes)
    cleared = clear_ambiguous_auto_links(conn)
    ja_codes = link_japanese_listing_codes(conn, data_dir)
    named = link_named_set_collectors(conn)
    pruned = prune_cleared_helper_maps(conn, data_dir)
    conn.commit()
    return {
        "dumps": dumps,
        "helper_maps": maps,
        "expansion_linked": expansion["linked"],
        "expansion_unmatched": expansion["unmatched"],
        "skipped_variants": expansion["skipped_variants"],
        "considered": expansion["considered"],
        "mismatched_cleared": mismatched,
        "ambiguous_cleared": cleared,
        "ja_collector_linked": ja_codes["linked"],
        "ja_collector_replaced": ja_codes["replaced"],
        "named_set_linked": named["linked"],
        "named_set_urls": named["urls_written"],
        "helper_maps_pruned": pruned,
    }


def _decode_prices(raw: Any) -> list[dict[str, Any]]:
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return []
    return payload if isinstance(payload, list) else []


_SAMPLE_FILTERS = (
    "isFirstEd",
    "isReverseHolo",
    "isSigned",
    "language",
    "minCondition",
    "sellerCountry",
)
EMPTY_CONFIRM_SECONDS = 15 * 60


def sample_key(url: str | None, filters: dict[str, str] | None = None) -> str | None:
    """Product URL plus the listing filters that change the offer table.

    Unfiltered requests stay on the bare URL, so an older snapshot is not
    reused as a live price for a different language or condition.
    """
    base = normalize_product_url(url)
    if not base:
        return None
    chosen: dict[str, str] = {}
    for key, value in parse_qsl(urlparse(url or "").query, keep_blank_values=False):
        if key in _SAMPLE_FILTERS and value:
            chosen[key] = value
    for key, value in (filters or {}).items():
        text = str(value or "").strip()
        if key in _SAMPLE_FILTERS and text:
            chosen[key] = text
    if not chosen:
        return base
    return f"{base}?{urlencode(sorted(chosen.items()))}"


def snapshot_record(
    conn: sqlite3.Connection,
    url: str | None,
    filters: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    key = sample_key(url, filters)
    if not key:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM cardmarket_snapshots WHERE sample_key = ?",
            (key,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = conn.execute(
            "SELECT * FROM cardmarket_snapshots WHERE url = ?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    keys = set(row.keys())

    def text(column: str) -> str | None:
        if column not in keys:
            return None
        value = str(row[column] or "")
        return value or None

    prices = _decode_prices(row["prices_json"])
    empty_count = int(row["empty_count"] or 0) if "empty_count" in keys and row["empty_count"] is not None else 0
    record = {
        "url": key,
        "product_url": str(row["url"] or "") or key,
        "prices": prices,
        "fetched_at": str(row["fetched_at"] or "") or None,
        "observed_at": text("observed_at"),
        "parser_version": text("parser_version"),
        "sampled_offer_count": (
            int(row["sampled_offer_count"])
            if "sampled_offer_count" in keys and row["sampled_offer_count"] is not None
            else len(prices)
        ),
        "submission_id": text("submission_id"),
        "empty_observed_at": text("empty_observed_at"),
        "empty_first_at": text("empty_first_at"),
        "empty_source": text("empty_source"),
        "empty_count": empty_count,
        "empty": not prices and empty_count > 0,
    }
    record["unlisted"] = empty_is_confirmed(record)
    return record


def snapshot_prices(conn: sqlite3.Connection, url: str | None) -> list[dict[str, Any]]:
    record = snapshot_record(conn, url)
    return list(record["prices"]) if record else []


def _epoch(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return float(time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def empty_is_confirmed(record: dict[str, Any] | None) -> bool:
    """Two empty reads, 15 minutes apart, both newer than the last price."""
    if not record:
        return False
    count = int(record.get("empty_count") or 0)
    first = _epoch(str(record.get("empty_first_at") or ""))
    last = _epoch(str(record.get("empty_observed_at") or ""))
    if count < 2 or first is None or last is None or last - first < EMPTY_CONFIRM_SECONDS:
        return False
    if record.get("prices"):
        priced = _epoch(str(record.get("observed_at") or ""))
        if priced is not None and priced >= last:
            return False
    return True


def write_snapshot(
    conn: sqlite3.Connection,
    url: str,
    prices: list[dict[str, Any]],
    *,
    filters: dict[str, str] | None = None,
    observed_at: str | None = None,
    parser_version: str | None = None,
    sampled_offer_count: int | None = None,
    submission_id: str | None = None,
    allow_empty: bool = False,
    empty_source: str | None = None,
    commit: bool = True,
) -> str:
    if not prices and not allow_empty:
        raise ValueError("Need at least one price")
    key = sample_key(url, filters)
    if not key:
        raise ValueError("Need a Cardmarket URL")
    product = normalize_product_url(url) or key.split("?", 1)[0]
    stamp = observed_at or datetime_now()
    existing = snapshot_record(conn, url, filters)
    if prices:
        existing_observed = str((existing or {}).get("observed_at") or "")
        if existing_observed and existing_observed > stamp:
            return key
        from app.valuation_history import record_read

        # Preserve the pre-deployment snapshot before its first overwrite.
        # Today's guide must never be attached to this older observation.
        if existing and existing.get("prices"):
            previous_stamp = existing.get("observed_at") or existing.get("fetched_at")
            if previous_stamp:
                record_read(conn, key, previous_stamp, existing["prices"],
                            existing.get("parser_version"), capture_guide=False)
        conn.execute(
            """
            INSERT INTO cardmarket_snapshots (
                sample_key, url, prices_json, fetched_at, observed_at, parser_version,
                sampled_offer_count, submission_id, empty_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(sample_key) DO UPDATE SET
                url = excluded.url,
                prices_json = excluded.prices_json,
                fetched_at = excluded.fetched_at,
                observed_at = excluded.observed_at,
                parser_version = excluded.parser_version,
                sampled_offer_count = excluded.sampled_offer_count,
                submission_id = excluded.submission_id,
                empty_observed_at = NULL,
                empty_first_at = NULL,
                empty_source = NULL,
                empty_count = 0
            """,
            (
                key,
                product,
                json.dumps(prices),
                datetime_now(),
                stamp,
                parser_version,
                sampled_offer_count if sampled_offer_count is not None else len(prices),
                submission_id,
            ),
        )
    else:
        _write_empty_observation(
            conn,
            key=key,
            product=product,
            stamp=stamp,
            source=empty_source or parser_version or "",
            submission_id=submission_id,
            existing=existing,
        )
    if prices:
        from app.price_history import record_sales

        record_read(conn, key, stamp, prices, parser_version)
        record_sales(url, prices, own=conn)
    if commit:
        conn.commit()
    return key


def _write_empty_observation(
    conn: sqlite3.Connection,
    *,
    key: str,
    product: str,
    stamp: str,
    source: str,
    submission_id: str | None,
    existing: dict[str, Any] | None,
) -> None:
    """Record an empty listing without replacing a known price."""
    priced_at = str((existing or {}).get("observed_at") or "") if (existing or {}).get("prices") else ""
    if priced_at and priced_at > stamp:
        return
    previous_first = str((existing or {}).get("empty_first_at") or "")
    streak_is_current = bool(previous_first) and (not priced_at or previous_first > priced_at)
    if not streak_is_current:
        first, count = stamp, 1
    else:
        first = previous_first
        count = int((existing or {}).get("empty_count") or 1)
        previous = _epoch(str((existing or {}).get("empty_observed_at") or first))
        current = _epoch(stamp)
        start = _epoch(first)
        if (
            previous is not None
            and current is not None
            and start is not None
            and current > previous
            and current - start >= EMPTY_CONFIRM_SECONDS
            and current - previous >= EMPTY_CONFIRM_SECONDS
        ):
            count += 1
    prices_json = json.dumps((existing or {}).get("prices") or [])
    observed = (existing or {}).get("observed_at") if (existing or {}).get("prices") else None
    conn.execute(
        """
        INSERT INTO cardmarket_snapshots (
            sample_key, url, prices_json, fetched_at, observed_at,
            empty_observed_at, empty_first_at, empty_source, empty_count, submission_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sample_key) DO UPDATE SET
            fetched_at = excluded.fetched_at,
            empty_observed_at = excluded.empty_observed_at,
            empty_first_at = excluded.empty_first_at,
            empty_source = excluded.empty_source,
            empty_count = excluded.empty_count,
            submission_id = COALESCE(excluded.submission_id, cardmarket_snapshots.submission_id)
        """,
        (
            key,
            product,
            prices_json,
            datetime_now(),
            observed,
            stamp,
            first,
            source,
            count,
            submission_id,
        ),
    )


def save_snapshot(
    conn: sqlite3.Connection, url: str, prices: list[dict[str, Any]]
) -> str:
    return write_snapshot(conn, url, prices, commit=True)


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        keys = row.keys()
    except Exception:
        return default
    if key not in keys:
        return default
    return row[key]


def _positive_amount(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
        return amount if amount > 0 else None
    return None


def prices_from_market(market: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every figure the latest published guide gives a product: From, Trend,
    the 1, 7 and 30-day averages and the average sale price."""
    if not isinstance(market, dict):
        return []
    currency = str(market.get("unit") or "EUR")
    prices: list[dict[str, Any]] = []
    for label, key, holo_key in (
        ("From", "low", "low-holo"),
        ("Trend", "trend", "trend-holo"),
        ("1-day", "avg1", "avg1-holo"),
        ("7-day", "avg7", "avg7-holo"),
        ("30-day", "avg30", "avg30-holo"),
        ("Average", "avg", "avg-holo"),
    ):
        amount = _positive_amount(market.get(key)) or _positive_amount(
            market.get(holo_key)
        )
        if amount is None:
            continue
        prices.append(
            {"label": label, "amount": round(amount, 2), "currency": currency}
        )
    return prices


def singles_code_and_number(url: str | None) -> tuple[str, str] | None:
    if not url:
        return None
    match = _PRODUCT_SLUG_RE.search(url)
    if not match:
        return None
    slug = match.group(1)
    promo = _PROMO_SLUG_RE.search(slug)
    coded = promo or _SLUG_CODE_RE.search(slug)
    if not coded:
        return None
    letters, digits = coded.group(1), coded.group(2)
    if len(digits) > 3:
        letters += digits[:-3]
        digits = digits[-3:]
    number = digits.lstrip("0") or "0"
    return letters, number


def tcgdex_price_targets(row: Any) -> list[tuple[str, str]]:
    language = str(_row_value(row, "language") or "en").lower()
    provider = str(_row_value(row, "provider_id") or _row_value(row, "id") or "")
    pid = provider.split(":")[-1]
    set_id = str(_row_value(row, "set_id") or "")
    collector = collector_digits(str(_row_value(row, "collector_number") or ""))
    url = str(_row_value(row, "cardmarket_url") or "")
    seen: list[tuple[str, str]] = []

    def add(lang: str, card_id: str) -> None:
        item = (lang, card_id)
        if card_id and item not in seen:
            seen.append(item)

    parsed = singles_code_and_number(url)
    if parsed:
        code, number = parsed
        add(language, f"{code}-{number}")
        add(language, f"{code.lower()}-{number}")
        add(language, f"{code.upper()}-{number}")
    if pid and not pid.startswith("extra-"):
        add(language, pid)
    if set_id and collector:
        number = collector.lstrip("0") or collector
        add(language, f"{set_id}-{number}")
        add(language, f"{set_id.lower()}-{number}")
        add(language, f"{set_id.upper()}-{number}")
    return seen


def _market_from_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    pricing = payload.get("pricing")
    if not isinstance(pricing, dict):
        return None
    market = pricing.get("cardmarket")
    return market if isinstance(market, dict) else None


def _prices_from_cache(data_dir: Path, language: str, card_id: str) -> list[dict[str, Any]]:
    path = data_dir / "cache" / "cards" / language / f"{card_id}.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return prices_from_market(_market_from_payload(payload))


def prices_for_row(
    row: Any, *, data_dir: Path | None = None, catalog: sqlite3.Connection | None = None
) -> list[dict[str, Any]]:
    url = None
    try:
        url = url_for_row(row)
    except Exception:
        url = str(_row_value(row, "cardmarket_url") or "") or None
    if catalog is not None:
        stored = snapshot_prices(catalog, url)
        if stored:
            return stored
    if data_dir is None:
        return []
    for language, tcgdex_id in tcgdex_price_targets(row):
        found = _prices_from_cache(data_dir, language, tcgdex_id)
        if found:
            return found
    return []


def _language_from_cache_path(path: Path, cache_root: Path) -> str:
    try:
        relative = path.relative_to(cache_root)
    except ValueError:
        return "en"
    if relative.parts and relative.parts[0].lower() in LANGUAGE_DIRS:
        return relative.parts[0].lower()
    return "en"


def _update_official(
    conn: sqlite3.Connection,
    mapping: CardmarketMapping,
    provider_id: str,
    language: str,
) -> int:
    prefixed = f"{language}:{provider_id}"
    cursor = conn.execute(
        """
        UPDATE cards
        SET cardmarket_id = ?,
            cardmarket_url = ?,
            cardmarket_verified = ?,
            cardmarket_provenance = ?,
            cardmarket_verified_at = ?
        WHERE language = ?
          AND (id = ? OR id = ? OR provider_id = ?)
        """,
        (
            mapping.product_id,
            mapping.url,
            int(mapping.verified),
            mapping.provenance,
            mapping.verified_at,
            language,
            provider_id,
            prefixed,
            provider_id,
        ),
    )
    return int(cursor.rowcount or 0)


def apply_extra_manifest(conn: sqlite3.Connection, extra_dir: Path) -> int:
    path = extra_dir / "manifest.json"
    if not path.is_file():
        return 0
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return 0
    updated = 0
    for card in payload.get("cards") or []:
        if not isinstance(card, dict) or not card.get("id"):
            continue
        mapping = mapping_from_manifest(card)
        if not mapping.url and mapping.product_id is None:
            continue
        cursor = conn.execute(
            """
            UPDATE cards
            SET cardmarket_id = ?,
                cardmarket_url = ?,
                cardmarket_verified = ?,
                cardmarket_provenance = ?,
                cardmarket_verified_at = ?
            WHERE id = ?
            """,
            (
                mapping.product_id,
                mapping.url,
                int(mapping.verified),
                mapping.provenance,
                mapping.verified_at,
                str(card["id"]),
            ),
        )
        updated += int(cursor.rowcount or 0)
    return updated


def sync_cardmarket_links(data_dir: Path, conn: sqlite3.Connection) -> int:
    updated = 0
    cache_root = data_dir / "cache" / "cards"
    if cache_root.is_dir():
        for path in sorted(cache_root.rglob("*.json")):
            try:
                payload = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            language = _language_from_cache_path(path, cache_root)
            mapping = mapping_from_payload(payload, language=language)
            if mapping.product_id is None and not mapping.url:
                continue
            provider_id = str(payload.get("id") or path.stem)
            updated += _update_official(conn, mapping, provider_id, language)

    extra_dir = Path(os.environ.get("EXTRA_CARDS_DIR", "/extra-cards"))
    updated += apply_extra_manifest(conn, extra_dir)
    updated += apply_helper_maps(conn, data_dir)
    conn.commit()
    return updated
