# polarsteps2adventurelog

Import a [Polarsteps](https://polarsteps.com) data export into a self-hosted
[AdventureLog](https://github.com/seanmorley15/AdventureLog) instance via its REST API.

## What it does

For every trip in the Polarsteps `user_data` export it creates in AdventureLog:

| Polarsteps | AdventureLog | API call |
|---|---|---|
| trip (`trip/<name>/trip.json`) | trip (collection, `type: "trip"`) with start/end date, timezone, summary | `POST /api/collections/` |
| step (`all_steps[]`) | location with lat/lon and a **visit** at the step's start time — reusing an existing matching place if one exists (dedupe) | `POST /api/locations/check-duplicates/`, then `POST /api/locations/` or `POST /api/locations/{id}/collections/{cid}/`, then `POST /api/visits/` |
| step text (`description`) | **visit notes** ("what we did" belongs to the visit, never to the place) + day-related **plan comment** on the step's day-plan entry | `POST /api/visits/` (`notes`), `POST /api/collections/{cid}/comments/` with `placement` = itinerary item |
| step day | itinerary item placing the visit on the matching trip day | `POST /api/collections/{id}/itinerary-items/` |
| photo (`media.json` + `photos/*.jpg`) | image attached to the step's location | `POST /api/images/` (multipart) |
| trip cover photo | primary image of the collection (best effort) | `PATCH /api/collections/{id}/` |

The import is **idempotent**: a state file maps Polarsteps ids to AdventureLog uuids,
so re-running it does not create duplicates.

## Requirements

- Python 3.9+ (standard library only, no pip installs)
- An AdventureLog API key: in AdventureLog go to **Settings → Security → API keys**
  and create a key (`al_...`). Scripts send it as the header `X-API-Key: al_...`.

## Usage

```bash
# export your data in the Polarsteps app: Settings → Export data (produces user_data.zip)
unzip user_data.zip -d polarsteps-export

python3 polarsteps2adventurelog.py \
    --export-dir polarsteps-export/user_data \
    --url https://adventurelog.example.com \
    --api-key al_... \
    --visibility private
```

Credentials can also be supplied via environment variables:

```bash
export ADVENTURELOG_URL=https://adventurelog.example.com
export ADVENTURELOG_API_KEY=al_...
python3 polarsteps2adventurelog.py --export-dir polarsteps-export/user_data
```

### Options

```
--trips NAME [NAME ...]   only import these trip folders (default: all)
--visibility VISIBILITY   private | signed_in | unlisted | public (default: private)
--skip-media              do not upload photos
--skip-itinerary          do not place steps on the trip's days
--force                   re-import even if the state file already has entries
--regeocode               re-run reverse geocoding (WorldTravel) for all locations lacking a country
--dedupe                  merge duplicate locations into one place (moves visits, day-plan
                          entries, photos and collection memberships, then deletes the copies)
--coalesce-visits         merge consecutive same-place steps of each trip into one multi-day
                          visit (first step start .. next different step start), concatenating
                          all visit notes; the day-plan entry gets span_end_index
--move-notes-to-day-comments
                          repair mode: post each step's text as a day-related plan comment on
                          its day-plan entry, clear location descriptions, and strip step texts
                          from visit notes
--notes-to-visits         put the step texts on the visits (notes, one dated line per
                          step) and clear location descriptions — step text is "what we
                          did", never a place description
--no-dedupe               during import, always create a new location per step
--dry-run                 print the planned API calls without writing anything
--state-file PATH         state file for idempotent re-runs
                          (default: .polarsteps2adventurelog-state.json)
--delay SECONDS           delay between API calls (default: 0.15)
```

Never commit the state file or your API key — the repo's `.gitignore` excludes the
default state file, and the key is only read from argv/env.

## Deduplication

The same place visited on several trips (e.g. your home town at the start and end of
every trip) should be **one** location with several visits, not N copies. The importer
uses AdventureLog's own duplicate detection (`POST /api/locations/check-duplicates/`,
name + distance matching) before creating a location and reuses the best match when
found. To clean up duplicates that already exist:

```bash
python3 polarsteps2adventurelog.py --export-dir user_data --url ... --api-key ... --dedupe
```

`--dedupe` groups locations with the server's duplicate check and merges each group into
the copy with the most photos/visits: visits, day-plan placements, photos (re-uploaded from
the export) and collection memberships are moved over, then the duplicate is deleted. The
state file is updated so re-runs stay consistent. Use `--dedupe --dry-run` to preview.

## Step texts as day comments

A Polarsteps step description is what you did that day, not a description of the place.
The importer therefore does **not** put it on the location; it posts it as a comment in
the trip's *plan* thread attached to that day's plan entry (`placement` = itinerary item,
so it shows on the right day):

```
POST /api/collections/{id}/comments/  {"thread": "plan", "placement": "<item uuid>", "body": "..."}
```

For data imported before this behaviour, run the repair mode (idempotent, `--dry-run`
supported). Complementary to the day comments, the step texts also live in the **visit notes**
(one dated line per step; multi-day stays share one visit). Location descriptions are
left empty — a polarsteps step text is "what we did", never a description of the place:

```bash
python3 polarsteps2adventurelog.py --export-dir user_data --url ... --api-key ... --notes-to-visits
```

```bash
python3 polarsteps2adventurelog.py --export-dir user_data --url ... --api-key ... --move-notes-to-day-comments
```

## Multi-day stays

Polarsteps records one step per day even when you stay several days in the same place.
`--coalesce-visits` turns each run of consecutive same-place steps within a trip into a
single visit spanning first-step-start to next-different-step-start (or trip end), merging
all notes (visit notes + step descriptions) into that visit, and collapses the day-plan
entries into one item with `span_end_index`:

```bash
python3 polarsteps2adventurelog.py --export-dir user_data --url ... --api-key ... --coalesce-visits
```

Runs are computed per trip, so the home town at the start and end of different trips stays
separate visits. Use `--coalesce-visits --dry-run` to preview.

## Troubleshooting

**WorldTravel shows no visited countries.** AdventureLog derives country/region/city from
reverse geocoding. It is queued as a background job when a location is saved; this tool
creates each step's visit via `POST /api/visits/`, which runs the geocoding synchronously.
If the background job never ran (e.g. no worker) and locations have no country, re-run the
lookup for all unresolved locations:

```bash
python3 polarsteps2adventurelog.py --export-dir user_data --url ... --api-key ... --regeocode
```

**Images appear broken (URLs point at `http://127.0.0.1:8000/media/...`).** AdventureLog
builds media URLs from the `PUBLIC_URL` env var (default `http://127.0.0.1:8000`) and serves
`/media/` through nginx's `X-Accel-Redirect: /protectedMedia/` in production. So on the
server set `PUBLIC_URL=https://your-public-host` and expose the instance through the
all-in-one image's nginx entrypoint — pointing a proxy straight at the backend/frontend
port leaves media responses empty.

## Notes / limitations

- Polarsteps weather (condition/temperature) has no counterpart on an AdventureLog
  location and is not imported.
- Step end times are usually empty in Polarsteps exports; only the start time becomes
  the visit time.
- Media without a matching step, or whose file is missing from the export, is skipped
  with a warning.

## Development

Lint and type-check (config in `pyproject.toml`):

```bash
ruff check . && ruff format --check . && pyright .
```

Tests (stdlib `unittest`, no network — the API client is faked):

```bash
python3 -m unittest discover -s tests -v     # or: pytest
```
