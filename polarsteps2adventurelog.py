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
import base64
import html
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from datetime import timezone as dt_timezone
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
        if path != "/" and not path.startswith("http"):
            path = path.rstrip("/")
        url = path if path.startswith("http") else self.base_url + path
        data = None
        headers = {
            "X-API-Key": self.api_key,
            "Accept": "application/json",
            # the frontend proxy rejects cross-site POSTs without these
            "Origin": self.base_url,
            "Referer": self.base_url + "/",
        }
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        elif multipart is not None:
            data, content_type = encode_multipart(multipart.get("fields", {}), multipart.get("files", []))
            headers["Content-Type"] = content_type

        last_error = None
        for attempt in range(4):
            if attempt:
                wait = 2**attempt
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
        assert last_error is not None
        raise last_error


def encode_multipart(fields, files):
    """fields: dict[str, str]; files: list of (field, filename, content_type, bytes)."""
    boundary = "----polarsteps2adventurelog" + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for field, filename, content_type, data in files:
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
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
        print(
            f"[skip] trip '{name}' ({trip_dir}) already imported as collection "
            f"{trip_state['collection_id']} (use --force to re-import)"
        )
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
        print(
            f"  created collection {coll['id']} ({coll.get('name')!r}, "
            f"{coll.get('start_date')}..{coll.get('end_date')})"
        )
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

        # deduplicate against existing locations (server-side name+distance matching)
        existing_id = None
        if not args.no_dedupe and loc.get("lat") is not None and loc.get("lon") is not None:
            res = client.request(
                "POST",
                "/api/locations/check-duplicates/",
                json_body={"name": step_name, "latitude": loc["lat"], "longitude": loc["lon"]},
            )
            matches = (res or {}).get("matches") or []
            if matches:
                existing_id = matches[0]["id"]
                print(
                    f"  [dedupe] '{step_name}' matches existing {existing_id} "
                    f"({matches[0].get('distance_meters')}m, score {matches[0].get('score')}) — reusing it"
                )

        if existing_id:
            # reuse the existing place: add it to this trip, then attach the visit
            loc_id = existing_id
            if not args.dry_run:
                if coll_id:
                    client.request("POST", f"/api/locations/{loc_id}/collections/{coll_id}/")
                visit = client.request(
                    "POST",
                    "/api/visits/",
                    json_body={
                        "location": loc_id,
                        "start_date": iso(start) if start else None,
                        "end_date": iso(end) if end else None,
                        "timezone": step_tz_name,
                        "notes": (step.get("description") or "").strip() or None,
                    },
                )
                visit_id = visit["id"] if visit else None
                trip_state["steps"][str(step["id"])] = {"location_id": loc_id, "visit_id": visit_id}
                save_state(args)
                print(f"  reused location {loc_id} '{step_name}' (visit {visit_id})")
            else:
                visit_id = None
                print(f"  [dry-run] would reuse location {loc_id} for '{step_name}'")
        else:
            loc_body = {
                "name": step_name,
                # the polarsteps step text is "what we did", not a place description —
                # it becomes a day-related plan comment below, not the location description
                "collections": [coll_id],
            }
            if loc.get("lat") is not None and loc.get("lon") is not None:
                loc_body["latitude"] = loc["lat"]
                loc_body["longitude"] = loc["lon"]
            full_detail = (loc.get("full_detail") or "").strip()
            if full_detail:
                # the address line shown under the place name: "Ellwangen, Germany",
                # not the bare country (which is what polarsteps full_detail holds)
                loc_body["location"] = f"{step_name}, {full_detail}"[:200]

            if args.dry_run:
                visit_start = iso(start) if start else None
                print(
                    f"  [dry-run] POST /api/locations/ name={step_name!r} "
                    f"lat={loc_body.get('latitude')} lon={loc_body.get('longitude')} "
                    f"then POST /api/visits/ start={visit_start}"
                )
                continue
            location = client.request("POST", "/api/locations/", json_body=loc_body)
            loc_id = location["id"]
            # Create the visit via its own endpoint: VisitViewSet.perform_create runs
            # geocode_and_assign_location synchronously, which fills country/region/city
            # (WorldTravel) and marks them visited. Embedding the visit in the location
            # create only queues a background job that may never run.
            visit = client.request(
                "POST",
                "/api/visits/",
                json_body={
                    "location": loc_id,
                    "start_date": iso(start) if start else None,
                    "end_date": iso(end) if end else None,
                    "timezone": step_tz_name,
                    "notes": (step.get("description") or "").strip() or None,
                },
            )
            visit_id = visit["id"] if visit else None
            trip_state["steps"][str(step["id"])] = {"location_id": loc_id, "visit_id": visit_id}
            save_state(args)
            print(f"  location {loc_id} '{step_name}' (visit {visit_id})")

        step_to_location[step["id"]] = loc_id

        # 3. place the visit on the matching trip day (the step text lives in the
        #    visit notes, not in a comment and not on the location)
        if visit_id and not args.skip_itinerary:
            item = {"content_type": "visit", "object_id": visit_id, "order": idx}
            if start:
                item["date"] = start.date().isoformat()
            if args.dry_run:
                print(f"    [dry-run] itinerary item {item}")
            else:
                try:
                    client.request("POST", f"/api/collections/{coll_id}/itinerary-items/", json_body=item)
                except ApiError as e:
                    if e.status == 400 and start:
                        # day-based trip: use 1-based day index instead of a date
                        day_index = max(1, (start.date() - start_dt.date()).days + 1)
                        item = {"content_type": "visit", "object_id": visit_id, "day_index": day_index, "order": idx}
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
            resp = client.request(
                "POST",
                "/api/images/",
                multipart={
                    "fields": {
                        "content_type": "location",
                        "object_id": loc_id,
                        "source": "upload",
                    },
                    "files": [("image", filename, ctype, data)],
                },
            )
            image_id = resp.get("id") if isinstance(resp, dict) else None
            if image_id:
                trip_state["media"][mid] = image_id
                save_state(args)
                if m.get("id") == cover_media_id:
                    cover_image_id = image_id
                print(f"  image {image_id} <- {filename} ({len(data) // 1024} KiB)")

    # 5. cover photo as the trip's primary image (best effort)
    if cover_image_id and coll_id and not args.dry_run:
        try:
            client.request("PATCH", f"/api/collections/{coll_id}/", json_body={"primary_image_id": cover_image_id})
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


