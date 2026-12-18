# Staging catalogue source

## Catalogue moved to `bindergem-catalogue` — 2026-12-18

PlanetScale cannot rename a database, so the catalogue was copied from `pokesingle-db` into the new
`bindergem-catalogue` (Postgres 18, PS-5, eu-central). Only the live schema
`pokesingle_completion_20261130_merge1` (import `PS-CATALOGUE-EN-JA-MERGE1-20261130`, 400 MB) was copied;
the ~190 older import schemas (63 GB) stay in `pokesingle-db` until it is deleted. `vector` 0.8.5 was created
in `public` first. Row counts of all nine tables, the manifest, a hash of every card row and of every card
embedding, and the 13 indexes match the source. Schema names keep their `pokesingle_` prefix; a new import
may use `bindergem_`. The portfolio stores moved the same way: `pokesingle-product` to `bindergem-staging`,
`pokesingle-product-prod` to `bindergem-production`. Inside every PlanetScale cluster the database is
named `postgres`; a role's username ends in its branch ID, which is what production checks pin.

## MEP 120 and MEP 111-117 V2 products linked at load — 2026-12-01

`en:mep-120` Celebratory Fanfare had no Cardmarket product and an address Cardmarket no longer has
(it split the card into `-V1-MEP120` and `-V2-MEP120`), so it could never show a price or versions.
MERGE1's V2 listings of MEP 111-114 and 117 had no photo address, so their products (and prices)
were unknown. Read on Cardmarket on 1 December 2026: MEP 120 V1 is 903004 and V2 914431; the V2s of
111, 112, 113, 114 and 117 are 921288, 921290, 921292, 921294 and 922656. Two new actions in
`api/app/catalogue_corrections.csv` apply this at load: `link_product` (a card with that address and
no product gets the new address, the product and its listing) and `add_listing` (a listing of the
card, or the missing photo address of one). No release was needed. Cardmarket has no offers for
MEP 120 yet, so it shows no price until someone lists it.

7 December 2026: `en:sv08.5-123` Professor's Research (Professor Elm) had no Cardmarket address at
all. Cardmarket titles it PRE 123 but serves it at `Professors-Research-Professor-Elm-PRE124`, so
the matcher never linked it: no price, and its reviewed Poké Ball pattern (xPRE123) was not offered,
which left the Prismatic Evolutions master set one card short (446 of 447). A third action,
`link_card`, gives a card with no address the address and product (805517, read on Cardmarket on
7 December 2026) and claims the crawled listing row that belonged to no card.

## Companion sets folded in, catalogue MERGE1 — 2026-12-01

Staging serves `PS-CATALOGUE-EN-JA-MERGE1-20261130` (schema `pokesingle_completion_20261130_merge1`,
features and artwork `20261130-merge1`): RAR3 with the 228 cards of 35 companion sets (`pc-*`,
`pooka-*`) moved into their main sets under the main set's ids, 92 of them given Limitless
rarities, `ja:neo4-229` renumbered `ja:neo4-024`, MEP 111-117 and 12 Lycanroc kit energies added.
The phone index moved with it (`8a44d63c...`, run 4 `347edb7e...`). Gate clean (renamed ids only).
Record: `docs/catalogue-merge1-20261130.md`.

## Japanese rarities from Limitless, catalogue RAR3 — 2026-11-27

Staging serves `PS-CATALOGUE-EN-JA-RAR3-20261127` (schema `pokesingle_completion_20261127_rar3`,
features `20261127-rar3`): RAR2 with 3,908 Japanese rarities from Limitless's set lists and the
664 full-art cards' features rebuilt. 14,638 Japanese cards stay empty, each with its reason.
Gate clean (no answer changed). Record: `docs/catalogue-japanese-rarity-20261127.md`.

## English rarities, catalogue RAR2 — 2026-11-27

Staging serves `PS-CATALOGUE-EN-JA-RAR2-20261127` (schema `pokesingle_completion_20261127_rar2`,
features `20261127-rar2`): RAR1 with 285 more English rarities (TCGdex, reprints' original cards,
alternates where pokemontcg.io agrees, Unown from the printed star). 733 English cards stay empty,
each with its reason. Gate clean (no answer changed). Record:
`docs/catalogue-english-rarity-20261127.md`.

## Delta Reign rarities, catalogue RAR1 — 2026-11-27

