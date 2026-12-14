"""Audit the species of Pokémon cards (custom sets).

Reads the public catalogue API and TCGdex (both read-only):

    python3 api/scripts/species_audit.py dex-ids
    python3 api/scripts/species_audit.py fetch --base https://staging-scan.bindergem.com/api/v1/ --cache DIR
    python3 api/scripts/species_audit.py report --cache DIR --out DIR

`dex-ids` rewrites api/app/species_tcgdex.csv, the snapshot of TCGdex's own
`dexId`. `report` applies the rules the server applies (app/species.py) and
lists, per language, the Pokémon cards without a species, the names that match
nothing, tag teams with an unmatched part, and the cards where TCGdex and the
name disagree. It exits 1 while an English Pokémon card has no species.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import csv
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import species  # noqa: E402
from masterset_audit import _get  # noqa: E402

TCGDEX = "https://api.tcgdex.net/v2"
PAGE = 50
CATEGORIES = ("pokemon", "trainer", "energy")


def dex_ids(out: Path, workers: int) -> None:
    """The card list of every Pokédex number, per language, from TCGdex."""
    found: dict[str, set[int]] = collections.defaultdict(set)
    jobs = [(language, number) for language in species.LANGUAGES for number in range(1, species.HIGHEST + 1)]

    def one(job: tuple[str, int]) -> tuple[str, int, list[dict]]:
        language, number = job
        try:
            body = _get(f"{TCGDEX}/{language}/dex-ids/{number}")
        except urllib.error.HTTPError as error:
            if error.code != 404:  # no card of this Pokémon in this language
                raise
            body = {}
        return language, number, body.get("cards") or []

    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for done, (language, number, cards) in enumerate(pool.map(one, jobs), 1):
            for card in cards:
                found[f"{language}:{card['id']}"].add(number)
            if done % 200 == 0:
                print(f"{done}/{len(jobs)}", flush=True)
    with open(out, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["card_id", "species"])
        for card_id in sorted(found):
            writer.writerow([card_id, " ".join(map(str, sorted(found[card_id])))])
    print(f"{len(found)} cards carry dexId -> {out}")


def fetch(base: str, cache: Path, workers: int) -> None:
    """Every card of both languages, with the category the list endpoint can
    filter by (a card summary doesn't carry it)."""
    base = base.rstrip("/") + "/"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "sets.json").write_text(json.dumps(_get(base + "sets")))
    for language in species.LANGUAGES:
        for category in ("", *CATEGORIES):
            target = cache / f"{language}-{category or 'all'}.json"
            if target.exists():
                continue
            def page(offset: int) -> dict:
                query = {"language": language, "limit": PAGE, "offset": offset, "sort": "number"}
                if category:
                    query["category"] = category
                return _get(base + "cards?" + urllib.parse.urlencode(query))

            first = page(0)
            cards: list[dict] = list(first["items"])
            with concurrent.futures.ThreadPoolExecutor(workers) as pool:
                for more in pool.map(page, range(PAGE, first["total"], PAGE)):
                    cards.extend(more["items"])
            if len({c["id"] for c in cards}) != first["total"]:
                raise SystemExit(f"{target.name}: {len(cards)} cards, expected {first['total']}")
            target.write_text(json.dumps(cards, ensure_ascii=False))
            print(f"{target.name}: {len(cards)}", flush=True)


def load_cards(cache: Path, language: str) -> list[dict]:
    category = {card["id"]: name for name in CATEGORIES
                for card in json.loads((cache / f"{language}-{name}.json").read_text())}
    names = {"pokemon": species.POKEMON, "trainer": "Trainer", "energy": "Energy"}
    return [{**card, "category": names.get(category.get(card["id"], ""))}
            for card in json.loads((cache / f"{language}-all.json").read_text())]