def paged_get(client, path):
    """GET a paginated list endpoint, following `next` (absolute or relative URLs)."""
    out = []
    while path:
        d = client.request("GET", path)
        if isinstance(d, dict):
            out.extend(d.get("results", []))
            path = d.get("next")
        else:
            out.extend(d)
            break
    return out


def find_duplicate_groups(client, locations):
    """Group locations using the server's own duplicate detection (name + distance)."""
    parent = {loc["id"]: loc["id"] for loc in locations}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for loc in locations:
        if loc.get("latitude") is None or loc.get("longitude") is None:
            continue
        res = client.request(
            "POST",
            "/api/locations/check-duplicates/",
            json_body={
                "name": loc.get("name") or "",
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "exclude_id": loc["id"],
            },
        )
        for m in (res or {}).get("matches", []):
            if m.get("id") in parent:
                parent[find(loc["id"])] = find(m["id"])

    groups = {}
    for loc in locations:
        groups.setdefault(find(loc["id"]), []).append(loc)
    return [g for g in groups.values() if len(g) > 1]


def image_file_map(state, export_dir):
    """Map AdventureLog image id -> local file in the polarsteps export (via state file)."""
    out = {}
    for trip_dir, t in state.get("trips", {}).items():
        mp = os.path.join(export_dir, "trip", trip_dir, "media.json")
        if not os.path.isfile(mp):
            continue
        media = {str(x["id"]): x for x in load_json(mp).get("media", [])}
        for mid, image_id in t.get("media", {}).items():
            if mid in media and media[mid].get("file"):
                out[image_id] = os.path.join(export_dir, media[mid]["file"])
    return out