Staging serves `PS-CATALOGUE-EN-JA-RAR1-20261127` (schema `pokesingle_completion_20261127_rar1`,
features `20261127-rar1`): DISP1 with the 141 Delta Reign (`en:me06`) rarities from TCGdex and the
37 full-art cards' reference features rebuilt. A rarity cannot be fixed in place or by
`catalogue_corrections.csv`: the reference-feature bundle is signed over every card's rarity, so a
changed rarity needs a release with a re-signed bundle. Gate clean (no answer changed). Record:
`docs/catalogue-delta-reign-rarity-20261127.md`.

## Catalogue corrections re-applied at load — 2026-11-25

The four in-place fixes of 25 November (85 Japanese XY links, 10 other
non-English prints, Charizard ex SVP 196) live in the `disp1` snapshot only.
A release cloned from `disp1` keeps them; one built from an older snapshot or
from scratch, such as the phase-e release, would not. So the server now
re-applies them: `api/app/catalogue_corrections.csv` (97 rows, made from the
rollback records below) is applied by `app/catalogue_corrections.py` right
after the checksum check and before the catalogue is made read-only, and on
the local SQLite catalogue after its Cardmarket links sync. A row only acts
while the catalogue still holds the exact wrong value, so it is a no-op on
`disp1` and on any later catalogue that fixed the row another way. The API
logs `catalogue corrections applied=<n>`; `0` means the catalogue already had
the fixes. Add a row there for any future in-place catalogue fix.

## Charizard ex SVP 196 dead links replaced — 2026-11-25

In this snapshot `en:svp-196` still pointed at `Charizard-ex-V1-SVP196` (the
17 October correction was made in the older `jalinks14` snapshot), and its V2
row is also dead: Cardmarket redirects both to the expansion page. The card's
`cardmarket_id` was already 821616, the working `Charizard-ex-V3-SVP196`
(checked on Cardmarket 25 November). One guarded block changed the card's
`cardmarket_url` and its V1 product row to the V3 address (photo 821616),
unlinked the V2 row (`matched=0`, `card_id=NULL`), and set both digests:
products `daaef25b…` → `9c322a1f18af58da031f955175ce48e9`, cards
`7207c792…` → `9c85e3324cdfbb004c00e69abb1e38cb` (row counts unchanged), with
a `corrections` entry. The API restarted, passed its checksum check, and
`/api/v1/cards/en:svp-196` returns V3 with no version choice. Rollback record
with the original rows: `docs/catalogue-charizard-svp196-20261125.json`.

## More non-English prints unlinked from English cards — 2026-11-25

Found during the list-view naming pass: Italian Ho-Oh
(`EX-Unseen-Forces/Ho-Oh-V2-UF27`, on `en:ex10-27`), German Deoxys
(`EX-Deoxys/Deoxys-V3-DX16`, `en:ex8-16`) and Rayquaza
(`EX-Deoxys/Rayquaza-V2-DX22`, `en:ex8-22`), and Japanese Rowlet and Dartrix
(`Sun-Moon-Starter-Set/Rowlet`, `/Dartrix`, on Hidden Fates `en:sma-SV2`,
`en:sma-SV3`). None was a primary URL. Same guarded procedure as below:
`matched=0`, `card_id=NULL`, products digest
`a30288f54e98a114076260329745effc` → `daaef25bcaaed92fced1f456a6359eed`,
manifest `corrections` appended. The API restarted and passed its checksum
check; Ho-Oh UF 27 and Rowlet SV2 now offer no foreign version. Rollback
record: `docs/catalogue-foreign-prints-2-20261125.json`.

## Foreign-language prints unlinked from English cards — 2026-11-25

Reading listing photos for version names showed five Cardmarket products whose
photo is a non-English print, linked to English cards as versions: French
Electropower (`Lost-Thunder/Electropower-V3-LOT172`, on `en:sm8-172`),
Portuguese Nest Ball (`Promos/Nest-Ball-V1-PRSVI-181`, `en:sv01-181`) and
Buddy-Buddy Poffin (`Promos/Buddy-Buddy-Poffin-V2/V3-PRTEF-144`,
`en:sv05-144`), and German Team Rocket's Giovanni
(`Promos/Team-Rockets-Giovanni-V1-PRDRI-174`, `en:sv10-174`). None was a
primary URL. Same guarded procedure as the Japanese XY unlinking below:
`matched=0`, `card_id=NULL`, products digest `80470e4f5f11bec9503c5343339e47c1`
→ `a30288f54e98a114076260329745effc`, manifest `corrections` appended. The API
restarted and passed its checksum check; Electropower LOT 172 now offers no
version choice. Rollback record: `docs/catalogue-foreign-prints-20261125.json`.

