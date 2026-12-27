#!/usr/bin/env python3
"""
polarsteps2adventurelog — import a Polarsteps data export into AdventureLog via the REST API.

Reads a Polarsteps ``user_data`` export (the folder containing ``user/`` and ``trip/``)
and creates, for every trip:

  * a trip (collection of type ``trip``) with start/end date, timezone and description
  * one location per Polarsteps step, including a visit with the step's start time
  * the step placed on the matching day of the trip's itinerary
  * all photos of the step attached to the location (multipart upload)
  * the trip's cover photo set as the collection's primary image (best effort)

Usage:
    python3 polarsteps2adventurelog.py --export-dir /path/to/user_data \
        --url https://adventurelog.example.com --api-key al_... [options]

Credentials can also come from the environment:
    ADVENTURELOG_URL, ADVENTURELOG_API_KEY

The tool is idempotent: a state file maps Polarsteps ids to AdventureLog uuids so
re-running the import does not create duplicates.

Requires Python 3.9+ (stdlib only).
"""

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

DEFAULT_STATE_FILE = ".polarsteps2adventurelog-state.json"

VISIBILITY_MAP = {"private", "signed_in", "unlisted", "public"}


class ApiError(Exception):
    def __init__(self, status, body, path):
        self.status = status
        self.body = body
        self.path = path
        super().__init__(f"HTTP {status} on {path}: {body[:400]}")


class AdventureLogClient:
    def __init__(self, base_url, api_key, delay=0.15, timeout=120, verbose=False):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.delay = delay
        self.timeout = timeout
        self.verbose = verbose

    def request(self, method, path, json_body=None, multipart=None):
        # this server answers 308 for paths with a trailing slash — use slash-free paths
        if path != "/":
            path = path.rstrip("/")
        url = self.base_url + path
        data = None
        headers = {
            "X-API-Key": self.api_key,
            "Accept": "application/json",
            # the frontend proxy rejects cross-site POSTs without these
            "Origin": self.base_url,
            "Referer": self.base_url + "/",
        }
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif multipart is not None:
            data, content_type = encode_multipart(multipart.get("fields", {}),
                                                  multipart.get("files", []))
            headers["Content-Type"] = content_type

        last_error = None
        for attempt in range(4):
            if attempt:
                wait = 2 ** attempt
                print(f"  retry {attempt} for {method} {path} in {wait}s ...", file=sys.stderr)
                time.sleep(wait)
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                time.sleep(self.delay)
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                if e.code == 429 or e.code >= 500:
                    retry_after = e.headers.get("Retry-After")
                    if retry_after:
                        try:
                            time.sleep(float(retry_after))
                        except ValueError:
                            pass
                    last_error = ApiError(e.code, body, path)
                    continue
                raise ApiError(e.code, body, path) from None
            except urllib.error.URLError as e:
                last_error = ApiError(0, str(e), path)
                continue
        raise last_error


