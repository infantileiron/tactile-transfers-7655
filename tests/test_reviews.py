import random
import time
import tracemalloc
from contextlib import contextmanager

from app import feedback, reviews
from app.errors import BusinessError, Conflict, Forbidden, Missing
from app.jsoncodec import dump
from app.service import CatalogService
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER


class ReviewCase(CatalogCase):
    def observe(self, item_ids, actor=VIEWER):
        with self.catalog.store.transaction(write=True) as db:
            impression = feedback.expose(db, actor.name, 1, {"items": [{"id": item} for item in item_ids]})
        return impression

    def event(self, impression, item, event):
        return self.catalog.add_feedback(VIEWER, {
            "impression_id": impression, "item_id": item, "event": event})

    def entry(self, sheet, item_id):
        return next(item for item in sheet["items"] if item["item_id"] == item_id)

    def preview(self, **params):
        return self.catalog.review_preview(PUBLISHER, params or None)["sheet"]


class ReviewAnalysisTests(ReviewCase):
    def test_intrinsic_route_keeps_verdict_when_slot_moves(self):
        # Route A sits front and back across impressions; receipts stay strong in both buckets.
        for _ in range(6):
            impression = self.observe(["A", "B"])
            self.event(impression, "A", "selected")
            self.event(impression, "A", "completed")
        for _ in range(6):
            impression = self.observe(["B", "A"])
            self.event(impression, "A", "selected")
            self.event(impression, "A", "completed")
        sheet = self.preview(min_exposures=5)
        route = self.entry(sheet, "A")
        self.assertEqual(route["positions_seen"], ["front", "back"])
        self.assertEqual(route["verdict"], "intrinsic")
        self.assertEqual(route["front"]["arrival_rate"], 1.0)
        self.assertEqual(route["back"]["arrival_rate"], 1.0)
        self.assertEqual(sheet["totals"]["verdicts"]["intrinsic"], 1)

    def test_front_only_selection_boost_is_position_driven(self):
        for _ in range(6):
            impression = self.observe(["C", "D"])
            self.event(impression, "C", "selected")
            self.event(impression, "C", "completed")
        for _ in range(6):
            impression = self.observe(["D", "C"])
            self.event(impression, "D", "selected")
            self.event(impression, "D", "completed")
        sheet = self.preview(min_exposures=5)
        route = self.entry(sheet, "C")
        self.assertTrue(route["display_boost"])
        self.assertEqual(route["verdict"], "position_driven")
        self.assertIsNotNone(route["selection_lift"])
        self.assertGreaterEqual(route["selection_lift"], 1.25)

    def test_arrival_conflict_is_held_for_manual_review(self):
        # Good arrivals in the front bucket, failing arrivals in the back bucket: no slot-driven flip.
        for _ in range(6):
            impression = self.observe(["E", "F"])
            self.event(impression, "E", "completed")
        for _ in range(6):
            impression = self.observe(["F", "E"])
            self.event(impression, "E", "rejected")
        sheet = self.preview(min_exposures=5)
        route = self.entry(sheet, "E")
        self.assertEqual(route["verdict"], "pending")
        self.assertEqual(route["reason"], "conflicting_arrival_feedback")

    def test_single_position_segments_remain_pending(self):
        for _ in range(8):
            impression = self.observe(["G", "H"])
            self.event(impression, "G", "completed")
        sheet = self.preview(min_exposures=5)
        self.assertEqual(self.entry(sheet, "G")["verdict"], "pending")
        self.assertEqual(self.entry(sheet, "G")["reason"], "single_position_bucket")
        self.assertEqual(self.entry(sheet, "H")["verdict"], "pending")
        self.assertEqual(self.entry(sheet, "H")["reason"], "single_position_bucket")

    def test_insufficient_sample_is_pending_even_with_one_bucket_only(self):
        for _ in range(3):
            self.observe(["I", "J"])
        sheet = self.preview(min_exposures=5)
        self.assertEqual(self.entry(sheet, "I")["reason"], "insufficient_sample")
        self.assertEqual(self.entry(sheet, "I")["verdict"], "pending")

    def test_weak_route_requires_failing_arrivals_in_both_buckets(self):
        for _ in range(6):
            impression = self.observe(["K", "L"])
            self.event(impression, "K", "rejected")
        for _ in range(6):
            impression = self.observe(["L", "K"])
            self.event(impression, "K", "rejected")
        sheet = self.preview(min_exposures=5)
        route = self.entry(sheet, "K")
        self.assertEqual(route["verdict"], "weak")
        self.assertEqual(route["totals"]["failures"], 12)

    def test_front_slots_parameter_controls_bucket_split(self):
        for _ in range(4):
            self.observe(["M", "N", "O"])
        narrow = self.preview(front_slots=1)
        wide = self.preview(front_slots=2)
        self.assertEqual(self.entry(narrow, "N")["front"]["exposures"], 0)
        self.assertEqual(self.entry(narrow, "N")["back"]["exposures"], 4)
        self.assertEqual(self.entry(wide, "N")["front"]["exposures"], 4)
        self.assertEqual(self.entry(wide, "N")["back"]["exposures"], 0)

    def test_generation_scope_isolates_release_windows(self):
        first = self.observe(["P", "Q"])
        with self.catalog.store.transaction(write=True) as db:
            db.execute("UPDATE impressions SET generation=2 WHERE id=?", (first,))
        self.observe(["P", "Q"])
        whole = self.preview()
        scoped = self.preview(generation=2)
        self.assertEqual(self.entry(whole, "P")["totals"]["exposures"], 2)
        self.assertEqual(self.entry(scoped, "P")["totals"]["exposures"], 1)
        self.assertEqual(scoped["scope"]["generation"], 2)