def merge_duplicates(client, args):
    """Merge duplicate locations into one place per group.

    For each group (server-side name+distance matching) the canonical location keeps
    the most photos, then the most visits. Visits, day-plan placements, photos and
    collection memberships of the duplicates are moved onto the canonical location,
    then the duplicate is deleted. The state file is updated to match.
    """
    locations = paged_get(client, "/api/locations/?page_size=1000")
    groups = find_duplicate_groups(client, locations)
    if not groups:
        print("no duplicate locations found")
        return
    img_files = image_file_map(args._state, args.export_dir)
    state_merges = args._state.setdefault("merges", {})

    for group in groups:
        names = sorted({loc.get("name") for loc in group})
        print(f"[group] {names}: {len(group)} copies")
        for loc in group:
            print(
                f"    {loc['id']} lat={loc.get('latitude')} lon={loc.get('longitude')} "
                f"collections={len(loc.get('collections') or [])}"
            )
        if args.dry_run:
            print("  [dry-run] would merge into the copy with most photos/visits")
            continue

        details = {loc["id"]: client.request("GET", f"/api/locations/{loc['id']}") for loc in group}
        canonical = max(
            group,
            key=lambda loc: (
                len(details[loc["id"]].get("images") or []),
                len(details[loc["id"]].get("visits") or []),
                loc["id"],
            ),
        )["id"]
        print(f"  canonical: {canonical} ({details[canonical].get('name')!r})")

        # union of collections
        cols = set()
        for loc in group:
            cols.update(loc.get("collections") or [])
        if cols:
            client.request("PATCH", f"/api/locations/{canonical}", json_body={"collections": sorted(cols)})

        for dup in group:
            if dup["id"] == canonical:
                continue
            dup_id = dup["id"]
            dd = details[dup_id]

            # an image we cannot re-upload from the export would be lost — skip this dup
            unmappable = [
                im["id"]
                for im in dd.get("images", [])
                if im["id"] not in img_files or not os.path.isfile(img_files[im["id"]])
            ]
            if unmappable:
                print(f"  [warn] {dup_id} has images not in the export state {unmappable} — left untouched")
                continue

            # move visits (creating a visit re-runs geocoding on the canonical location)
            visit_map = {}
            for v in dd.get("visits", []):
                new = client.request(
                    "POST",
                    "/api/visits/",
                    json_body={
                        "location": canonical,
                        "start_date": v.get("start_date"),
                        "end_date": v.get("end_date"),
                        "timezone": v.get("timezone"),
                        "notes": v.get("notes"),
                    },
                )
                if new:
                    visit_map[v["id"]] = new["id"]
                client.request("DELETE", f"/api/visits/{v['id']}")

            # move day-plan placements
            for cid in cols:
                items = client.request("GET", f"/api/collections/{cid}/itinerary-items")
                items = items if isinstance(items, list) else items.get("results", [])
                for it in items:
                    oid, ct = it.get("object_id"), it.get("content_type")
                    new_oid = canonical if oid == dup_id else visit_map.get(oid)
                    if new_oid is None:
                        continue
                    body = {
                        "content_type": ct,
                        "object_id": new_oid,
                        "order": it.get("order"),
                        "is_global": it.get("is_global"),
                        "is_optional": it.get("is_optional"),
                        "start_time": it.get("start_time"),
                        "end_time": it.get("end_time"),
                        "timezone": it.get("timezone"),
                        "span_end_index": it.get("span_end_index"),
                    }
                    if it.get("date"):
                        body["date"] = it["date"]
                    elif it.get("day_index") is not None:
                        body["day_index"] = it["day_index"]
                    body = {k: v for k, v in body.items() if v is not None}
                    client.request("POST", f"/api/collections/{cid}/itinerary-items/", json_body=body)
                    client.request("DELETE", f"/api/collections/{cid}/itinerary-items/{it['id']}")

            # move photos (re-upload from the export), then delete the old image
            for im in dd.get("images", []):
                src = img_files[im["id"]]
                with open(src, "rb") as f:
                    data = f.read()
                ctype = mimetypes.guess_type(src)[0] or "application/octet-stream"
                resp = client.request(
                    "POST",
                    "/api/images/",
                    multipart={
                        "fields": {"content_type": "location", "object_id": canonical, "source": "upload"},
                        "files": [("image", os.path.basename(src), ctype, data)],
                    },
                )
                new_img = resp.get("id") if isinstance(resp, dict) else None
                if new_img and im.get("is_primary"):
                    client.request("POST", f"/api/images/{new_img}/toggle-primary")
                client.request("DELETE", f"/api/images/{im['id']}")
                # remap state: polarsteps media id -> new image id
                for t in args._state.get("trips", {}).values():
                    for mid, old_img in list(t.get("media", {}).items()):
                        if old_img == im["id"]:
                            t["media"][mid] = new_img
                print(f"    moved image {im['id']} -> {new_img} ({os.path.basename(src)})")

            client.request("DELETE", f"/api/locations/{dup_id}")
            state_merges[dup_id] = canonical
            for t in args._state.get("trips", {}).values():
                for e in t.get("steps", {}).values():
                    if e.get("location_id") == dup_id:
                        e["location_id"] = canonical
                    if e.get("visit_id") in visit_map:
                        e["visit_id"] = visit_map[e["visit_id"]]
            save_state(args)
            print(f"  merged {dup_id} -> {canonical}")

    print("dedupe done.")


