"""Audit the catalogue for masterset binders.

Reads the public catalogue API (read-only) and reports, for every set, how
many slots each masterset level would have and which data is missing:

    python3 -I api/scripts/masterset_audit.py fetch --base https://staging-scan.bindergem.com/api/v1/ --cache DIR
    python3 -I api/scripts/masterset_audit.py report --cache DIR --out DIR

Levels (see the app's docs/masterset-plan.md):
  base    numbered cards up to the printed total
  full    every card of the set
  master  every card in every finish, plus ball patterns and editions

Versions a card offers beyond its own listing are classified by their label.
Labels the rules do not know are listed for review rather than guessed.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PAGE = 50


def _cached(cache: Path, language: str, set_id: str) -> Path:
    """A set's cache file. Set ids differ only by case (HSP, HSp), and macOS
    file names ignore case, so capitals are marked."""
    return cache / language / (re.sub(r"[A-Z]", lambda m: "^" + m[0], set_id) + ".json")


def _get(url: str) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": "masterset-audit"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except Exception:  # noqa: BLE001 - retried, then raised
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError


def fetch(base: str, cache: Path, languages: set[str], pause: float) -> None:
    base = base.rstrip("/") + "/"
    sets = _get(base + "sets")
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "sets.json").write_text(json.dumps(sets))
    todo = [s for s in sets if not languages or s["language"] in languages]
    for index, item in enumerate(todo, 1):
        target = _cached(cache, item["language"], item["set_id"])
        if target.exists():
            continue
        cards: list[dict] = []
        offset = 0
        while True:
            query = urllib.parse.urlencode({
                "set": f"{item['language']}:{item['set_id']}", "limit": PAGE,
                "offset": offset, "versions": "true", "sort": "number",
            })
            page = _get(base + "cards?" + query)
            cards.extend(page["items"])
            offset += PAGE
            time.sleep(pause)
            if offset >= page["total"] or not page["items"]:
                break
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(cards))
        print(f"{index}/{len(todo)} {item['language']}:{item['set_id']} {len(cards)}", flush=True)


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import masterset  # noqa: E402  (the counting rules are shared with the checklist route)

BALL, EDITION, EXCLUDED, EXTRA, PLAIN, UNNAMED = (
    masterset.BALL, masterset.EDITION, masterset.EXCLUDED, masterset.EXTRA, masterset.PLAIN, masterset.UNNAMED)
classify = masterset.classify
RULES = masterset.RULES
load_rules = masterset.load_rules
_companions = masterset.companions
_label_classes = masterset.label_classes


def audit_set(meta: dict, cards: list[dict], reviewed: dict[str, str] | None = None,
              rules: list[dict[str, str]] | None = None) -> dict:
    all_numbers = bool(rules) and masterset.every_number(rules, meta["language"], meta["set_id"])
    return {
        "language": meta["language"], "set_id": meta["set_id"], "set_name": meta["set_name"],
        "release_date": meta.get("release_date"), **masterset.audit_counts(cards, reviewed, all_numbers),
    }


# Published master set counts (base, full, master), checked 7 December 2026
# against collector guides (Pokécottage, PokéBeach, Bulbapedia, Cardrake).
REFERENCE = {
    ("en", "sv03.5"): (165, 207, 360),
    ("en", "sv08.5"): (131, 180, 447),
    ("en", "sv10.5b"): (86, 172, 404),
    ("en", "sv10.5w"): (86, 173, 405),
    ("en", "sv08"): (191, 252, 417),
    ("en", "sv10"): (182, 244, 409),
    ("en", "swsh12.5"): (159, 230, 342),
}


def _with_companions(rows: list[dict], companions_by_set: dict[tuple[str, str], list[str]]) -> None:
    by_key = {(r["language"], r["set_id"]): r for r in rows}
    for key, companions in companions_by_set.items():
        row = by_key.get(key)
        if row is None:
            continue
        row["companions"] = [c for c in companions if (key[0], c) in by_key]
        for companion in row["companions"]:
            extra = by_key[(key[0], companion)]
            extra["companion_of"] = key[1]
            row["full"] += extra["full"]
            row["master"] += extra["master"]


def _markdown(rows: list[dict]) -> str:
    lines = ["# Masterset catalogue audit", ""]
    lines += ["## Checked against published counts", "",
              "| Set | Base | Full | Master | Published (base / full / master) |", "|---|---|---|---|---|"]
    by_key = {(r["language"], r["set_id"]): r for r in rows}
    for key, (base, full, master) in REFERENCE.items():
        row = by_key.get(key)
        if row is None:
            lines.append(f"| {key[1]} | — | — | — | {base} / {full} / {master} (not in catalogue) |")
            continue
        def mark(ours: int, theirs: int) -> str:
            return f"{ours}" if ours == theirs else f"**{ours}** ({ours - theirs:+d})"
        lines.append(f"| {row['set_name']} ({key[1]}) | {mark(row['base'], base)} | {mark(row['full'], full)} | "
                     f"{mark(row['master'], master)} | {base} / {full} / {master} |")
    for language in ("en", "ja", "zh-tw", "zh-cn"):
        subset = [r for r in rows if r["language"] == language and not r.get("companion_of")]
        if not subset:
            continue
        cards = sum(r["full"] for r in subset)
        unknown = sum(r["unknown_finish"] for r in subset)
        lines += ["", f"## {language}: {len(subset)} sets, {cards} cards, {unknown} without finish data", "",
                  "| Set | Release | Base | Full | Master | Reverse | Balls | Editions | Extras | Excluded | Unknown finish | Unnamed | Unclassified |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in sorted(subset, key=lambda r: r.get("release_date") or "", reverse=True):
            lines.append(
                f"| {r['set_name']} ({r['set_id']}) | {r.get('release_date') or ''} | {r['base']} | {r['full']} | "
                f"{r['master']} | {r['reverse']} | {r['ball']} | {r['edition']} | {r['extra']} | {r['excluded']} | "
                f"{r['unknown_finish']} | {r['unnamed_versions']} | {r['unknown_versions']} |")
    labels: collections.Counter[str] = collections.Counter()
    for r in rows:
        for label, count in r["labels"].items():
            labels[label] += count
    lines += ["", "## Version labels by class", "", "| Class | Label | Listings |", "|---|---|---|"]
    for label, count in sorted(labels.items()):
        kind, text = label.split("|", 1)
        lines.append(f"| {kind} | {text or '(none)'} | {count} |")
    return "\n".join(lines) + "\n"


def report(cache: Path, out: Path, languages: set[str] = frozenset()) -> None:
    sets = [s for s in json.loads((cache / "sets.json").read_text()) if not languages or s["language"] in languages]
    rules = load_rules()
    reviewed = _label_classes(rules)
    rows = []
    for meta in sets:
        path = _cached(cache, meta["language"], meta["set_id"])
        if path.exists():
            rows.append(audit_set(meta, json.loads(path.read_text()), reviewed, rules))
    _with_companions(rows, _companions(rules))
    for rule in rules:
        for row in rows:
            if (row["language"], row["set_id"]) == (rule["language"], rule["set_id"]) and rule["rule"].startswith("master_"):
                row["master_status"] = rule["rule"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "masterset-audit.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    (out / "masterset-audit.md").write_text(_markdown(rows))
    print(f"{len(rows)} sets audited -> {out}")


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--base", required=True)
    f.add_argument("--cache", type=Path, required=True)
    f.add_argument("--language", action="append", default=[])
    f.add_argument("--pause", type=float, default=0.2)
    r = sub.add_parser("report")
    r.add_argument("--cache", type=Path, required=True)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--language", action="append", default=[])
    args = parser.parse_args(argv)
    if args.command == "fetch":
        fetch(args.base, args.cache, set(args.language), args.pause)
    else:
        report(args.cache, args.out, set(args.language))


if __name__ == "__main__":
    main(sys.argv[1:])
