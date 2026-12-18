"""The species of a Pokémon card: the National Pokédex numbers it shows.

Usually one number; a tag team has two or three. Only `category = Pokemon`
cards of the languages that offer mastersets get one, so `Charizard Spirit
Link` (a Trainer item) has none. A card the catalogue holds no category for
counts as Pokemon only when a reviewed `pokemon` row in species_overrides.csv
names it. In order, per card:

1. a reviewed `card` row in species_overrides.csv;
2. TCGdex's own `dexId`: the value the import stored on the card
   (`cards.tcgdex_dex_ids`), else the committed snapshot species_tcgdex.csv;
3. the card's name, matched against species.csv (1,025 Pokémon, English and
   Japanese names from PokeAPI) plus the `alias` rows of the overrides. A
   Japanese card whose name matches nothing is tried by its English title.

A species name is looked for inside the card name, so owners (`Blaine's`),
`Dark`, `Mega`, regional forms and suffixes (`ex`, `VMAX`, `δ`, `☆`...) need no
list of their own. Tag teams are split on `&`.

`apply` writes the result to `cards.species` (a JSON list) on every catalogue
load, like catalogue_corrections: a snapshot never has to carry it.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

SPECIES = Path(__file__).with_name("species.csv")
TCGDEX = Path(__file__).with_name("species_tcgdex.csv")
OVERRIDES = Path(__file__).with_name("species_overrides.csv")
OVERRIDE_RULES = {"alias", "card", "pokemon"}

LANGUAGES = ("en", "ja")
POKEMON = "Pokemon"
HIGHEST = 1025


def normalize(text: str | None) -> str:
    """One spelling for matching: width, case, apostrophes and Latin accents.
    Japanese voicing marks are not Latin accents and are kept."""
    text = unicodedata.normalize("NFKC", text or "").replace("’", "'").casefold()
    text = re.sub(r"[̀-ͯ]", "", unicodedata.normalize("NFD", text))
    return unicodedata.normalize("NFC", text)


def _japanese(text: str) -> bool:
    return any("぀" <= c <= "ヿ" or "一" <= c <= "鿿" for c in text)


def _numbers(text: str | None) -> list[int]:
    """From "6 643", "6" or a JSON list."""
    return sorted({n for n in map(int, re.findall(r"[0-9]+", text or "")) if 1 <= n <= HIGHEST})


@lru_cache(maxsize=1)
def names() -> dict[int, dict[str, str]]:
    with open(SPECIES, newline="", encoding="utf-8") as handle:
        return {int(r["number"]): {"en": r["name_en"], "ja": r["name_ja"]} for r in csv.DictReader(handle)}


def load_overrides(path: Path = OVERRIDES) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        if row["rule"] not in OVERRIDE_RULES or not row["key"] or not row["note"]:
            raise ValueError(f"bad species override: {row['key']}")
        if row["rule"] == "alias" and not _numbers(row["species"]):
            raise ValueError(f"alias without a species: {row['key']}")
    return rows


@lru_cache(maxsize=1)
def _overrides() -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """(aliases by normalised name, species by card id; empty = none)."""
    rows = load_overrides()
    return ({normalize(r["key"]): _numbers(r["species"]) for r in rows if r["rule"] == "alias"},
            {r["key"]: _numbers(r["species"]) for r in rows if r["rule"] == "card"})


@lru_cache(maxsize=1)
def uncategorised_pokemon() -> frozenset[str]:
    """Reviewed Pokémon cards the catalogue holds no category for."""
    return frozenset(r["key"] for r in load_overrides() if r["rule"] == "pokemon")


def is_pokemon(card: dict[str, Any]) -> bool:
    category = card.get("category")
    return category == POKEMON or (not category and card["id"] in uncategorised_pokemon())


@lru_cache(maxsize=1)
def tcgdex_snapshot() -> dict[str, list[int]]:
    with open(TCGDEX, newline="", encoding="utf-8") as handle:
        return {r["card_id"]: found for r in csv.DictReader(handle) if (found := _numbers(r["species"]))}


def _alternation(keys: Iterable[str]) -> str:
    # Longest first, so Mewtwo is not read as Mew; a printed name may drop the
    # space in "Mr. Mime".
    return "|".join(r"\s*".join(re.escape(part) for part in key.split()) for key in
                    sorted(keys, key=len, reverse=True))


@lru_cache(maxsize=1)
def _patterns() -> tuple[re.Pattern, re.Pattern, dict[str, list[int]]]:
    table: dict[str, list[int]] = {}
    for number, entry in names().items():
        for name in entry.values():
            table[normalize(name)] = [number]
    table.update(_overrides()[0])
    latin = [k for k in table if not _japanese(k)]
    english = re.compile(r"(?<![a-z0-9])(?:" + _alternation(latin) + r")(?![a-z0-9])")
    # Only latin letters and symbols follow a Japanese species. More katakana
    # means another word: "カブトップス" (a misspelt Kabutops) is not Kabuto.
    japanese = re.compile("(?:" + _alternation(k for k in table if _japanese(k)) + ")(?![ァ-ヺー])")
    return english, japanese, {re.sub(r"\s+", "", k): v for k, v in table.items()}


def _part(part: str) -> list[int]:
    english, japanese, table = _patterns()
    if _japanese(part):
        # "ロケット団のニャース": what follows the owner is the Pokémon.
        owned = part.rsplit("の", 1)[-1]
        pattern, part = japanese, owned if japanese.search(owned) else part
    else:
        # "MCharizard EX": a Mega printed without its space.
        pattern = english
        if part.startswith("m") and part.endswith(" ex") and not english.search(part):
            part = part[1:]
    return [number for found in pattern.findall(part) for number in table[re.sub(r"\s+", "", found)]]


def tag_parts(name: str | None) -> list[str]:
    return [part.strip() for part in normalize(name).split("&") if part.strip()]


def match_name(name: str | None) -> list[int]:
    return sorted({number for part in tag_parts(name) for number in _part(part)})


def resolve(card: dict[str, Any]) -> list[int]:
    """The species of one catalogue row (`id`, `language`, `category`, `name`,
    optionally `view_title` and `tcgdex_dex_ids`); empty when it has none."""
    if card.get("language") not in LANGUAGES or not is_pokemon(card):
        return []
    overrides = _overrides()[1]
    if card["id"] in overrides:
        return overrides[card["id"]]
    found = _numbers(card.get("tcgdex_dex_ids")) or tcgdex_snapshot().get(card["id"], [])
    return found or match_name(card.get("name")) or match_name(card.get("view_title"))


def apply(conn: sqlite3.Connection, schema: str = "main") -> int:
    """Fill ``schema``'s ``cards.species``; returns the rows changed.

    Rows are updated by rowid, not by card id: at startup the PlanetScale
    loader runs this on ``cloud.cards`` before that table has its id index,
    and an update by id then scans every row for each change (about 33,000
    changes over 62,000 cards took 10 minutes on a CX23, 18 December 2026)."""
    columns = {row[1] for row in conn.execute(f"PRAGMA {schema}.table_info(cards)")}
    if "species" not in columns:
        conn.execute(f"ALTER TABLE {schema}.cards ADD COLUMN species TEXT")
    wanted = ["id", "language", "category", "name", "view_title", "tcgdex_dex_ids"]
    kept = [c for c in wanted if c in columns]
    changes = []
    for row in conn.execute(f"SELECT rowid, {','.join(kept)}, species FROM {schema}.cards").fetchall():
        card = dict(zip([*kept, "species"], row[1:]))
        found = resolve(card)
        value = json.dumps(found) if found else None
        if value != card["species"]:
            changes.append((value, row[0]))
    conn.executemany(f"UPDATE {schema}.cards SET species = ? WHERE rowid = ?", changes)
    return len(changes)