def coalesce_visits(client, args):
    """Merge consecutive same-place steps of a trip into one multi-day visit.

    For every trip, runs of consecutive steps at the same location become a single visit:
    start = first step's start, end = next different step's start (or trip end), and all
    notes (visit notes + step descriptions) are concatenated. The day-plan entry becomes
    one item with span_end_index. Runs are per trip, so the same place visited on
    different trips stays separate visits.
    """
    state = args._state
    merges = state.get("merges", {})
    for trip_dir, tstate in state.get("trips", {}).items():
        trip_path = os.path.join(args.export_dir, "trip", trip_dir, "trip.json")
        if not os.path.isfile(trip_path):
            print(f"[warn] no export for {trip_dir} — skipped")
            continue
        trip = load_json(trip_path)
        tz_name = trip.get("timezone_id") or "UTC"
        tz = ZoneInfo(tz_name)
        coll_id = tstate.get("collection_id")
        if not coll_id:
            continue
        steps = sorted(trip["all_steps"], key=lambda s: s.get("start_time") or 0)

        def canon_loc(step, _tstate=tstate):
            e = _tstate["steps"].get(str(step["id"]))
            if not e:
                return None
            return merges.get(e["location_id"], e["location_id"])

        runs = []
        for s in steps:
            loc = canon_loc(s)
            if loc is None:
                continue
            if runs and runs[-1]["loc"] == loc:
                runs[-1]["steps"].append(s)
            else:
                runs.append({"loc": loc, "steps": [s]})

        items = client.request("GET", f"/api/collections/{coll_id}/itinerary-items")
        items = items if isinstance(items, list) else items.get("results", [])

        for idx, run in enumerate(runs):
            run_steps = run["steps"]
            if len(run_steps) < 2:
                continue
            entry = [tstate["steps"].get(str(s["id"])) for s in run_steps]
            visit_ids = [e["visit_id"] for e in entry if e and e.get("visit_id")]
            if len(visit_ids) < 2:
                continue
            loc_id = run["loc"]
            start_epoch = run_steps[0]["start_time"]
            end_epoch = runs[idx + 1]["steps"][0]["start_time"] if idx + 1 < len(runs) else trip["end_date"]

            # the visit carries the dated "what we did" texts of the whole run
            note_lines = [
                f"{epoch_to_local(s['start_time'], tz).date().isoformat()}: {s['description'].strip()}"
                for s in run_steps
                if (s.get("description") or "").strip()
            ]
            notes = "\n".join(note_lines) or None

            first = visit_ids[0]
            body = {
                "start_date": iso(epoch_to_local(start_epoch, tz)),
                "end_date": iso(epoch_to_local(end_epoch, tz)),
                "timezone": tz_name,
                "notes": notes,
            }
            first_date = epoch_to_local(start_epoch, tz).date().isoformat()
            end_date = epoch_to_local(end_epoch, tz).date().isoformat()
            name = run_steps[0].get("display_name") or run_steps[0].get("name")
            print(
                f"[coalesce] {trip_dir}: {len(visit_ids)} visits at {name!r} "
                f"{first_date} .. {end_date} -> one visit {first}"
            )
            if args.dry_run:
                continue
            client.request("PATCH", f"/api/visits/{first}", json_body=body)
            for vid in visit_ids[1:]:
                client.request("DELETE", f"/api/visits/{vid}")

            run_dates = {epoch_to_local(s["start_time"], tz).date().isoformat() for s in run_steps}
            run_items = sorted(
                (it for it in items if it.get("object_id") == loc_id and it.get("date") in run_dates),
                key=lambda it: it.get("day_index") or 0,
            )
            if run_items:
                keep = run_items[0]
                last_day = max(it.get("day_index") or 1 for it in run_items)
                client.request(
                    "PATCH",
                    f"/api/collections/{coll_id}/itinerary-items/{keep['id']}",
                    json_body={"span_end_index": last_day},
                )
                for it in run_items[1:]:
                    client.request("DELETE", f"/api/collections/{coll_id}/itinerary-items/{it['id']}")

            for s in run_steps:
                e = tstate["steps"].get(str(s["id"]))
                if e:
                    e["visit_id"] = first
            save_state(args)
    print("coalesce done.")


def drop_day_comments(client, args):
    """Delete the plan-thread comments this tool created on imported trips.

    Step texts live on the visits now, so the day comments are dropped. Deletes every
    plan comment of every imported collection (and clears the state's day_comments map).
    """
    state = args._state
    for trip_dir, tstate in state.get("trips", {}).items():
        coll_id = tstate.get("collection_id")
        if not coll_id:
            continue
        res = client.request("GET", f"/api/collections/{coll_id}/comments/")
        found: list = []

        def walk(x, out):
            if isinstance(x, dict):
                if "body" in x:
                    out.append(x)
                for v in x.values():
                    walk(v, out)
            elif isinstance(x, list):
                for v in x:
                    walk(v, out)

        walk(res, found)
        plan_comments = [c for c in found if not c.get("is_story") and c.get("id")]
        for c in plan_comments:
            if args.dry_run:
                print(f"  [dry-run] DELETE comment {c['id']} ({c['body'][:40]!r})")
                continue
            client.request("DELETE", f"/api/comments/{c['id']}")
            print(f"  deleted comment {c['id']} on {trip_dir}: {c['body'][:40]!r}")
    state["day_comments"] = {}
    save_state(args)
    print("day comments dropped.")


def notes_to_visits(client, args):
    """Put the polarsteps step texts on the visits and clear location descriptions.

    A step text is "what we did", never a place description, so it belongs to the visit
    (notes), not to the location. Day-related plan comments stay as the per-day view.
    Multi-day stays share one visit — its notes get one dated line per step.
    Idempotent: only PATCHes when the text differs.
    """
    state = args._state
    merges = state.get("merges", {})
    for trip_dir, tstate in state.get("trips", {}).items():
        trip_path = os.path.join(args.export_dir, "trip", trip_dir, "trip.json")
        if not os.path.isfile(trip_path):
            print(f"[warn] no export for {trip_dir} — skipped")
            continue
        trip = load_json(trip_path)
        tz = ZoneInfo(trip.get("timezone_id") or "UTC")

        by_visit = {}
        for step in trip["all_steps"]:
            entry = tstate["steps"].get(str(step["id"]))
            if entry and entry.get("visit_id"):
                by_visit.setdefault(entry["visit_id"], []).append(step)

        for vid, steps in by_visit.items():
            lines = [
                f"{epoch_to_local(s['start_time'], tz).date().isoformat()}: {s['description'].strip()}"
                for s in sorted(steps, key=lambda x: x.get("start_time") or 0)
                if (s.get("description") or "").strip()
            ]
            text = "\n".join(lines) or None
            if args.dry_run:
                if text:
                    print(f"  [dry-run] visit {vid} notes <- {len(lines)} dated step text(s)")
                continue
            current = (client.request("GET", f"/api/visits/{vid}") or {}).get("notes")
            if (current or None) != text:
                client.request("PATCH", f"/api/visits/{vid}", json_body={"notes": text})
                print(f"  visit {vid}: notes set from {len(lines)} step text(s)")

        loc_ids = {merges.get(e["location_id"], e["location_id"]) for e in tstate["steps"].values()}
        for loc_id in loc_ids:
            if args.dry_run:
                continue
            detail = client.request("GET", f"/api/locations/{loc_id}") or {}
            if (detail.get("description") or "").strip():
                client.request("PATCH", f"/api/locations/{loc_id}", json_body={"description": None})
                print(f"  cleared location description of {detail.get('name')!r}")
    print("notes moved to visits.")


