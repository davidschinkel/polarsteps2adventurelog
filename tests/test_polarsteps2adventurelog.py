"""Tests for polarsteps2adventurelog — stdlib unittest, no network (FakeClient)."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("p2a", ROOT / "polarsteps2adventurelog.py")
assert spec is not None
loader = spec.loader
assert isinstance(loader, importlib.machinery.SourceFileLoader)
p2a = importlib.util.module_from_spec(spec)
loader.exec_module(p2a)


class FakeClient:
    """Records requests and returns canned API responses."""

    def __init__(self):
        self.calls = []
        self.dup_matches = []
        self.locations = []  # list results for /api/locations/
        self.loc_details: dict[str, dict] = {}  # id -> detail dict (visits, images)
        self.visits_list = []
        self.visit_details: dict[str, dict] = {}
        self.items = {}  # collection id -> list of itinerary items
        self.comments_list = []
        self.collections: dict[str, dict] = {}  # collection id -> detail dict
        self.note_details: dict[str, dict] = {}  # note id -> note dict
        self._n = 0

    def _next_id(self, prefix):
        self._n += 1
        return f"{prefix}-{self._n}"

    def request(self, method: str, path: str, json_body: dict | None = None, multipart: dict | None = None):
        self.calls.append((method, path, json_body, multipart))
        body = json_body or {}
        if method == "GET" and path.startswith("/api/account"):
            return {"user": {"username": "tester"}}
        if method == "POST" and path == "/api/collections/":
            return {
                "id": "coll-1",
                "name": body.get("name"),
                "start_date": body.get("start_date"),
                "end_date": body.get("end_date"),
            }
        if method == "POST" and path == "/api/locations/check-duplicates/":
            return {"matches": self.dup_matches}
        if method == "POST" and path == "/api/locations/":
            loc = {"id": self._next_id("loc"), "name": body.get("name"), "visits": [], "images": []}
            self.loc_details[loc["id"]] = loc
            return loc
        if method == "POST" and path == "/api/visits/":
            v = {
                "id": self._next_id("visit"),
                "location": body.get("location"),
                "notes": body.get("notes"),
                "start_date": body.get("start_date"),
                "end_date": body.get("end_date"),
            }
            self.visit_details[v["id"]] = v
            return v
        if method == "POST" and "itinerary-items" in path:
            return {"id": self._next_id("item")}
        if method == "POST" and path == "/api/images/":
            return {"id": self._next_id("img")}
        if method == "POST" and "/comments/" in path:
            return {"id": self._next_id("comment")}
        if method == "GET" and "/comments/" in path:
            return {"plan": {"comments": self.comments_list}}
        if method == "GET" and path.startswith("/api/locations/") and "page_size" in path:
            return {"results": self.locations}
        if method == "GET" and path.startswith("/api/locations/"):
            return self.loc_details[path.rsplit("/", 1)[-1]]
        if method == "GET" and path.startswith("/api/visits/") and "page_size" in path:
            return {"results": self.visits_list}
        if method == "GET" and path.startswith("/api/visits/"):
            return self.visit_details[path.rsplit("/", 1)[-1]]
        if method == "GET" and "itinerary-items" in path:
            cid = path.split("/")[3]
            return self.items.get(cid, [])
        if method == "GET" and path.startswith("/api/collections/"):
            return self.collections[path.rsplit("/", 1)[-1]]
        if method == "PATCH" and path.startswith("/api/collections/") and path.count("/") == 3:
            cid = path.rsplit("/", 1)[-1]
            self.collections[cid].update(body)
            return self.collections[cid]
        if method == "POST" and path == "/api/notes/":
            n = {"id": self._next_id("note"), "name": body.get("name"), "content": body.get("content")}
            self.note_details[n["id"]] = n
            return n
        if method == "PATCH" and path.startswith("/api/visits/"):
            vid = path.rsplit("/", 1)[-1]
            self.visit_details[vid].update(body)
            return self.visit_details[vid]
        if method == "PATCH" and path.startswith("/api/notes/"):
            nid = path.rsplit("/", 1)[-1]
            self.note_details[nid].update(body)
            return self.note_details[nid]
        if method == "DELETE" and path.startswith("/api/notes/"):
            self.note_details.pop(path.rsplit("/", 1)[-1], None)
            return None
        return {}

    def posts(self, path_fragment):
        return [c for c in self.calls if c[0] == "POST" and path_fragment in c[1]]

    def posts_exact(self, path):
        return [c for c in self.calls if c[0] == "POST" and c[1] == path]


def make_export(root, steps, media=None):
    """Create a minimal polarsteps export under root/user_data/trip/t1/."""
    trip_dir = root / "user_data" / "trip" / "t1"
    (trip_dir / "photos").mkdir(parents=True)
    trip = {
        "name": "Testtrip ",
        "start_date": 1775167200.0,
        "end_date": 1777759199.0,
        "timezone_id": "Europe/Berlin",
        "summary": "",
        "all_steps": steps,
    }
    (trip_dir / "trip.json").write_text(json.dumps(trip))
    media = media or []
    (trip_dir / "media.json").write_text(json.dumps({"media": media}))
    return trip


def make_step(sid, name, lat, lon, start, desc=""):
    return {
        "id": sid,
        "trip_id": 1,
        "name": name,
        "display_name": name,
        "description": desc,
        "start_time": start,
        "end_time": None,
        "timezone_id": "Europe/Berlin",
        "location": {"name": name, "full_detail": "Germany", "country_code": "DE", "lat": lat, "lon": lon},
    }


def make_args(export_dir, state_file, state, **over):
    a = argparse.Namespace(
        export_dir=str(export_dir),
        url="https://example.test",
        api_key="al_test",
        trips=None,
        visibility="private",
        skip_media=False,
        skip_itinerary=False,
        force=False,
        dry_run=False,
        state_file=str(state_file),
        delay=0.0,
        verbose=False,
        no_dedupe=False,
        _state=state,
    )
    for k, v in over.items():
        setattr(a, k, v)
    return a


class MultipartTest(unittest.TestCase):
    def test_encode_multipart_fields_and_file(self):
        body, ctype = p2a.encode_multipart(
            {"content_type": "location", "object_id": "abc"},
            [("image", "photo.jpg", "image/jpeg", b"\xff\xd8BYTES")],
        )
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        boundary = ctype.split("boundary=")[1].encode()
        self.assertIn(b'name="content_type"\r\n\r\nlocation', body)
        self.assertIn(b'name="object_id"\r\n\r\nabc', body)
        self.assertIn(b'name="image"; filename="photo.jpg"', body)
        self.assertIn(b"Content-Type: image/jpeg", body)
        self.assertIn(b"\xff\xd8BYTES", body)
        self.assertTrue(body.endswith(b"--" + boundary + b"--\r\n"))


class TimeConversionTest(unittest.TestCase):
    def test_epoch_to_local_uses_trip_timezone(self):
        # 2026-04-03T10:00:00Z is 12:00 in Europe/Berlin (CEST)
        dt = p2a.epoch_to_local(1775210400.0, p2a.ZoneInfo("Europe/Berlin"))
        self.assertEqual(dt.isoformat(), "2026-04-03T12:00:00+02:00")


class FindTripsTest(unittest.TestCase):
    def test_find_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "A", 50.0, 11.0, 1775210400.0)])
            trips = p2a.find_trips(str(root / "user_data"))
            self.assertEqual([d for d, _ in trips], ["t1"])

    def test_missing_trip_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                p2a.find_trips(tmp)


class ImportTripTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.steps = [
            make_step(11, "Golmsdorf", 50.9738, 11.6696, 1775210400.0),
            make_step(12, "Leipzig", 51.3397, 12.3731, 1775296800.0, desc="hübsch"),
        ]
        self.trip = make_export(
            self.root,
            self.steps,
            media=[
                {"id": 99, "step_id": 12, "file": "trip/t1/photos/p.jpg", "lat": 51.3, "lon": 12.4},
            ],
        )
        (self.root / "user_data" / "trip" / "t1" / "photos" / "p.jpg").write_bytes(b"\xff\xd8img")
        self.state_file = self.root / "state.json"
        self.state = {"trips": {}}
        self.client = FakeClient()
        self.args = make_args(self.root / "user_data", self.state_file, self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def run_import(self):
        media = json.loads((self.root / "user_data/trip/t1/media.json").read_text())["media"]
        p2a.import_trip(self.client, str(self.root / "user_data"), "t1", self.trip, media, self.args, self.state)

    def test_import_creates_trip_locations_visits_items_and_media(self):
        self.run_import()
        self.assertEqual(len(self.client.posts_exact("/api/collections/")), 1)
        self.assertEqual(len(self.client.posts_exact("/api/locations/")), 2)  # no dedupe match
        self.assertEqual(len(self.client.posts_exact("/api/visits/")), 2)
        self.assertEqual(len(self.client.posts("itinerary-items")), 2)
        self.assertEqual(len(self.client.posts_exact("/api/images/")), 1)
        coll = self.client.posts_exact("/api/collections/")[0][2]
        self.assertEqual(coll["name"], "Testtrip")  # trailing space stripped
        self.assertEqual(coll["type"], "trip")
        self.assertEqual(coll["timezone"], "Europe/Berlin")
        self.assertTrue(self.state_file.exists())
        saved = json.loads(self.state_file.read_text())
        self.assertEqual(saved["trips"]["t1"]["collection_id"], "coll-1")
        self.assertEqual(len(saved["trips"]["t1"]["steps"]), 2)
        self.assertEqual(len(saved["trips"]["t1"]["media"]), 1)
        # location got coords + collection, visit got the step start
        loc = self.client.posts_exact("/api/locations/")[0][2]
        self.assertEqual(loc["latitude"], 50.9738)
        self.assertEqual(loc["collections"], ["coll-1"])
        self.assertNotIn("description", loc)  # step text is not a place description
        self.assertEqual(len(self.client.posts("/comments/")), 0)  # no day comments; text is in visit notes
        visit = self.client.posts_exact("/api/visits/")[1][2]
        self.assertEqual(visit["notes"], "hübsch")  # step 12's text is on its visit
        visit = self.client.posts_exact("/api/visits/")[0][2]
        self.assertEqual(visit["start_date"], "2026-04-03T12:00:00+02:00")

    def test_second_run_is_idempotent(self):
        self.run_import()
        self.run_import()
        self.assertEqual(len(self.client.posts_exact("/api/collections/")), 1)  # skipped
        self.assertEqual(len(self.client.posts_exact("/api/locations/")), 2)  # no new locations

    def test_dedupe_reuses_existing_location(self):
        self.client.dup_matches = [{"id": "loc-existing", "distance_meters": 30.0, "score": 0.99}]
        self.run_import()
        self.assertEqual(len(self.client.posts_exact("/api/locations/")), 0)  # nothing created
        # but the place was added to the trip and got visits
        self.assertEqual(len(self.client.posts("/api/locations/loc-existing/collections/coll-1/")), 2)
        self.assertEqual(len(self.client.posts_exact("/api/visits/")), 2)
        for _m, _path, body, _mp in self.client.posts_exact("/api/visits/"):
            self.assertEqual(body["location"], "loc-existing")


class CoalesceVisitsTest(unittest.TestCase):
    def test_consecutive_same_place_steps_merge_into_one_visit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            day = 86400
            base = 1775210400.0
            steps = [
                make_step(1, "Cannobio", 46.07, 8.69, base, desc="Tag 1"),
                make_step(2, "Cannobio", 46.07, 8.69, base + day, desc="Tag 2"),
                make_step(3, "Splügen", 46.55, 9.31, base + 2 * day),
            ]
            make_export(root, steps)
            state = {
                "trips": {
                    "t1": {
                        "collection_id": "coll-1",
                        "steps": {
                            "1": {"location_id": "loc-a", "visit_id": "visit-1"},
                            "2": {"location_id": "loc-a", "visit_id": "visit-2"},
                            "3": {"location_id": "loc-b", "visit_id": "visit-3"},
                        },
                        "media": {},
                    }
                }
            }
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.visit_details = {
                "visit-1": {"id": "visit-1", "notes": "Imported from Polarsteps (step 1)"},
                "visit-2": {"id": "visit-2", "notes": "Imported from Polarsteps (step 2)"},
            }
            client.items = {
                "coll-1": [
                    {"id": "i1", "object_id": "loc-a", "date": "2026-04-03", "day_index": 1, "order": 0},
                    {"id": "i2", "object_id": "loc-a", "date": "2026-04-04", "day_index": 2, "order": 1},
                    {"id": "i3", "object_id": "loc-b", "date": "2026-04-05", "day_index": 3, "order": 2},
                ]
            }
            p2a.coalesce_visits(client, args)
            patches = [c for c in client.calls if c[0] == "PATCH" and "/api/visits/visit-1" in c[1]]
            self.assertEqual(len(patches), 1)
            body = patches[0][2]
            self.assertEqual(body["start_date"], "2026-04-03T12:00:00+02:00")
            self.assertEqual(body["end_date"], "2026-04-05T12:00:00+02:00")  # next different step
            self.assertIn("2026-04-03: Tag 1", body["notes"])
            self.assertIn("2026-04-04: Tag 2", body["notes"])
            deletes = [c for c in client.calls if c[0] == "DELETE"]
            self.assertIn(("DELETE", "/api/visits/visit-2", None, None), deletes)
            self.assertIn(("DELETE", "/api/collections/coll-1/itinerary-items/i2", None, None), deletes)
            span = [c for c in client.calls if c[0] == "PATCH" and "itinerary-items/i1" in c[1]]
            self.assertEqual(span[0][2], {"span_end_index": 2})
            self.assertEqual(state["trips"]["t1"]["steps"]["2"]["visit_id"], "visit-1")


class MergeDuplicatesTest(unittest.TestCase):
    def test_duplicate_locations_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Golmsdorf", 50.9738, 11.6696, 1775210400.0)])
            (root / "user_data/trip/t1/photos/p.jpg").write_bytes(b"\xff\xd8img")
            media = [{"id": 99, "step_id": 1, "file": "trip/t1/photos/p.jpg"}]
            (root / "user_data/trip/t1/media.json").write_text(json.dumps({"media": media}))
            state = {
                "trips": {
                    "t1": {
                        "collection_id": "coll-1",
                        "steps": {"1": {"location_id": "loc-dup", "visit_id": "visit-dup"}},
                        "media": {"99": "img-1"},
                    }
                }
            }
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.locations = [
                {
                    "id": "loc-keep",
                    "name": "Golmsdorf",
                    "latitude": 50.9738,
                    "longitude": 11.6696,
                    "collections": ["coll-1"],
                },
                {
                    "id": "loc-dup",
                    "name": "Golmsdorf",
                    "latitude": 50.9739,
                    "longitude": 11.6685,
                    "collections": ["coll-1"],
                },
            ]
            client.dup_matches = [{"id": "loc-keep", "distance_meters": 40.0, "score": 0.99}]
            client.loc_details = {
                "loc-keep": {
                    "id": "loc-keep",
                    "name": "Golmsdorf",
                    "visits": [],
                    "images": [{"id": "img-keep1", "is_primary": False}, {"id": "img-keep2", "is_primary": False}],
                },
                "loc-dup": {
                    "id": "loc-dup",
                    "name": "Golmsdorf",
                    "visits": [
                        {
                            "id": "visit-dup",
                            "start_date": "2026-04-03T12:00:00+02:00",
                            "end_date": None,
                            "timezone": "Europe/Berlin",
                            "notes": "n",
                        }
                    ],
                    "images": [{"id": "img-1", "is_primary": False}],
                },
            }
            client.items = {
                "coll-1": [
                    {"id": "i1", "object_id": "loc-dup", "date": "2026-04-03", "day_index": 1, "order": 0},
                ]
            }
            p2a.merge_duplicates(client, args)
            # dup deleted, visit + item moved onto the canonical location, image re-uploaded
            self.assertIn(("DELETE", "/api/locations/loc-dup", None, None), client.calls)
            self.assertIn(("DELETE", "/api/visits/visit-dup", None, None), client.calls)
            self.assertTrue(client.posts("/api/visits/"))
            self.assertTrue(client.posts("/api/images/"))
            self.assertEqual(state["merges"], {"loc-dup": "loc-keep"})
            self.assertEqual(state["trips"]["t1"]["steps"]["1"]["location_id"], "loc-keep")


class DropDayCommentsTest(unittest.TestCase):
    def test_plan_comments_are_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Cannobio", 46.07, 8.69, 1775210400.0, desc="Tag 1")])
            state = {
                "trips": {
                    "t1": {
                        "collection_id": "coll-1",
                        "steps": {"1": {"location_id": "loc-a", "visit_id": "visit-1"}},
                        "media": {},
                    }
                },
                "day_comments": {"t1": {"1": "comment-1"}},
            }
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.comments_list = [
                {"id": "comment-1", "body": "Tag 1", "is_story": False, "day_index": 1},
                {"id": "comment-2", "body": "story note", "is_story": True},
            ]
            p2a.drop_day_comments(client, args)
            deletes = [c for c in client.calls if c[0] == "DELETE"]
            self.assertIn(("DELETE", "/api/comments/comment-1", None, None), deletes)
            self.assertNotIn(("DELETE", "/api/comments/comment-2", None, None), deletes)  # story kept
            self.assertEqual(state["day_comments"], {})


class NotesToVisitsTest(unittest.TestCase):
    def test_step_texts_go_to_visit_notes_and_descriptions_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            day = 86400
            base = 1775210400.0
            steps = [
                make_step(1, "Cannobio", 46.07, 8.69, base, desc="Tag 1"),
                make_step(2, "Cannobio", 46.07, 8.69, base + day, desc="Tag 2"),
            ]
            make_export(root, steps)
            # coalesced: both steps share one visit
            state = {
                "trips": {
                    "t1": {
                        "collection_id": "coll-1",
                        "steps": {
                            "1": {"location_id": "loc-a", "visit_id": "visit-1"},
                            "2": {"location_id": "loc-a", "visit_id": "visit-1"},
                        },
                        "media": {},
                    }
                }
            }
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.loc_details = {"loc-a": {"id": "loc-a", "name": "Cannobio", "description": "old place text"}}
            client.visit_details = {"visit-1": {"id": "visit-1", "notes": "Imported from Polarsteps"}}
            p2a.notes_to_visits(client, args)
            vpatch = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/visits/visit-1"]
            self.assertEqual(vpatch[0][2]["notes"], "2026-04-03: Tag 1\n2026-04-04: Tag 2")
            lpatch = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/locations/loc-a"]
            self.assertEqual(lpatch[0][2], {"description": None})
            # idempotent: same values -> no further PATCHes
            client.visit_details["visit-1"]["notes"] = vpatch[0][2]["notes"]
            client.loc_details["loc-a"]["description"] = None
            p2a.notes_to_visits(client, args)
            self.assertEqual(len([c for c in client.calls if c[0] == "PATCH"]), 2)


class FixLocationLabelsTest(unittest.TestCase):
    def test_bare_country_label_becomes_name_country(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Ellwangen", 48.95, 10.18, 1775210400.0)])
            args = make_args(root / "user_data", root / "state.json", {"trips": {}})
            client = FakeClient()
            client.locations = [
                {
                    "id": "loc-a",
                    "name": "Ellwangen",
                    "location": "Germany",
                    "latitude": 48.95,
                    "longitude": 10.18,
                    "collections": [],
                }
            ]
            client.loc_details = {
                "loc-a": {"id": "loc-a", "name": "Ellwangen", "location": "Germany", "country": {"name": "Germany"}}
            }
            p2a.fix_location_labels(client, args)
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/locations/loc-a"]
            self.assertEqual(len(patches), 1)
            self.assertEqual(patches[0][2], {"location": "Ellwangen, Germany"})
            # idempotent once the label is no longer the bare country
            client.loc_details["loc-a"]["location"] = "Ellwangen, Germany"
            client.locations[0]["location"] = "Ellwangen, Germany"
            p2a.fix_location_labels(client, args)
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/locations/loc-a"]
            self.assertEqual(len(patches), 1)


def make_collection(cid, name, locations):
    return {
        "id": cid,
        "name": name,
        "type": "trip",
        "start_date": "2026-05-14",
        "end_date": "2026-05-17",
        "timezone": "Europe/Berlin",
        "locations": locations,
    }


class TimelineTest(unittest.TestCase):
    def _collection(self):
        # two places, visits deliberately out of chronological order
        return make_collection(
            "coll-1",
            "Testtrip",
            [
                {
                    "id": "loc-b",
                    "name": "Cannobio <b>",
                    "location": "Cannobio, Italy",
                    "visits": [
                        {
                            "id": "v2",
                            "start_date": "2026-05-15T08:00:00Z",
                            "end_date": "2026-05-18T07:00:00Z",
                            "timezone": "Europe/Rome",
                            "notes": "2026-05-15: first day\n2026-05-16: second day",
                        }
                    ],
                    "images": [{"id": "img-1", "image": "https://x.test/media/a.webp"}],
                },
                {
                    "id": "loc-a",
                    "name": "Ellwangen",
                    "location": "Ellwangen, Germany",
                    "visits": [
                        {
                            "id": "v1",
                            "start_date": "2026-05-14T11:00:00Z",
                            "end_date": None,
                            "timezone": "Europe/Berlin",
                            "notes": "2026-05-14: arrival",
                        },
                        {
                            # belongs to another trip sharing this location — outside this trip's dates
                            "id": "v9",
                            "start_date": "2026-06-01T11:00:00Z",
                            "end_date": None,
                            "timezone": "Europe/Berlin",
                            "notes": "other trip",
                        },
                    ],
                    "images": [],
                },
            ],
        )

    def test_build_timeline_sorts_visits_chronologically(self):
        entries = p2a.build_timeline(self._collection())
        self.assertEqual([e["name"] for e in entries], ["Ellwangen", "Cannobio <b>"])
        # the visit outside the trip's date range (shared location, other trip) is excluded
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["date"], "2026-05-14")
        # multi-day visit: end date differs from start date in the visit timezone
        self.assertEqual(entries[1]["date"], "2026-05-15 – 2026-05-18")
        self.assertEqual(len(entries[1]["images"]), 1)

    def test_render_html_escapes_and_embeds(self):
        trips = [{"dir": "t1", "collection": self._collection(), "entries": p2a.build_timeline(self._collection())}]
        doc = p2a.render_timeline_html(trips, lambda im: "data:image/webp;base64,AAAA")
        self.assertIn("Cannobio &lt;b&gt;", doc)  # name is HTML-escaped
        self.assertNotIn("Cannobio <b>", doc)
        self.assertIn("2026-05-15: first day\n2026-05-16: second day", doc)
        self.assertIn("src='data:image/webp;base64,AAAA'", doc)

    def test_export_timeline_is_read_only_and_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Ellwangen", 48.95, 10.18, 1775210400.0)])
            out = root / "timeline.html"
            state = {"trips": {"t1": {"collection_id": "coll-1", "steps": {}, "media": {}}}}
            args = make_args(
                root / "user_data", root / "state.json", state, export_timeline=True, timeline_output=str(out)
            )
            client = FakeClient()
            client.collections["coll-1"] = self._collection()
            p2a.export_timeline(client, args)
            self.assertTrue(out.is_file())
            doc = out.read_text()
            self.assertIn("Testtrip", doc)
            self.assertIn("Ellwangen", doc)
            # read-only against the server: GETs only
            self.assertTrue(client.calls)
            self.assertTrue(all(c[0] == "GET" for c in client.calls))


class StoryNotesTest(unittest.TestCase):
    def _state(self):
        return {"trips": {"t1": {"collection_id": "coll-1", "steps": {}, "media": {}}}}

    def _collection(self):
        # one shared place, a multi-day visit with dated lines plus an undated line
        return make_collection(
            "coll-1",
            "Testtrip",
            [
                {
                    "id": "loc-1",
                    "name": "Cannobio",
                    "location": "Cannobio, Italy",
                    "visits": [
                        {
                            "id": "v1",
                            "start_date": "2026-05-15T08:00:00Z",
                            "end_date": "2026-05-17T07:00:00Z",
                            "timezone": "Europe/Rome",
                            "notes": "2026-05-15: first day\n2026-05-16: second day\nundated tail",
                        }
                    ],
                    "images": [],
                }
            ],
        )

    def test_creates_one_note_per_day_and_places_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Cannobio", 46.0, 8.7, 1775210400.0)])
            state = self._state()
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.collections["coll-1"] = self._collection()
            p2a.story_notes(client, args)
            # story group 'note_text' enabled so the Story tab renders the note texts
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/collections/coll-1"]
            self.assertEqual(patches[0][2], {"story_groups": {"note_text": True}})
            notes = client.note_details
            self.assertEqual(len(notes), 2)  # 05-15, 05-16 (undated tail -> visit day 05-15)
            contents = sorted(n["content"] for n in notes.values())
            # place prefix only on the first line of a run — not repeated per line
            self.assertEqual(contents[0], "**Cannobio**: first day\nundated tail")
            self.assertEqual(contents[1], "**Cannobio**: second day")
            items = [c for c in client.calls if c[0] == "POST" and "itinerary-items" in c[1]]
            self.assertEqual(len(items), 2)
            self.assertTrue(all(c[2]["content_type"] == "note" for c in items))
            self.assertEqual(set(state["story_notes"]["t1"]), {"2026-05-15", "2026-05-16"})

            # idempotent: re-run PATCHes instead of creating new notes, and does not
            # re-PATCH story_groups once note_text is enabled
            p2a.story_notes(client, args)
            self.assertEqual(len(client.note_details), 2)
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1].startswith("/api/notes/")]
            self.assertEqual(len(patches), 2)
            posts = [c for c in client.calls if c[0] == "POST" and c[1] == "/api/notes/"]
            self.assertEqual(len(posts), 2)
            coll_patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/collections/coll-1"]
            self.assertEqual(len(coll_patches), 1)

    def test_same_day_places_are_interleaved_chronologically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "X", 46.0, 8.7, 1775210400.0)])
            coll = make_collection(
                "coll-1",
                "Testtrip",
                [
                    {
                        "id": "loc-2",
                        "name": "Neuravensburg",
                        "location": "",
                        "visits": [
                            {
                                "id": "v3",
                                "start_date": "2026-05-15T15:00:00Z",
                                "end_date": None,
                                "timezone": "Europe/Berlin",
                                "notes": "2026-05-15: rain in Neuravensburg",
                            }
                        ],
                        "images": [],
                    },
                    {
                        "id": "loc-1",
                        "name": "Ellwangen",
                        "location": "",
                        "visits": [
                            {
                                "id": "v1",
                                "start_date": "2026-05-15T09:00:00Z",
                                "end_date": None,
                                "timezone": "Europe/Berlin",
                                "notes": "2026-05-15: lunch in Ellwangen",
                            }
                        ],
                        "images": [],
                    },
                ],
            )
            state = self._state()
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.collections["coll-1"] = coll
            p2a.story_notes(client, args)
            self.assertEqual(len(client.note_details), 1)
            content = next(iter(client.note_details.values()))["content"]
            # Ellwangen first (09:00), Neuravensburg second (15:00) — chronological, not grouped
            # blank line before the new place: markdown paragraph break in the Story tab
            self.assertEqual(content, "**Ellwangen**: lunch in Ellwangen\n\n**Neuravensburg**: rain in Neuravensburg")

    def test_drop_story_notes_removes_items_and_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Cannobio", 46.0, 8.7, 1775210400.0)])
            state = self._state()
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.collections["coll-1"] = self._collection()
            client.items["coll-1"] = [
                {"id": "it-1", "content_type": "note", "object_id": None, "date": "2026-05-15"},
            ]
            p2a.story_notes(client, args)
            # simulate the placed items being visible on the collection
            placed = [c[2]["object_id"] for c in client.calls if c[0] == "POST" and "itinerary-items" in c[1]]
            client.items["coll-1"] = [
                {"id": f"it-{i}", "content_type": "note", "object_id": oid, "date": "2026-05-15"}
                for i, oid in enumerate(placed)
            ]
            p2a.drop_story_notes(client, args)
            self.assertEqual(len(client.note_details), 0)
            dels = [c for c in client.calls if c[0] == "DELETE"]
            self.assertTrue(any("/api/notes/" in c[1] for c in dels))
            self.assertTrue(any("itinerary-items" in c[1] for c in dels))
            self.assertEqual(state["story_notes"]["t1"], {})


class ClearVisitNotesTest(unittest.TestCase):
    def test_visit_notes_are_cleared_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            make_export(root, [make_step(1, "Cannobio", 46.0, 8.7, 1775210400.0)])
            state = {"trips": {"t1": {"collection_id": "coll-1", "steps": {"1": {"visit_id": "v1"}}, "media": {}}}}
            args = make_args(root / "user_data", root / "state.json", state)
            client = FakeClient()
            client.visit_details["v1"] = {"id": "v1", "notes": "2026-05-15: text"}
            p2a.clear_visit_notes(client, args)
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/visits/v1"]
            self.assertEqual(patches[0][2], {"notes": None})
            self.assertIsNone(client.visit_details["v1"]["notes"])
            # idempotent: no second PATCH once the note is empty
            p2a.clear_visit_notes(client, args)
            patches = [c for c in client.calls if c[0] == "PATCH" and c[1] == "/api/visits/v1"]
            self.assertEqual(len(patches), 1)


if __name__ == "__main__":
    unittest.main()