def encode_multipart(fields, files):
    """fields: dict[str, str]; files: list of (field, filename, content_type, bytes)."""
    boundary = "----polarsteps2adventurelog" + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    for field, filename, content_type, data in files:
        parts.append(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
             f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n').encode("utf-8")
            + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def epoch_to_local(epoch, tz):
    return datetime.fromtimestamp(float(epoch), tz)


def iso(dt):
    return dt.isoformat()


def find_trips(export_dir):
    trip_root = os.path.join(export_dir, "trip")
    if not os.path.isdir(trip_root):
        raise SystemExit(f"no 'trip' folder in {export_dir} — is this a polarsteps user_data export?")
    trips = []
    for name in sorted(os.listdir(trip_root)):
        trip_json = os.path.join(trip_root, name, "trip.json")
        if os.path.isfile(trip_json):
            trips.append((name, load_json(trip_json)))
    return trips


def import_trip(client, export_dir, trip_dir, trip, media, args, state):
    tz_name = trip.get("timezone_id") or "UTC"
    tz = ZoneInfo(tz_name)
    name = (trip.get("name") or trip_dir).strip()
    start_dt = epoch_to_local(trip["start_date"], tz)
    end_dt = epoch_to_local(trip["end_date"], tz)
    summary = (trip.get("summary") or "").strip() or None

    trip_state = state.setdefault("trips", {}).setdefault(trip_dir, {"steps": {}, "media": {}})
    if trip_state.get("collection_id") and not args.force:
        print(f"[skip] trip '{name}' ({trip_dir}) already imported as collection "
              f"{trip_state['collection_id']} (use --force to re-import)")
        return trip_state["collection_id"]

    print(f"[trip] '{name}' ({trip_dir}): {len(trip['all_steps'])} steps, {len(media)} media items")

    # 1. create the trip (collection)
    coll_body = {
        "name": name[:200],
        "type": "trip",
        "start_date": start_dt.date().isoformat(),
        "end_date": end_dt.date().isoformat(),
        "timezone": tz_name,
        "visibility": args.visibility,
        "is_public": args.visibility == "public",
    }
    if summary:
        coll_body["description"] = summary
    if args.dry_run:
        print(f"  [dry-run] POST /api/collections/ {json.dumps(coll_body)}")
    else:
        coll = client.request("POST", "/api/collections/", json_body=coll_body)
        trip_state["collection_id"] = coll["id"]
        save_state(args)
        print(f"  created collection {coll['id']} ({coll.get('name')!r}, "
              f"{coll.get('start_date')}..{coll.get('end_date')})")
    coll_id = trip_state.get("collection_id")

    steps = sorted(trip["all_steps"], key=lambda s: s.get("start_time") or 0)
    cover_media_id = (trip.get("cover_photo") or {}).get("media_id")

    # 2. one location + visit per step, placed on the trip day
    step_to_location = {}
    for idx, step in enumerate(steps):
        loc = step.get("location") or {}
        step_tz_name = step.get("timezone_id") or tz_name
        step_tz = ZoneInfo(step_tz_name)
        start = epoch_to_local(step["start_time"], step_tz) if step.get("start_time") else None
        end = epoch_to_local(step["end_time"], step_tz) if step.get("end_time") else None
        step_name = (step.get("display_name") or step.get("name") or "").strip()[:200] or f"Step {step['id']}"

        if str(step["id"]) in trip_state["steps"] and not args.force:
            entry = trip_state["steps"][str(step["id"])]
            step_to_location[step["id"]] = entry["location_id"]
            print(f"  [skip] step {step['id']} '{step_name}' -> {entry['location_id']}")
            continue

        loc_body = {
            "name": step_name,
            "description": (step.get("description") or "").strip() or None,
            "collections": [coll_id],
        }
        if loc.get("lat") is not None and loc.get("lon") is not None:
            loc_body["latitude"] = loc["lat"]
            loc_body["longitude"] = loc["lon"]
        full_detail = (loc.get("full_detail") or "").strip()
        if full_detail and full_detail != step_name:
            loc_body["location"] = full_detail[:200]

        if args.dry_run:
            visit_start = iso(start) if start else None
            print(f"  [dry-run] POST /api/locations/ name={step_name!r} "
                  f"lat={loc_body.get('latitude')} lon={loc_body.get('longitude')} "
                  f"then POST /api/visits/ start={visit_start}")
            continue
        location = client.request("POST", "/api/locations/", json_body=loc_body)
        loc_id = location["id"]
        # Create the visit via its own endpoint: VisitViewSet.perform_create runs
        # geocode_and_assign_location synchronously, which fills country/region/city
        # (WorldTravel) and marks them visited. Embedding the visit in the location
        # create only queues a background job that may never run.
        visit = client.request("POST", "/api/visits/", json_body={
            "location": loc_id,
            "start_date": iso(start) if start else None,
            "end_date": iso(end) if end else None,
            "timezone": step_tz_name,
            "notes": f"Imported from Polarsteps (step {step['id']})",
        })
        visit_id = visit["id"] if visit else None
        trip_state["steps"][str(step["id"])] = {"location_id": loc_id, "visit_id": visit_id}
        save_state(args)
        step_to_location[step["id"]] = loc_id
        print(f"  location {loc_id} '{step_name}' (visit {visit_id})")

        # 3. place the visit on the matching trip day
        if visit_id and not args.skip_itinerary:
            item = {"content_type": "visit", "object_id": visit_id, "order": idx}
            if start:
                item["date"] = start.date().isoformat()
            try:
                client.request("POST", f"/api/collections/{coll_id}/itinerary-items/", json_body=item)
            except ApiError as e:
                if e.status == 400 and start:
                    # day-based trip: use 1-based day index instead of a date
                    day_index = max(1, (start.date() - start_dt.date()).days + 1)
                    item = {"content_type": "visit", "object_id": visit_id,
                            "day_index": day_index, "order": idx}
                    client.request("POST", f"/api/collections/{coll_id}/itinerary-items/", json_body=item)
                else:
                    raise
            print(f"    itinerary day {item.get('date') or item.get('day_index')}")

    # 4. upload photos to their locations
    cover_image_id = None
    if not args.skip_media:
        for m in sorted(media, key=lambda m: m.get("id") or 0):
            mid = str(m.get("id"))
            if mid in trip_state["media"] and not args.force:
                if cover_media_id is None and m.get("id") == cover_media_id:
                    cover_image_id = trip_state["media"][mid]
                print(f"  [skip] media {mid}")
                continue
            loc_id = step_to_location.get(m.get("step_id"))
            rel = m.get("file")
            path = os.path.join(export_dir, rel) if rel else None
            if not loc_id or not path or not os.path.isfile(path):
                print(f"  [warn] media {mid}: no location or file missing ({rel}) — skipped")
                continue
            if args.dry_run:
                print(f"  [dry-run] POST /api/images/ (multipart) {os.path.basename(path)} -> location {loc_id}")
                continue
            with open(path, "rb") as f:
                data = f.read()
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            filename = os.path.basename(path)
            resp = client.request("POST", "/api/images/", multipart={
                "fields": {
                    "content_type": "location",
                    "object_id": loc_id,
                    "source": "upload",
                },
                "files": [("image", filename, ctype, data)],
            })
            image_id = resp.get("id") if isinstance(resp, dict) else None
            if image_id:
                trip_state["media"][mid] = image_id
                save_state(args)
                if m.get("id") == cover_media_id:
                    cover_image_id = image_id
                print(f"  image {image_id} <- {filename} ({len(data)//1024} KiB)")

    # 5. cover photo as the trip's primary image (best effort)
    if cover_image_id and coll_id and not args.dry_run:
        try:
            client.request("PATCH", f"/api/collections/{coll_id}/",
                           json_body={"primary_image_id": cover_image_id})
            print(f"  set collection primary image {cover_image_id}")
        except ApiError as e:
            print(f"  [warn] could not set primary image: {e}")

    save_state(args)
    return coll_id


def load_state(args):
    if os.path.isfile(args.state_file):
        return load_json(args.state_file)
    return {"trips": {}}


def save_state(args):
    if args.dry_run:
        return
    tmp = args.state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(args._state, f, indent=1)
    os.replace(tmp, args.state_file)


def regeocode_all(client, args):
    """Re-run reverse geocoding for every location that has no country yet.

    AdventureLog fills country/region/city (WorldTravel) from a background job queued
    on location save, or synchronously when a visit is created/updated. If that job never
    ran (e.g. no worker), PATCHing any visit of the location re-triggers the lookup.
    """
    locations = client.request("GET", "/api/locations/?page_size=1000")
    locations = locations.get("results", []) if isinstance(locations, dict) else locations
    visits = client.request("GET", "/api/visits/?page_size=1000")
    visits = visits.get("results", []) if isinstance(visits, dict) else visits
    by_location = {}
    for v in visits:
        by_location.setdefault(v.get("location"), []).append(v)

    fixed = already = 0
    for loc in locations:
        if loc.get("country"):
            already += 1
            continue
        vs = by_location.get(loc["id"]) or []
        if not vs:
            print(f"  [warn] no visit for location {loc['name']!r} — cannot trigger geocode")
            continue
        client.request("PATCH", f"/api/visits/{vs[0]['id']}", json_body={"notes": vs[0].get("notes")})
        fixed += 1
        print(f"  regeocoded {loc['name']!r}")
        time.sleep(1.1)  # be nice to the OSM reverse geocoder
    print(f"regeocode done: {fixed} fixed, {already} already resolved, {len(locations)} locations total")


def main():
    p = argparse.ArgumentParser(
        description="Import a Polarsteps user_data export into AdventureLog via the REST API.")
    p.add_argument("--export-dir", required=True, help="polarsteps user_data folder (contains trip/ and user/)")
    p.add_argument("--url", default=os.environ.get("ADVENTURELOG_URL"),
                   help="AdventureLog base URL (or env ADVENTURELOG_URL)")
    p.add_argument("--api-key", default=os.environ.get("ADVENTURELOG_API_KEY"),
                   help="AdventureLog API key, al_... (or env ADVENTURELOG_API_KEY)")
    p.add_argument("--trips", nargs="*", default=None,
                   help="only import these trip folder names (default: all)")
    p.add_argument("--visibility", default="private", choices=sorted(VISIBILITY_MAP),
                   help="visibility for created trips (default: private)")
    p.add_argument("--skip-media", action="store_true", help="do not upload photos")
    p.add_argument("--skip-itinerary", action="store_true", help="do not place steps on trip days")
    p.add_argument("--force", action="store_true", help="re-import even if the state file has entries")
    p.add_argument("--regeocode", action="store_true",
                   help="do not import; re-run reverse geocoding (WorldTravel country/region/city) "
                        "for all locations that lack a country, by re-saving one of their visits")
    p.add_argument("--dry-run", action="store_true", help="print planned API calls without sending writes")
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE,
                   help=f"state file for idempotent re-runs (default: {DEFAULT_STATE_FILE})")
    p.add_argument("--delay", type=float, default=0.15, help="seconds between API calls (default: 0.15)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    if not args.url or not args.api_key:
        p.error("--url/--api-key or ADVENTURELOG_URL/ADVENTURELOG_API_KEY are required")
    if args.dry_run and not args.api_key:
        args.api_key = "dry-run"

    args._state = load_state(args)
    client = AdventureLogClient(args.url, args.api_key, delay=args.delay, verbose=args.verbose)

    if not args.dry_run:
        account = client.request("GET", "/api/account/")
        print(f"connected to {args.url} as {account['user']['username']}")

    if args.regeocode:
        regeocode_all(client, args)
        return

    trips = find_trips(args.export_dir)
    if args.trips:
        wanted = set(args.trips)
        trips = [(d, t) for d, t in trips if d in wanted or str(t.get("id")) in wanted]
    if not trips:
        raise SystemExit("no trips found to import")

    for trip_dir, trip in trips:
        media_path = os.path.join(args.export_dir, "trip", trip_dir, "media.json")
        media = load_json(media_path).get("media", []) if os.path.isfile(media_path) else []
        import_trip(client, args.export_dir, trip_dir, trip, media, args, args._state)

    print("done.")


if __name__ == "__main__":
    main()