def fix_location_labels(client, args):
    """Repair the address line (``location``) of imported places.

    The import once stored the bare country name there ("Germany"), which reads oddly
    under a place name. Rewrite it to "<name>, <country>". Idempotent: once the label
    is no longer the bare country name (or empty), nothing is PATCHed.
    """
    locations = paged_get(client, "/api/locations/?page_size=1000")
    for loc in locations:
        lid = loc["id"]
        label = (loc.get("location") or "").strip()
        detail = client.request("GET", f"/api/locations/{lid}") or {}
        country = (detail.get("country") or {}).get("name") or ""
        name = detail.get("name") or loc.get("name") or ""
        if country and (not label or label == country):
            new = f"{name}, {country}"
            if args.dry_run:
                print(f"  [dry-run] {name}: location {label!r} -> {new!r}")
                continue
            client.request("PATCH", f"/api/locations/{lid}", json_body={"location": new})
            print(f"  {name}: location -> {new!r}")
    print("location labels fixed.")


def parse_iso(value):
    """Parse an ISO timestamp from the API ('...Z' or with offset); None-safe."""
    if not value:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def visit_date_label(visit):
    """Human date label for a visit in its own timezone, e.g. '2026-05-14' or '2026-05-14 – 2026-05-17'."""
    try:
        tz = ZoneInfo(visit.get("timezone") or "UTC")
    except Exception:
        tz = dt_timezone.utc
    start = parse_iso(visit.get("start_date"))
    end = parse_iso(visit.get("end_date"))
    sd = start.astimezone(tz).date() if start else None
    ed = end.astimezone(tz).date() if end else None
    if sd and ed and ed != sd:
        return f"{sd} – {ed}"
    return str(sd) if sd else "(no date)"


def visit_local_date(visit):
    """Start date of a visit as ISO date in the visit's own timezone (None if unknown)."""
    start = parse_iso(visit.get("start_date"))
    if not start:
        return None
    try:
        tz = ZoneInfo(visit.get("timezone") or "UTC")
    except Exception:
        tz = dt_timezone.utc
    return start.astimezone(tz).date().isoformat()


def build_timeline(collection):
    """Chronological visit entries for one trip collection.

    The collection detail embeds its locations, each with its visits and images.
    A location shared by several trips (e.g. the home town) carries all their visits,
    so visits outside the trip's start/end dates are filtered out. Returns a list of
    dicts sorted by visit start: date label, place, notes, images.
    """
    start_d = collection.get("start_date")
    end_d = collection.get("end_date")

    def in_trip(visit):
        if not start_d or not end_d:
            return True
        d = visit_local_date(visit)
        return d is None or start_d <= d <= end_d

    entries = [
        {
            "location_id": loc.get("id"),
            "name": (loc.get("name") or "").strip(),
            "address": (loc.get("location") or "").strip(),
            "date": visit_date_label(visit),
            "start": visit.get("start_date") or "",
            "notes": (visit.get("notes") or "").strip(),
            "images": loc.get("images") or [],
        }
        for loc in collection.get("locations") or []
        for visit in loc.get("visits") or []
        if in_trip(visit)
    ]
    entries.sort(key=lambda e: e["start"])
    return entries


TIMELINE_CSS = """
body { font-family: system-ui, sans-serif; margin: 0 auto; max-width: 860px; padding: 1.5rem; color: #1e293b; }
h1 { font-size: 1.6rem; }
h2 { font-size: 1.25rem; margin-top: 2.2rem; border-bottom: 2px solid #cbd5e1; padding-bottom: .3rem; }
.trip-meta { color: #64748b; font-size: .9rem; }
.entry { border: 1px solid #e2e8f0; border-radius: .6rem; padding: .9rem 1rem; margin: .8rem 0; }
.entry .date { font-weight: 600; }
.entry .place { font-size: 1.05rem; font-weight: 600; }
.entry .address { color: #64748b; font-size: .85rem; }
.notes { white-space: pre-wrap; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: .4rem;
         padding: .5rem .7rem; margin: .6rem 0 0; font-size: .92rem; }
.photos { display: flex; flex-wrap: wrap; gap: .4rem; margin-top: .6rem; }
.photos img { width: 140px; height: 140px; object-fit: cover; border-radius: .4rem; }
"""