def audit(cards: list[dict]) -> dict:
    snapshot = species.tcgdex_snapshot()
    overridden = species._overrides()[1]
    # A reviewed row with no species: the catalogue calls it a Pokemon, wrongly.
    pokemon = [c for c in cards if species.is_pokemon(c) and overridden.get(c["id"]) != []]
    not_pokemon = [_brief(c) for c in cards if species.is_pokemon(c) and overridden.get(c["id"]) == []]
    sources: collections.Counter[str] = collections.Counter()
    missing, partial, disagree, counts = [], [], [], collections.Counter()
    for card in pokemon:
        found = species.resolve(card)
        by_name = species.match_name(card["name"]) or species.match_name(card.get("view_title"))
        if card["id"] in overridden:
            sources["override"] += 1
        elif card["id"] in snapshot:
            sources["tcgdex"] += 1
            if by_name and by_name != found:
                disagree.append({**_brief(card), "tcgdex": found, "name_match": by_name})
        elif found:
            sources["name"] += 1
        if not found:
            missing.append(_brief(card))
            continue
        counts.update(found)
        parts = species.tag_parts(card["name"])
        # "Muk & Alolan Muk" is one species twice; a part with none is a gap.
        if len(parts) > 1 and not all(species.match_name(part) for part in parts):
            partial.append({**_brief(card), "species": found})
    # Not Pokemon by the catalogue, so they get no species: a name that is
    # exactly a Pokémon's (plus nothing) is probably a Pokémon without a
    # category, to fix in the catalogue.
    uncategorised = [c for c in cards if not c["category"] and not species.is_pokemon(c)]
    return {
        "cards": len(cards), "pokemon": len(pokemon), "with_tcgdex_dex_id":
            sum(c["id"] in snapshot for c in pokemon),
        "sources": dict(sources), "with_species": len(pokemon) - len(missing),
        "species_with_cards": len(counts), "missing": missing,
        "unmatched_names": dict(collections.Counter(c["name"] for c in missing).most_common()),
        "partial_tag_teams": partial, "disagreements": disagree, "reviewed_not_pokemon": not_pokemon,
        "no_category": sum(not c["category"] for c in cards),
        "reviewed_without_category": sum(not c["category"] and species.is_pokemon(c) for c in cards),
        "no_category_named_like_a_pokemon": [
            _brief(c) for c in uncategorised
            if species.match_name(c["name"]) or species.match_name(c.get("view_title"))],
        "counts": {str(number): n for number, n in sorted(counts.items())},
    }


def _brief(card: dict) -> dict:
    return {"id": card["id"], "name": card["name"], "view_title": card.get("view_title")}


def report(cache: Path, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    result = {language: audit(load_cards(cache, language)) for language in species.LANGUAGES}
    (out / "species-audit.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
    for language, data in result.items():
        print(f"\n{language}: {data['cards']} cards, {data['pokemon']} Pokemon; "
              f"{data['with_species']} with a species {data['sources']}; "
              f"{data['with_tcgdex_dex_id']} carry TCGdex dexId")
        print(f"  without species: {len(data['missing'])} ({len(data['unmatched_names'])} names)")
        print(f"  tag teams partly matched: {len(data['partial_tag_teams'])}")
        print(f"  TCGdex and name disagree: {len(data['disagreements'])}")
        print(f"  no category: {data['no_category']}, reviewed as Pokemon: {data['reviewed_without_category']}, "
              f"others named like a Pokemon: "
              f"{len(data['no_category_named_like_a_pokemon'])}")
        print(f"  Charizard (6): {data['counts'].get('6', 0)}  Pikachu (25): {data['counts'].get('25', 0)}")
    failed = len(result["en"]["missing"])
    print(f"\nEnglish gate: {'FAIL, ' + str(failed) + ' cards without a species' if failed else 'pass'}")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dex-ids")
    d.add_argument("--out", type=Path, default=species.TCGDEX)
    d.add_argument("--workers", type=int, default=4)
    f = sub.add_parser("fetch")
    f.add_argument("--base", default="https://staging-scan.bindergem.com/api/v1/")
    f.add_argument("--cache", type=Path, required=True)
    f.add_argument("--workers", type=int, default=4)
    r = sub.add_parser("report")
    r.add_argument("--cache", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "dex-ids":
        dex_ids(args.out, args.workers)
    elif args.command == "fetch":
        fetch(args.base, args.cache, args.workers)
    else:
        return report(args.cache, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