class ReviewPublishTests(ReviewCase):
    def test_publish_keeps_old_sheet_when_a_later_write_fails(self):
        self.seed()
        for _ in range(3):
            self.observe(["A", "B"])
        first = self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "first")
        self.assertEqual(first["review_no"], 1)
        self.assertEqual(self.catalog.review_sheet(PUBLISHER)["review_no"], 1)

        class BrokenTransaction(Exception):
            pass

        original = self.catalog.store.transaction

        @contextmanager
        def sabotaged(write=False, prepare=False):
            with original(write=write, prepare=prepare) as db:
                if write:
                    raise BrokenTransaction()
                yield db

        self.catalog.store.transaction = sabotaged
        with self.assertRaises(BrokenTransaction):
            self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "second")
        self.catalog.store.transaction = original
        self.assertEqual(self.catalog.review_sheet(PUBLISHER)["review_no"], 1)
        self.assertEqual(self.catalog.review_sheet(PUBLISHER, 1)["checksum"], first["checksum"])
        with self.assertRaises(Missing):
            self.catalog.review_sheet(PUBLISHER, 2)

    def test_backfill_and_retry_do_not_double_count_confirmed_feedback(self):
        for _ in range(5):
            impression = self.observe(["A", "B"])
            payload = {"impression_id": impression, "item_id": "A", "event": "selected"}
            self.assertTrue(self.catalog.add_feedback(VIEWER, payload)["recorded"])
            # Retried submission and a later backfill of the same confirmed event.
            self.assertFalse(self.catalog.add_feedback(VIEWER, payload)["recorded"])
            self.assertFalse(self.catalog.add_feedback(VIEWER, payload)["recorded"])
        with self.catalog.store.transaction(write=True) as db:
            row = db.execute("SELECT impression,item,event FROM responses LIMIT 1").fetchone()
            inserted = db.execute(
                "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                (row["impression"], row["item"], row["event"])).rowcount
        self.assertEqual(inserted, 0)
        once = self.preview(min_exposures=1)
        again = self.preview(min_exposures=1)
        self.assertEqual(once, again)
        self.assertEqual(self.entry(once, "A")["totals"]["selections"], 5)

    def test_publish_is_idempotent_and_key_binds_content(self):
        self.seed()
        self.observe(["A", "B"])
        first = self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "shared")
        replay = self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "shared")
        self.assertEqual(replay["review_no"], first["review_no"])
        with self.assertRaises(Conflict):
            self.catalog.review_publish(PUBLISHER, {"min_exposures": 2}, "shared")
        journal = self.catalog.events(PUBLISHER)
        self.assertEqual([event["action"] for event in journal].count("review_publish"), 1)

    def test_republished_sheet_replaces_live_but_history_stays_complete(self):
        self.seed()
        self.observe(["A", "B"])
        first = self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "one")
        self.observe(["B", "A"])
        second = self.catalog.review_publish(PUBLISHER, {"min_exposures": 1}, "two")
        self.assertGreater(second["review_no"], first["review_no"])
        self.assertEqual(self.catalog.review_sheet(PUBLISHER)["review_no"], second["review_no"])
        history = self.catalog.review_history(PUBLISHER)["sheets"]
        self.assertEqual([row["review_no"] for row in history], [2, 1])
        self.assertEqual(self.catalog.review_sheet(PUBLISHER, first["review_no"])["checksum"],
                         first["checksum"])

    def test_viewer_and_editor_cannot_publish_or_read_reviews(self):
        self.seed()
        with self.assertRaises(Forbidden):
            self.catalog.review_preview(EDITOR)
        with self.assertRaises(Forbidden):
            self.catalog.review_publish(VIEWER, {}, "key")
        with self.assertRaises(Forbidden):
            self.catalog.review_sheet(EDITOR)

    def test_live_sheet_missing_before_first_publication(self):
        with self.assertRaises(Missing):
            self.catalog.review_sheet(PUBLISHER)
        self.assertEqual(self.catalog.review_history(PUBLISHER)["sheets"], [])

    def test_invalid_review_parameters_are_rejected(self):
        for payload in ({"front_slots": 0}, {"min_exposures": 0},
                        {"arrival_threshold": 1.5}, {"lift_threshold": 0.5},
                        {"generation": True}):
            with self.subTest(payload=payload), self.assertRaises(BusinessError):
                self.catalog.review_preview(PUBLISHER, payload)