def render_timeline_html(trips, photo_src):
    """Render the timeline as one self-contained HTML document.

    trips: list of {"dir", "collection", "entries"}; photo_src(image) -> src URL/data URI.
    """
    parts = [
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        "<title>Polarsteps timeline</title><style>",
        TIMELINE_CSS,
        "</style></head><body><h1>Polarsteps timeline</h1>",
    ]
    for t in trips:
        coll = t["collection"]
        parts.append(
            f"<h2>{html.escape(str(coll.get('name') or t['dir']))}</h2>"
            f"<p class='trip-meta'>{html.escape(str(coll.get('start_date') or ''))}"
            f" – {html.escape(str(coll.get('end_date') or ''))}"
            f" · {html.escape(str(coll.get('timezone') or ''))}</p>"
        )
        for e in t["entries"]:
            title = html.escape(e["name"] or "(unnamed place)")
            addr = f"<div class='address'>{html.escape(e['address'])}</div>" if e["address"] else ""
            notes = f"<pre class='notes'>{html.escape(e['notes'])}</pre>" if e["notes"] else ""
            photos = "".join(
                f"<img loading='lazy' src='{html.escape(photo_src(im), quote=True)}' alt=''>" for im in e["images"]
            )
            photos_html = f"<div class='photos'>{photos}</div>" if photos else ""
            parts.append(
                f"<div class='entry'><div class='date'>{html.escape(e['date'])}</div>"
                f"<div class='place'>{title}</div>{addr}{notes}{photos_html}</div>"
            )
    parts.append("</body></html>")
    return "\n".join(parts)


def render_timeline_text(trips):
    """Plain-text timeline (also printed to stdout)."""
    lines = []
    for t in trips:
        coll = t["collection"]
        lines.append(f"== {coll.get('name') or t['dir']} ({coll.get('start_date')} – {coll.get('end_date')}) ==")
        for e in t["entries"]:
            head = f"  {e['date']}  {e['name']}"
            if e["address"]:
                head += f" — {e['address']}"
            if e["images"]:
                head += f"  [{len(e['images'])} photo(s)]"
            lines.append(head)
            lines.extend(f"      {note_line.strip()}" for note_line in e["notes"].splitlines() if note_line.strip())
        lines.append("")
    return "\n".join(lines)


def export_timeline(client, args):
    """Read-only: build a chronological overview of the imported trips.

    Creates one self-contained HTML file (default ./timeline.html) with, per trip,
    every visit in chronological order: date, place, photos, notes. Photos are
    embedded from the local export when possible (so the file also works offline),
    otherwise the AdventureLog media URL is used. A plain-text version is printed
    to stdout. Nothing is written to the server.
    """
    state = args._state
    img_files = image_file_map(state, args.export_dir)
    trips_out = []
    for trip_dir, tstate in sorted(state.get("trips", {}).items()):
        if args.trips and trip_dir not in args.trips and str(tstate.get("collection_id")) not in args.trips:
            continue
        coll_id = tstate.get("collection_id")
        if not coll_id:
            print(f"[warn] {trip_dir}: no collection in state — skipped")
            continue
        coll = client.request("GET", f"/api/collections/{coll_id}") or {}
        entries = build_timeline(coll)
        trips_out.append({"dir": trip_dir, "collection": coll, "entries": entries})
        print(f"[{trip_dir}] {coll.get('name')!r}: {len(entries)} visits")
    if not trips_out:
        raise SystemExit("no imported trips found in the state file — nothing to export")

    def photo_src(image):
        local = img_files.get(image.get("id"))
        if local and os.path.isfile(local):
            ctype = mimetypes.guess_type(local)[0] or "application/octet-stream"
            with open(local, "rb") as f:
                return f"data:{ctype};base64,{base64.b64encode(f.read()).decode('ascii')}"
        return image.get("image") or ""

    out_path = args.timeline_output
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(render_timeline_html(trips_out, photo_src))
    print(f"\nHTML timeline written to {os.path.abspath(out_path)} — open it in any browser (file:// URL)")
    print("\n--- text overview ---")
    print(render_timeline_text(trips_out))


NOTE_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}):\s*(.*)$")