## Japanese XY listings unlinked from English cards — 2026-11-25

85 Cardmarket listings from the Japanese XY-era expansions Phantom Gate,
Rising Fist, Emerald Break, Wild Blaze and Rage of the Broken Heavens were
linked to English cards (for example `Phantom-Gate/Venonat` on `en:xy4-1`,
Phantom Forces Venonat), so the English card offered the Japanese print as a
version. None was an English card's primary URL. In the active
`pokesingle_completion_20261120_disp1` snapshot they are now unmatched like
the other 32,375 unmatched listings (`matched=0`, `card_id=NULL`); Japanese
cards' links to these expansions are unchanged.

One guarded PL/pgSQL block checked the stored products digest, required
exactly 85 rows, updated them, set the products digest
`296cd8a5b04c5fb56155402cd26b4248` → `80470e4f5f11bec9503c5343339e47c1` (row
count 72,079 unchanged; the new value was computed in advance with the
loader's own hashing, which reproduced the old one) and appended the change
to the manifest's `corrections`. Import ID stays
`PS-CATALOGUE-EN-JA-DISP1-20261120`. The staging API was restarted, passed
its checksum check, and `/api/v1/cards/en:xy4-1` offers no Japanese version.
Rollback: `docs/catalogue-ja-xy-links-20261125.json` holds each URL with its
former `card_id`; restore those and the old digest in one transaction.

## Charizard ex SVP 196 route correction — 2026-10-17

The user reported that `Charizard-ex-V1-SVP196` returns Cardmarket's **Invalid product** page and supplied the working `Charizard-ex-V3-SVP196` URL. Corrected `en:svp-196` in the active `pokesingle_completion_20261016_jalinks14` snapshot: primary card URL, matching product row and cloud helper metadata. A guarded atomic transaction preserved counts and recalculated the cards digest (`395a51ddc6f07d6922f6e0d6bef978b3`) and products digest (`1fb63607f8b5a76bda45c67da7806380`). Import ID stays `PS-CATALOGUE-EN-JA-LINKS14-20261016`.

The persistent `/data/cardmarket-maps.json` helper also contains V3. Operational SQLite has no base card/product rows for this cloud-only card. Product ID 821616 and the V2 sibling remain; no finish equivalence was inferred. Cardmarket's current product catalogue still lists 821616 as Charizard ex with Infernal Reign / Burning Darkness. The agent's direct V3 browser check encountered Cloudflare, so live route validity is recorded as user verified.

Restarted only the staging API to reload its validated snapshot. Public health is ready; `/api/v1/cards/en%3Asvp-196` returns V3 and no V1 variant. Card counts, coverage and recognition artifacts are unchanged. SQL, prior rows/manifest and public readback are archived in `data/cardmarket-url-corrections/20261017-svp196/`; the remote prior helper entry is under `/data/cardmarket-url-corrections/20261017-svp196/`. Future candidates must inherit this correction. Already saved client card snapshots may still contain the old URL until refreshed from the catalogue.

## Persistent catalogue release selection — 2026-10-08

The staging API reads `PLANETSCALE_SCHEMA` and `PLANETSCALE_IMPORT_ID` from
`/etc/bindergem-scan-staging/catalogue-release.env`, a required raw Compose environment
file outside the Git checkout. These keys intentionally have no entries in the
API's Compose `environment` block: that block would override the release file.
Dokploy's generated `.env` and saved environment are no longer authoritative for
these two keys. Keep credentials in the separate existing `planetscale.env` file.

For a validated release, archive the existing release file, image and effective
Compose configuration, then atomically replace the two-key release file and
recreate only the API. Verify the expected import, card routes, unchanged visual
artifacts and rollback before recording publication. Do not change model, camera,
threshold, grading or scraper settings as part of a catalogue selection update.
To roll back, atomically restore the archived release file and recreate only the
API with its retained image. Older rollback procedures that edit only Dokploy's
`.env` must also restore this release file once this deployment change is active.

A missing release file fails Compose validation. A normal Git redeploy reads the
same external file, even if its generated `.env` contains stale catalogue keys.
Future deployments must preserve this file and must not add competing selector
entries to the Compose `environment` block. The server's backup archives retain
the pre-migration Compose and environment for an initial migration rollback.

## STAGING-ACCURACY-007/008 — 2026-10-01

User explicitly approved each change. Accuracy-007 added a card name/language
guard to owner-first URL resolution; its 215 unit tests passed, but live negative
verification still accepted the wrong Victini URL. That chain was halted.
Read-only catalogue inspection found the actual bypass: Arctibax's primary URL
is null, and the legacy unowned-SKU fallback returned before the read-only guard.

Accuracy-008 moves the read-only identity guard before that fallback. All 216
API tests pass, including the exact primary-null/grouped-listing regression.
Deployed only the API through the bounded SSH/Compose script. The live probe
returns 409 for Victini on Arctibax and confirms neither card nor URL was saved.
API container is `20e7f885389d`; web/scraper IDs remain unchanged. Runtime
`cardmarket.py` SHA-256 matches local source:
`20367845ccc41b485040411e31349350f4663886994f74dec4bbe147e7427b87`.
Health is ready with the same validated import, 48,652 cards and 37,755 vectors.
No PlanetScale data, credentials, thresholds, web or scraper were changed.
Both downloaded English Fuecoco V1/V2 photos passed the live Flutter finish
selection/confirmation/history/test-portfolio flow against accuracy-008.
Evidence is saved in the Flutter repository as
`docs/scan-variant-selection-accuracy-008.json` and
`docs/scan-variant-quarantine-live.json`.

The previous accuracy-007 image/source are retained as
`bindergem-scan-staging-rollback:staging-accuracy-008` and
`/etc/bindergem-scan-staging/rollback-staging-accuracy-008/`. Accuracy-007 has its own
matching rollback image/directory. Local deployment log:
`/tmp/bindergem-scan-staging-accuracy-008-deploy.log`. Changes remain uncommitted/unpushed;
include the complete tested runtime changes before a future Git-triggered rollout.

## STAGING-ACCURACY-006 — 2026-10-01

User explicitly approved STAGING-ACCURACY-006 in this chat. Applied only to the
BinderGem Scan staging API via SSH and `docker compose ... build api` followed by
`up -d --no-deps api`; no Git push/deployment hook was used. Web and scraper
container IDs remained `3dfcfe247c40` and `66b2a00e20b3`. API changed from
`61dd9b739ad1` to `284ea2331c99`; runtime checksums matched the local seven-file
patch. Health returned ready with the same validated PlanetScale snapshot.

Changes: bounded visual orientation fallback before OCR; gameplay-number
filtering (HP/level/Pokedex/weakness are not collector evidence); BASIC/STAGE name
boilerplate filtering; variant-title identity quarantine and a 409 rejection of
conflicting linked listings; ranking policy `rank-v5`. Good portrait crops need
one embedding; sideways crops try both portrait directions, weak portrait crops
try 180 degrees. Orientation changes require the existing visual floor and a
material improvement of at least the existing gap. OCR runs once after selection.

PlanetScale `pokesingle/pokesingle-db/main` remained read-only. No mappings,
vectors, credentials, thresholds or `ENABLE_MATCHED=false` were changed. The
bad Arctibax/Victini source linkage is quarantined, not erased from PlanetScale;
source-data correction still requires a separately reviewed snapshot change.

Validation before rollout: 214 API tests passed (one pre-existing Starlette
deprecation warning). Paired recognition on the same 36 stored diagnostic JPEGs,
using a separate process and in-memory result database, improved correct top
identities from 28/34 positive probes to 32/34. No previously correct identity
regressed; no hypothetical false confident acceptance occurred with automatic
matching enabled only in memory. Arctibax variant contamination disappeared.
These are stress probes, not a representative camera accuracy benchmark.

Rollback image: `bindergem-scan-staging-rollback:staging-accuracy-006`.
Protected source archive, image name and before/after container inventory:
`/etc/bindergem-scan-staging/rollback-staging-accuracy-006/`. The deployment script rolls
back its bounded source files and retags the preserved image if build/restart or
readiness verification fails. Proposed orientation source is moved into that
archive on rollback, not deleted. Preserve existing source edits to the variant
history endpoint/schema and generated Compose routing.

Runtime source was deployed without committing/pushing. A future Git rollout
must include these changes (and earlier staging variant/history changes) or it
can revert staging behavior. Live app and variant-feedback results are recorded
in the Flutter repository's `docs/scan-edge-case-fixes.md` after verification.

## Connection and operating model

The existing Dokploy BinderGem Scan service uses `compose.dokploy.yaml`. Its API defaults
to `CATALOGUE_BACKEND=planetscale`; other Compose files and local development still
default to SQLite. Only the API receives database credentials, never the web build.

Create a dedicated `bindergem-bindergem-scan-staging` user-defined role on `bindergem-catalogue/main`
with **only** `pg_read_all_data`. The loader rejects admin/write roles and requires
hostname-verified TLS. Save `PLANETSCALE_DATABASE_URL=<connection URL>` in a
root-owned mode-0600 file on the staging host:
`/etc/bindergem-scan-staging/planetscale.env`. This is outside Dokploy's Git checkout;
automatic redeploys retain it. `PLANETSCALE_ENV_FILE` may select a different secret
file. Never commit the URL or put it in frontend variables or build arguments.

At API startup one read-only, repeatable-read transaction fetches the pinned
`PS-IMPORT-001-20261001` validated snapshot from schema
`pokesingle_import_20261001`. Catalogue and listing rows are checked against the
import digests and cached in an attached **in-memory** SQLite database for existing
FTS, mapping and variant logic. Every vector checksum and aggregate is checked,
and original manifest ID order is preserved. Vector arrays remain in memory;
old local catalogue rows and NPY bundles are not the recognition source.

All shared cache entry points, including cursor reads and cleanup, are
serialized with a reentrant lock. This prevents SQLite mutex/Python-authorizer
lock inversion across API and scan worker threads while keeping write protection.

Scan logs include a safe `X-Scan-Trace` correlation ID, upload byte count,
response status and stage timings. No request bodies, images, OCR text or
credentials are included. On Linux, `SIGUSR1` dumps thread stacks (not locals)
to API stderr for diagnosing a stall before restarting the service.

Restart the API to load a newly published snapshot, after explicitly updating
`PLANETSCALE_IMPORT_ID` if appropriate. This is a pinned snapshot cache, not a
live per-request database lookup. A cloud/model/checksum failure prevents startup;
there is no silent fallback to local catalogue data. Health exposes
`catalogue_backend` and `catalogue_import_id` for deployment verification.

Sessions, scan results, captures, helper credentials/jobs, scraper budgets, and
new price samples remain local operational data. Original image/model binaries
remain on the existing volume. Catalogue/mapping writes are blocked with a clear
409 response; already-linked listing/finish choices still work and are saved to
the scan without editing the cloud catalogue.

Rollback: preserve the previous API image and use `CATALOGUE_BACKEND=sqlite` in
Dokploy's environment, then redeploy the API. Existing local catalogue/vector
files are retained. No cloud schema changes or deletions are needed.
# Variant history deployment and catalogue correction — 2026-10-01

Approved changes `STAGING-VARIANTS-004` and `PS-FUECOCO-005`:

- Session history now includes the existing `chosen_cardmarket_url` column;
  no operational schema migration was needed. Flutter confirmation passes the
  chosen listing and history/portfolio preserve it.
- Corrected the English `en:sv01-036` URL and its helper in
  `pokesingle/pokesingle-db/main`, schema `pokesingle_import_20261001`, from
  Chinese promo `Fuecoco-V2-SV-PCS036` to English `Fuecoco-V1-SVI036`.
  The guarded MCP transaction recomputed the validated cards digest and
  recorded the old/new values in the manifest's `corrections` array.
  Digests: `f95b291e50ac3e28be12eec0fd4bd01d` →
  `9b9ae1b795960b24cc6a96bc6179ff42`. No vectors or IDs were deleted.
- The API alone was rebuilt/recreated using the existing Dokploy-generated
  compose file. Startup checksum verification passed with 48,652 cards and
  37,755 indexed pad references. Runtime PlanetScale access remains read-only.
- 204 API tests passed. Simulator UI confirmation/history/portfolio tests
  passed for both downloaded Fuecoco V1/V2 photos. Thresholds are unchanged.

API rollback image: `bindergem-scan-staging-rollback:staging-variants-004`;
original runtime files/compose archive:
`/etc/bindergem-scan-staging/rollback-staging-variants-004/code-before.tar.gz`.
The SQL correction and rollback are also archived with mode 0600 in that
same remote rollback directory. Runtime file checksums match the tested local
files. Source edits remain local/unpushed; a future Git-based deploy must
include these edits or it will revert the history-response improvement.
The separate guarded SQL correction/rollback files are preserved locally in
`/tmp/pokesingle-planetscale-import.RTbfND/fuecoco-correction.sql` and
`fuecoco-rollback.sql`. Database rollback requires explicit operator direction;
restoring the old API does not require reverting the corrected catalogue URL.