class ReviewMigrationTests(ReviewCase):
    def test_version_one_database_backfills_positions(self):
        import sqlite3
        self.seed()
        path = self.catalog.store.path
        with self.catalog.store.transaction(write=True) as db:
            impression = feedback.expose(db, VIEWER.name, 1, {"items": [{"id": "A"}, {"id": "B"}]})
        del self.catalog
        connection = sqlite3.connect(path)
        connection.execute("DROP TABLE exposure_items")
        connection.execute("DROP TABLE review_sheets")
        connection.execute("DROP TABLE live_review")
        connection.execute("PRAGMA user_version=1")
        connection.commit()
        connection.close()

        reopened = CatalogService(path)
        with reopened.store.transaction() as db:
            rows = dict((row["item"], row["position"])
                        for row in db.execute("SELECT item,position FROM exposure_items"))
            self.assertEqual(rows, {"A": 1, "B": 2})
            sheet = reviews.build_sheet(db, reviews.review_params())
        self.assertEqual(sheet["totals"]["exposures"], 2)
        self.assertEqual(sheet["high_water"]["exposure"], 2)


class ReviewPerformanceTests(ReviewCase):
    def test_sixty_thousand_impressions_meet_latency_and_memory_budget(self):
        rng = random.Random(20261208)
        item_ids = [f"TG-{index:04d}" for index in range(480)]
        impression_rows, exposure_rows, response_rows = [], [], []
        for index in range(60_000):
            impression = f"perf-{index:08d}"
            ranked = rng.sample(item_ids, 8)
            impression_rows.append((impression, VIEWER.name, 1, dump(ranked)))
            exposure_rows.extend((impression, item, position)
                                 for position, item in enumerate(ranked, start=1))
            if rng.random() < 0.4:
                response_rows.append((impression, ranked[0], "selected"))
        with self.catalog.store.transaction(write=True) as db:
            db.executemany("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                           impression_rows)
            db.executemany("INSERT INTO exposure_items(impression,item,position) VALUES (?,?,?)",
                           exposure_rows)
            db.executemany("INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                           response_rows)
        with self.catalog.store.transaction() as db:
            reviews.build_sheet(db, reviews.review_params())  # warm query plans
            timings = []
            tracemalloc.start()
            for _ in range(7):
                start = time.perf_counter()
                sheet = reviews.build_sheet(db, reviews.review_params())
                timings.append((time.perf_counter() - start) * 1000)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        ordered = sorted(timings)
        p95 = ordered[max(0, round(0.95 * len(ordered)) - 1)]
        self.assertEqual(sheet["totals"]["impressions"], 60_000)
        self.assertEqual(sheet["totals"]["items"], 480)
        self.assertLess(p95, 250.0, f"p95={p95:.1f}ms timings={[round(t, 1) for t in timings]}")
        self.assertLess(peak, 128 * 1024 * 1024, f"peak={peak} bytes")