def story_notes(client, args):
    """Create one Note per trip day so the Story tab is a chronological trip log.

    AdventureLog's web UI shows visit notes only on each location's detail page; the
    Story tab is the chronological view (one chapter per day: place cards with name,
    address and photos, plus note entries rendered as markdown). This mode collects
    each trip's visit notes, splits the dated note lines by their 'YYYY-MM-DD:' prefix
    (multi-day stays spread over their days), and creates one Note per day placed on
    that day in the itinerary. Idempotent: re-runs PATCH the existing notes
    (state['story_notes'][trip][date] = note id).
    """
    state = args._state
    sn_state = state.setdefault("story_notes", {})
    for trip_dir, tstate in sorted(state.get("trips", {}).items()):
        coll_id = tstate.get("collection_id")
        if not coll_id:
            print(f"[warn] {trip_dir}: no collection in state — skipped")
            continue
        coll = client.request("GET", f"/api/collections/{coll_id}") or {}
        start_d, end_d = coll.get("start_date"), coll.get("end_date")

        # the Story tab hides note texts unless the collection's story_groups enables
        # 'note_text' — turn it on (merge with the existing groups, idempotent)
        groups = dict(coll.get("story_groups") or {})
        if not groups.get("note_text"):
            if args.dry_run:
                print(f"  [dry-run] {trip_dir}: would PATCH story_groups note_text=true")
            else:
                groups["note_text"] = True
                client.request("PATCH", f"/api/collections/{coll_id}", json_body={"story_groups": groups})
                print(f"  {trip_dir}: enabled story group 'note_text' (Story tab shows note texts)")

        # collect (day, visit start, place, text), then order each day chronologically by
        # visit start so the note interleaves places in the order they were visited
        day_lines: list[tuple[str, str, str, str]] = []
        for loc in coll.get("locations") or []:
            place = (loc.get("name") or "").strip()
            for v in loc.get("visits") or []:
                vdate = visit_local_date(v)
                if not vdate:
                    continue
                if start_d and end_d and not (start_d <= vdate <= end_d):
                    continue  # visit of another trip at this shared location
                vstart = v.get("start_date") or ""
                for line in (v.get("notes") or "").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    m = NOTE_LINE_RE.match(line)
                    day, text = (m.group(1), m.group(2)) if m else (vdate, line)
                    if start_d and end_d and not (start_d <= day <= end_d):
                        day = vdate
                    day_lines.append((day, vstart, place, text))
        day_lines.sort(key=lambda t: (t[0], t[1]))

        by_day: dict[str, list[str]] = {}
        last_place: dict[str, str] = {}
        for day, _vstart, place, text in day_lines:
            lines = by_day.setdefault(day, [])
            changed = bool(place) and last_place.get(day) != place
            # markdown renders a single \n as a soft break — insert a blank line so a new
            # place starts its own paragraph in the Story tab
            if changed and lines:
                lines.append("")
            # prefix with the place only when it changes, to avoid "Cannobio: ... Cannobio: ..."
            prefix = f"**{place}**: " if changed else ""
            lines.append(prefix + text)
            if place:
                last_place[day] = place

        if not by_day:
            print(f"[{trip_dir}] no visit notes — nothing to do")
            continue

        items = client.request("GET", f"/api/collections/{coll_id}/itinerary-items")
        items = items if isinstance(items, list) else items.get("results", [])
        placed_notes = {it.get("object_id") for it in items if it.get("content_type") == "note"}

        trip_notes = sn_state.setdefault(trip_dir, {})
        for day in sorted(by_day):
            content = "\n".join(by_day[day])
            note_id = trip_notes.get(day)
            if args.dry_run:
                action = f"update {note_id}" if note_id else "create"
                print(f"  [dry-run] {trip_dir} {day}: note {action} ({len(by_day[day])} line(s))")
                continue
            if note_id:
                client.request("PATCH", f"/api/notes/{note_id}", json_body={"name": day, "content": content})
                print(f"  {trip_dir} {day}: updated note {note_id} ({len(by_day[day])} line(s))")
            else:
                note = client.request(
                    "POST",
                    "/api/notes/",
                    json_body={"name": day, "content": content, "date": day, "collection": coll_id},
                )
                note_id = note["id"] if note else None
                trip_notes[day] = note_id
                print(f"  {trip_dir} {day}: created note {note_id} ({len(by_day[day])} line(s))")
            if note_id and note_id not in placed_notes:
                item = {"content_type": "note", "object_id": note_id, "order": 900, "date": day}
                try:
                    client.request("POST", f"/api/collections/{coll_id}/itinerary-items/", json_body=item)
                except ApiError as e:
                    if e.status == 400 and start_d:
                        first = datetime.fromisoformat(str(start_d)).date()
                        day_gap = (datetime.fromisoformat(day).date() - first).days
                        day_index = max(1, day_gap + 1)
                        item = {"content_type": "note", "object_id": note_id, "order": 900, "day_index": day_index}
                        client.request("POST", f"/api/collections/{coll_id}/itinerary-items/", json_body=item)
                    else:
                        raise
                save_state(args)
    print("story notes done.")


def drop_story_notes(client, args):
    """Remove the per-day story notes this tool created (state['story_notes'])."""
    state = args._state
    sn_state = state.get("story_notes", {})
    for trip_dir, notes in sn_state.items():
        coll_id = (state.get("trips", {}).get(trip_dir) or {}).get("collection_id")
        for day, note_id in list(notes.items()):
            if args.dry_run:
                print(f"  [dry-run] DELETE note {note_id} ({trip_dir} {day})")
                continue
            if coll_id:
                items = client.request("GET", f"/api/collections/{coll_id}/itinerary-items")
                items = items if isinstance(items, list) else items.get("results", [])
                for it in items:
                    if it.get("content_type") == "note" and it.get("object_id") == note_id:
                        client.request("DELETE", f"/api/collections/{coll_id}/itinerary-items/{it['id']}")
            client.request("DELETE", f"/api/notes/{note_id}")
            del notes[day]
            print(f"  deleted note {note_id} ({trip_dir} {day})")
            save_state(args)
    print("story notes dropped.")


def clear_visit_notes(client, args):
    """Clear the notes of all imported visits.

    Once the per-day story notes exist (--story-notes), the visit notes are redundant —
    the text shows on the location page and in the Story tab. This sets notes=None on
    every imported visit (idempotent: only PATCHes when a note is set).
    """
    state = args._state
    cleared = already = 0
    for trip_dir, tstate in sorted(state.get("trips", {}).items()):
        for step_id, entry in (tstate.get("steps") or {}).items():
            vid = entry.get("visit_id")
            if not vid:
                continue
            if args.dry_run:
                print(f"  [dry-run] {trip_dir} step {step_id}: would clear visit {vid} notes")
                continue
            current = (client.request("GET", f"/api/visits/{vid}") or {}).get("notes")
            if not (current or "").strip():
                already += 1
                continue
            client.request("PATCH", f"/api/visits/{vid}", json_body={"notes": None})
            cleared += 1
            print(f"  {trip_dir} step {step_id}: cleared notes of visit {vid}")
    print(f"visit notes cleared: {cleared} cleared, {already} already empty")


