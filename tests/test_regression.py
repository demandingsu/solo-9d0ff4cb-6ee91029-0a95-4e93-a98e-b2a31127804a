"""Regression tests for the collage-page fixes.

Covers the reported scenario:
  * three PNGs uploaded, point pairs only on the first two, second aligned
    to the top-left; the disconnected third page must stay 待拼 and must
    never enter the montage (Floyd-Warshall INF-corruption regression);
  * a render failure (oversized canvas) returns a reason, rolls the edit
    back, keeps the previous PNG byte-for-byte and stays consistent after
    a refresh;
  * monotonic revisions + optimistic base_revision conflict (retry prompt);
  * concurrent mutations are serialised without lost updates;
  * reads of state / last-good montage do not block while a render runs.
"""

import io
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from app import create_app
from app.render import RenderError
from app.solver import INF, PairConstraint, _floyd, solve
from app.store import ProjectStore


def make_png(color, w=240, h=180):
    img = Image.new("RGBA", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def pair(a, ax, ay, b, bx, by, t):
    return PairConstraint(a, ax, ay, b, bx, by, t)


class FloydInfRegressionTests(unittest.TestCase):
    def test_disconnected_page_has_no_fake_ranges(self):
        # The baseline relaxation computed INF + finite < INF and marked the
        # isolated third page reachable with translations around -1e12, which
        # made the renderer overflow.  It must now be reported pending.
        res = solve(
            ["p1", "p2", "p3"],
            [pair("p1", 30, 30, "p2", 150, 120, 5)],
            [],
            "p1",
        )
        self.assertTrue(res.feasible, res.reason)
        self.assertEqual(res.pending, ["p3"])
        self.assertNotIn("p3", res.ranges)
        self.assertNotIn("p3", res.translations)
        r2 = res.ranges["p2"]
        # ex = 30-150 = -120, ey = 30-120 = -90 -> left/up shift
        self.assertEqual((r2.dx_min, r2.dx_max), (-125, -115))
        self.assertEqual((r2.dy_min, r2.dy_max), (-95, -85))
        self.assertEqual(res.translations["p2"], (-125, -95))

    def test_isolated_node_distances_stay_inf(self):
        idx, dist = _floyd(
            ["x0", "p1", "p2", "p3"],
            [("x0", "p1", 0), ("p1", "x0", 0),
             ("p1", "p2", -115), ("p2", "p1", 125)],
        )
        self.assertEqual(dist[idx["x0"]][idx["p3"]], INF)
        self.assertEqual(dist[idx["p3"]][idx["x0"]], INF)
        self.assertEqual(dist[idx["p3"]][idx["p2"]], INF)


class ThreePageScenarioTests(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore()
        self.p1, self.p2, self.p3 = self.store.add_pages([
            ("sheet1-red.png", make_png((220, 40, 40, 255))),
            ("sheet2-green.png", make_png((40, 180, 70, 255))),
            ("sheet3-blue.png", make_png((40, 60, 220, 255))),
        ])

    def test_pair_and_topleft_pin_exclude_third_page(self):
        # Pair only between the first two sheets; the shared mark sits at the
        # top-left of sheet 1 and lower-right of sheet 2 -> sheet 2 shifts
        # left/up.
        out = self.store.add_pair(self.p1, 30, 30, self.p2, 150, 120, 5)
        self.assertTrue(out["accepted"], out)
        sol = self.store.last_solution
        self.assertEqual(sol.pending, [self.p3])
        self.assertEqual(sol.translations[self.p2], (-125, -95))

        # Pin sheet 2 at the lower bound = left/top-most alignment.
        pin = self.store.pin_page(self.p2, -125, -95)
        self.assertTrue(pin["accepted"], pin)
        self.assertEqual(self.store.pins[self.p2], {"x": -125, "y": -95})

        png, bounds = self.store.montage()
        img = Image.open(io.BytesIO(png)).convert("RGBA")
        self.assertEqual(img.size, (365, 275))
        self.assertEqual(bounds, (-125, -95, 365, 275))

        colors = img.getcolors(maxcolors=10_000_000)
        # Pure blue is sheet 3's fill; it must be absent from the montage.
        blue = sum(cnt for cnt, col in colors
                   if col[2] > 150 and col[0] < 100 and col[1] < 120)
        self.assertEqual(blue, 0)
        # Green sheet 2 occupies the canvas top-left corner.
        self.assertEqual(img.getpixel((2, 2))[:3], (40, 180, 70))

        st = self.store.state()
        self.assertEqual(st["solution"]["pending"], [self.p3])
        self.assertNotIn(self.p3, st["solution"]["translations"])

    def test_render_failing_pair_rolls_back_and_survives_refresh(self):
        good = self.store.add_pair(self.p1, 30, 30, self.p2, 150, 120, 5)
        self.assertTrue(good["accepted"])
        self.store.pin_page(self.p2, -125, -95)
        png_before, _ = self.store.montage()
        rev_before = self.store.current_revision()

        # Huge tolerance on a pair involving the disconnected third page
        # yields a feasible constraint system but an astronomic canvas.
        bad = self.store.add_pair(
            self.p1, 10, 10, self.p3, 10, 10, 10 ** 12
        )
        self.assertFalse(bad["accepted"])
        self.assertTrue(bad["rolled_back"])
        self.assertEqual(bad["kind"], "render_error")
        self.assertIn("画布过大", bad["error"])

        # The failed pair must not be persisted (the baseline leaked it and
        # it reappeared after a browser refresh).
        self.assertEqual(len(self.store.pairs), 1)
        self.assertNotIn(self.p3, self.store.pins)
        self.assertEqual(self.store.current_revision(), rev_before)

        # "Refresh" == a fresh state fetch: consistent and still pending.
        st = self.store.state()
        self.assertEqual(len(st["pairs"]), 1)
        self.assertEqual(st["solution"]["pending"], [self.p3])
        png_after, _ = self.store.montage()
        self.assertEqual(png_before, png_after)

    def test_render_failing_pin_rolls_back(self):
        self.store.add_pair(self.p1, 80, 50, self.p2, 20, 50, 5)
        png_before, _ = self.store.montage()
        bad = self.store.pin_page(self.p3, 10 ** 9, 10 ** 9)
        self.assertFalse(bad["accepted"])
        self.assertEqual(bad["kind"], "render_error")
        self.assertNotIn(self.p3, self.store.pins)
        self.assertEqual(self.store.montage()[0], png_before)

    def test_infeasible_edit_keeps_previous_result(self):
        self.store.add_pair(self.p1, 80, 50, self.p2, 20, 50, 5)
        self.store.pin_page(self.p2, 60, 0)
        png_before, _ = self.store.montage()
        bad = self.store.add_pair(self.p1, 100, 50, self.p2, 20, 50, 5)
        self.assertFalse(bad["accepted"])
        self.assertEqual(bad["kind"], "infeasible")
        self.assertEqual(len(self.store.pairs), 1)
        self.assertEqual(self.store.pins[self.p2], {"x": 60, "y": 0})
        self.assertEqual(self.store.montage()[0], png_before)


class RevisionAndConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.store = self.app.extensions["store"]
        self.ids = self.store.add_pages([
            ("a.png", make_png((255, 0, 0, 255))),
            ("b.png", make_png((0, 255, 0, 255))),
            ("c.png", make_png((0, 0, 255, 255))),
        ])
        self.a, self.b, self.c = self.ids

    def test_revision_bumps_on_commit_only(self):
        rev = self.store.state()["revision"]
        self.assertEqual(rev, 1)  # upload committed once
        ok = self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        self.assertTrue(ok["accepted"])
        self.assertEqual(self.store.state()["revision"], rev + 1)
        bad = self.store.add_pair(self.a, 100, 50, self.b, 20, 50, 5)
        self.assertFalse(bad["accepted"])
        self.assertEqual(self.store.state()["revision"], rev + 1)

    def test_stale_base_revision_conflicts_over_http(self):
        # Current revision is 1 after upload.
        resp = self.client.post("/api/pins", json={
            "page_id": self.c, "x": 1, "y": 1, "base_revision": 0,
        })
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertTrue(body["conflict"])
        self.assertEqual(body["code"], "revision_conflict")
        self.assertIn("刷新", body["error"])
        # Conflict response carries the authoritative current state.
        self.assertEqual(body["state"]["revision"], 1)
        self.assertNotIn(self.c, self.store.pins)

        # Fresh base revision succeeds.
        resp = self.client.post("/api/pins", json={
            "page_id": self.c, "x": 1, "y": 1, "base_revision": 1,
        })
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.get_json()["state"]["revision"], 2)

    def test_two_simultaneous_edits_one_commits_one_gets_retry(self):
        self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        base = self.store.current_revision()
        outcomes = []
        lock = threading.Lock()

        def pin_b():
            r = self.store.pin_page(self.b, 60, 0, base_revision=base)
            with lock:
                outcomes.append(("b", r))

        def pin_c():
            r = self.store.pin_page(self.c, 7, 8, base_revision=base)
            with lock:
                outcomes.append(("c", r))

        t1 = threading.Thread(target=pin_b)
        t2 = threading.Thread(target=pin_c)
        t1.start(); t2.start(); t1.join(); t2.join()

        accepted = [r for _, r in outcomes if r["accepted"]]
        conflicts = [r for _, r in outcomes if r.get("code") == "revision_conflict"]
        self.assertEqual(len(accepted), 1, outcomes)
        self.assertEqual(len(conflicts), 1, outcomes)
        # Exactly one commit happened on top of `base`.
        self.assertEqual(self.store.current_revision(), base + 1)
        # The winning edit is visible in the published pins.
        self.assertTrue(
            self.store.pins.get(self.b) == {"x": 60, "y": 0}
            or self.store.pins.get(self.c) == {"x": 7, "y": 8}
        )

    def test_concurrent_edits_without_base_all_serialize(self):
        self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        rev_after_pair = self.store.current_revision()

        def pin_c(i):
            self.store.pin_page(self.c, i, i)

        threads = [threading.Thread(target=pin_c, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # All ten transactions committed (each pin of the disconnected c is
        # feasible at its exact coordinate and renders a small canvas).
        self.assertEqual(self.store.current_revision(), rev_after_pair + 10)
        st = self.store.state()
        self.assertEqual(st["revision"], rev_after_pair + 10)
        self.assertIn(self.c, self.store.pins)
        self.assertEqual(
            st["solution"]["translations"][self.c],
            {"dx": self.store.pins[self.c]["x"], "dy": self.store.pins[self.c]["y"]},
        )

    def test_reads_do_not_block_while_render_runs(self):
        self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        png_before, _ = self.store.montage()
        started = threading.Event()
        release = threading.Event()

        import app.store as store_mod
        original = store_mod.render_montage

        def slow_render(images, translations, order=None):
            started.set()
            release.wait(timeout=5)
            return original(images, translations, order=order)

        with mock.patch.object(store_mod, "render_montage", side_effect=slow_render):
            txn_result = {}

            def mutate():
                txn_result["r"] = self.store.pin_page(self.b, 60, 0)

            t = threading.Thread(target=mutate)
            t.start()
            self.assertTrue(started.wait(timeout=5))

            # While the candidate render is in flight, readers must get the
            # OLD published state / PNG immediately.
            t0 = time.monotonic()
            st = self.store.state()
            state_dt = time.monotonic() - t0
            t0 = time.monotonic()
            png_during, _ = self.store.montage()
            montage_dt = time.monotonic() - t0
            self.assertLess(state_dt, 0.5)
            self.assertLess(montage_dt, 0.5)
            self.assertEqual(png_during, png_before)
            # The new pin is not published yet.
            self.assertNotEqual(self.store.pins.get(self.b), {"x": 60, "y": 0})

            release.set()
            t.join(timeout=5)

        self.assertTrue(txn_result["r"]["accepted"], txn_result)
        self.assertEqual(self.store.pins[self.b], {"x": 60, "y": 0})
        png_after, _ = self.store.montage()
        self.assertNotEqual(png_after, png_before)


class ApiErrorShapeTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def test_non_png_and_missing_files_are_json_400(self):
        resp = self.client.post("/api/pages", data={}, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.get_json())

        resp = self.client.post(
            "/api/pages",
            data={"files": (io.BytesIO(b"not a png"), "x.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(resp.get_json()["error"])

    def test_montage_before_any_upload_is_json_error(self):
        resp = self.client.get("/api/montage")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.mimetype, "application/json")

    def test_api_responses_no_store_cache(self):
        self.client.post("/api/pages", data={"files": [
            (io.BytesIO(make_png((1, 2, 3, 255))), "a.png")]},
            content_type="multipart/form-data")
        resp = self.client.get("/api/state")
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
        self.assertEqual(resp.headers.get("X-Project-Revision"), "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