def main():
    p = argparse.ArgumentParser(description="Import a Polarsteps user_data export into AdventureLog via the REST API.")
    p.add_argument("--export-dir", required=True, help="polarsteps user_data folder (contains trip/ and user/)")
    p.add_argument(
        "--url", default=os.environ.get("ADVENTURELOG_URL"), help="AdventureLog base URL (or env ADVENTURELOG_URL)"
    )
    p.add_argument(
        "--api-key",
        default=os.environ.get("ADVENTURELOG_API_KEY"),
        help="AdventureLog API key, al_... (or env ADVENTURELOG_API_KEY)",
    )
    p.add_argument("--trips", nargs="*", default=None, help="only import these trip folder names (default: all)")
    p.add_argument(
        "--visibility",
        default="private",
        choices=sorted(VISIBILITY_MAP),
        help="visibility for created trips (default: private)",
    )
    p.add_argument("--skip-media", action="store_true", help="do not upload photos")
    p.add_argument("--skip-itinerary", action="store_true", help="do not place steps on trip days")
    p.add_argument("--force", action="store_true", help="re-import even if the state file has entries")
    p.add_argument(
        "--regeocode",
        action="store_true",
        help="do not import; re-run reverse geocoding (WorldTravel country/region/city) "
        "for all locations that lack a country, by re-saving one of their visits",
    )
    p.add_argument(
        "--dedupe",
        action="store_true",
        help="do not import; merge duplicate locations (same place visited on several "
        "trips, e.g. the home town at trip start/end) into one place, moving "
        "visits, day-plan entries, photos and collection memberships over",
    )
    p.add_argument(
        "--no-dedupe",
        action="store_true",
        help="during import, always create a new location instead of reusing an "
        "existing matching place (check-duplicates)",
    )
    p.add_argument(
        "--coalesce-visits",
        action="store_true",
        help="do not import; merge consecutive same-place steps of each trip into one "
        "multi-day visit (start of first step .. start of next different step), "
        "concatenating all notes, and set the day-plan span_end_index",
    )
    p.add_argument(
        "--drop-day-comments",
        action="store_true",
        help="do not import; delete the plan-thread comments created on imported trips "
        "(step texts live on the visits now)",
    )
    p.add_argument(
        "--notes-to-visits",
        action="store_true",
        help="do not import; put the polarsteps step texts on the visits (notes, one dated "
        "line per step) and clear the location descriptions — step text is 'what we did', "
        "never a place description",
    )
    p.add_argument(
        "--fix-location-labels",
        action="store_true",
        help="do not import; repair the address line of places that were imported with "
        "the bare country name (e.g. 'Germany') to '<name>, <country>'",
    )
    p.add_argument(
        "--story-notes",
        action="store_true",
        help="do not import; create one note per trip day from the visit notes and place "
        "it on that day, so the trip's Story tab is a chronological log (place cards "
        "with photos + the day's text). Idempotent: re-runs update the existing notes",
    )
    p.add_argument(
        "--drop-story-notes",
        action="store_true",
        help="do not import; delete the per-day story notes created by --story-notes",
    )
    p.add_argument(
        "--clear-visit-notes",
        action="store_true",
        help="do not import; clear the notes of all imported visits (the text lives in "
        "the per-day story notes now, so the visit notes are redundant)",
    )
    p.add_argument(
        "--export-timeline",
        action="store_true",
        help="do not import; read the imported trips back and write a chronological "
        "overview (date, place, photos, visit notes) to a self-contained HTML file; "
        "a plain-text version is printed to stdout. Read-only against the server.",
    )
    p.add_argument(
        "--timeline-output",
        default="timeline.html",
        help="output file for --export-timeline (default: timeline.html)",
    )
    p.add_argument("--dry-run", action="store_true", help="print planned API calls without sending writes")
    p.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"state file for idempotent re-runs (default: {DEFAULT_STATE_FILE})",
    )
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
        account = client.request("GET", "/api/account/") or {}
        username = (account.get("user") or {}).get("username")
        print(f"connected to {args.url} as {username}")

    if args.regeocode:
        regeocode_all(client, args)
        return

    if args.dedupe:
        merge_duplicates(client, args)
        return

    if args.coalesce_visits:
        coalesce_visits(client, args)
        return

    if args.drop_day_comments:
        drop_day_comments(client, args)
        return

    if args.notes_to_visits:
        notes_to_visits(client, args)
        return

    if args.fix_location_labels:
        fix_location_labels(client, args)
        return

    if args.story_notes:
        story_notes(client, args)
        return

    if args.drop_story_notes:
        drop_story_notes(client, args)
        return

    if args.clear_visit_notes:
        clear_visit_notes(client, args)
        return

    if args.export_timeline:
        export_timeline(client, args)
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
