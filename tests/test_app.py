"""Tests for cross-page constraints, feasible translation ranges,
pending pages, pinning and infeasibility rollback."""

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image

from app import create_app
from app.render import render_montage
from app.solver import PairConstraint, Pin, solve
from app.store import ProjectStore


def make_png(color, w=120, h=100):
    img = Image.new("RGBA", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def pair(a, ax, ay, b, bx, by, t):
    return PairConstraint(a, ax, ay, b, bx, by, t)


class SolverTests(unittest.TestCase):
    def test_single_pair_tolerance_range(self):
        # page 1 at origin; one pair implies dx2 == (ax - bx) +/- t
        res = solve(
            ["1", "2"],
            [pair("1", 80, 50, "2", 20, 50, t=5)],
            [],
            "1",
        )
        self.assertTrue(res.feasible, res.reason)
        r = res.ranges["2"]
        # ax - bx = 60 -> dx2 in [55, 65]; y deviation 0 -> dy2 in [-5, 5]
        self.assertEqual((r.dx_min, r.dx_max), (55, 65))
        self.assertEqual((r.dy_min, r.dy_max), (-5, 5))
        # baseline page pinned at zero
        r1 = res.ranges["1"]
        self.assertEqual((r1.dx_min, r1.dx_max, r1.dy_min, r1.dy_max), (0, 0, 0, 0))
        self.assertEqual(res.translations["2"], (55, -5))  # lower bound chosen
        self.assertEqual(res.pending, [])

    def test_two_pairs_intersect_ranges(self):
        # pair 1: ax-bx = 60 -> dx2 in [55, 65]
        # pair 2: ax-bx = 65 -> dx2 in [60, 70]  -> intersection [60, 65]
        res = solve(
            ["1", "2"],
            [
                pair("1", 80, 0, "2", 20, 0, t=5),
                pair("1", 95, 0, "2", 30, 0, t=5),
            ],
            [],
            "1",
        )
        self.assertTrue(res.feasible)
        r = res.ranges["2"]
        self.assertEqual((r.dx_min, r.dx_max), (60, 65))

    def test_inconsistent_pairs_negative_cycle(self):
        # pair 1 wants dx2 ~ 60, pair 2 wants dx2 ~ 80; tolerance 5 each
        # discrepancy 20 > 2*5 -> infeasible
        res = solve(
            ["1", "2"],
            [
                pair("1", 80, 0, "2", 20, 0, t=5),
                pair("1", 100, 0, "2", 20, 0, t=5),
            ],
            [],
            "1",
        )
        self.assertFalse(res.feasible)
        self.assertIn("负环", res.reason)

    def test_zero_tolerance_exact(self):
        res = solve(
            ["1", "2"],
            [
                pair("1", 80, 40, "2", 20, 10, t=0),
                pair("1", 90, 60, "2", 30, 30, t=0),
            ],
            [],
            "1",
        )
        self.assertTrue(res.feasible)
        r = res.ranges["2"]
        self.assertEqual((r.dx_min, r.dx_max), (60, 60))
        self.assertEqual((r.dy_min, r.dy_max), (30, 30))

    def test_independent_x_and_y_tolerance(self):
        res = solve(
            ["1", "2"],
            [pair("1", 50, 50, "2", 10, 40, t=3)],
            [],
            "1",
        )
        r = res.ranges["2"]
        # dx deviation 40 -> [37,43]; dy deviation 10 -> [7,13]
        self.assertEqual((r.dx_min, r.dx_max), (37, 43))
        self.assertEqual((r.dy_min, r.dy_max), (7, 13))

    def test_disconnected_page_is_pending(self):
        res = solve(
            ["1", "2", "3"],
            [pair("1", 10, 10, "2", 10, 10, t=2)],
            [],
            "1",
        )
        self.assertTrue(res.feasible)
        self.assertEqual(res.pending, ["3"])
        self.assertNotIn("3", res.ranges)
        self.assertIn("2", res.ranges)

    def test_chain_connection(self):
        # 1 -> 2 -> 3, page 3 connects only via page 2
        res = solve(
            ["1", "2", "3"],
            [
                pair("1", 90, 50, "2", 10, 50, t=0),   # dx2 = 80
                pair("2", 90, 50, "3", 10, 50, t=0),   # dx3 - dx2 = 80
            ],
            [],
            "1",
        )
        self.assertTrue(res.feasible)
        self.assertEqual(res.pending, [])
        self.assertEqual(res.ranges["3"].dx_min, 160)
        self.assertEqual(res.ranges["3"].dx_max, 160)

    def test_pin_collapses_range(self):
        res = solve(
            ["1", "2"],
            [pair("1", 80, 50, "2", 20, 50, t=10)],
            [Pin("2", 62, 3)],
            "1",
        )
        self.assertTrue(res.feasible)
        r = res.ranges["2"]
        self.assertEqual((r.dx_min, r.dx_max), (62, 62))
        self.assertEqual((r.dy_min, r.dy_max), (3, 3))

    def test_pin_outside_range_infeasible(self):
        res = solve(
            ["1", "2"],
            [pair("1", 80, 50, "2", 20, 50, t=5)],
            [Pin("2", 999, 0)],
            "1",
        )
        self.assertFalse(res.feasible)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = ProjectStore()
        self.ids = self.store.add_pages([
            ("a.png", make_png((255, 0, 0, 255))),
            ("b.png", make_png((0, 255, 0, 255))),
        ])
        self.a, self.b = self.ids

    def test_first_pair_renders_montage(self):
        out = self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        self.assertTrue(out["accepted"])
        png, bounds = self.store.montage()
        self.assertTrue(png.startswith(b"\x89PNG"))
        # b placed dx in [55,65], lower bound 55; canvas width 120 + 55
        self.assertEqual(bounds[2], 175)
        st = self.store.state()
        self.assertIn(self.b, st["solution"]["ranges"])
        self.assertEqual(st["solution"]["ranges"][self.b]["dx_min"], 55)

    def test_bad_pair_rolls_back_keeps_montage_and_pins(self):
        # good pair first
        good = self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        self.assertTrue(good["accepted"])
        png_before, _ = self.store.montage()
        # pin inside the feasible range [55,65]; pinning re-renders
        pin_out = self.store.pin_page(self.b, 60, 0)
        self.assertTrue(pin_out["accepted"])
        self.assertEqual(self.store.pins[self.b], {"x": 60, "y": 0})
        png_before, _ = self.store.montage()

        # now a conflicting pair -> must roll back
        bad = self.store.add_pair(self.a, 100, 50, self.b, 20, 50, 5)
        self.assertFalse(bad["accepted"])
        self.assertTrue(bad["rolled_back"])
        # pair rejected
        self.assertEqual(len(self.store.pairs), 1)
        # pin retained
        self.assertEqual(self.store.pins[self.b], {"x": 60, "y": 0})
        # previous montage retained byte-for-byte
        png_after, _ = self.store.montage()
        self.assertEqual(png_before, png_after)
        # solution still reports the pinned, feasible state
        r = self.store.state()["solution"]["ranges"][self.b]
        self.assertEqual(r["dx_min"], 60)

    def test_bad_pin_rolls_back(self):
        self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        bad = self.store.pin_page(self.b, 999, 0)
        self.assertFalse(bad["accepted"])
        self.assertNotIn(self.b, self.store.pins)
        # still montage available
        self.assertIsNotNone(self.store.montage()[0])

    def test_repin_keeps_other_pins_fixed(self):
        # add a third page
        c = self.store.add_pages([("c.png", make_png((0, 0, 255, 255)))])[0]
        self.store.add_pair(self.a, 90, 50, self.b, 10, 50, 0)   # db = 80
        self.store.add_pair(self.b, 90, 50, c, 10, 50, 0)        # dc - db = 80
        self.store.pin_page(self.b, 80, 0)
        # pin c inside its range (dc = 160 exactly)
        ok = self.store.pin_page(c, 160, 0)
        self.assertTrue(ok["accepted"])
        # re-pin b; c's pin must stay at 160 and the re-solve must respect it
        ok2 = self.store.pin_page(self.b, 80, 0)
        self.assertTrue(ok2["accepted"])
        self.assertEqual(self.store.pins[c], {"x": 160, "y": 0})
        self.assertEqual(
            self.store.state()["solution"]["translations"][c],
            {"dx": 160, "dy": 0},
        )

    def test_delete_pair_relaxes_and_re_renders(self):
        r1 = self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        pair_id = self.store.pairs[0]["id"]
        # wants dx2 ~ 80 vs first pair's ~60, gap exceeds 2*t -> infeasible
        r2 = self.store.add_pair(self.a, 100, 50, self.b, 20, 50, 5)
        self.assertFalse(r2["accepted"])  # inconsistent -> rolled back
        out = self.store.delete_pair(pair_id)
        self.assertTrue(out["accepted"])
        self.assertEqual(self.store.pairs, [])
        # page b now pending, montage only contains a
        self.assertEqual(self.store.state()["solution"]["pending"], [self.b])

    def test_pending_page_excluded_from_montage(self):
        c = self.store.add_pages([("c.png", make_png((0, 0, 0, 255)))])[0]
        self.store.add_pair(self.a, 80, 50, self.b, 20, 50, 5)
        st = self.store.state()
        self.assertEqual(st["solution"]["pending"], [c])
        self.assertNotIn(c, st["solution"]["translations"])


class RenderTests(unittest.TestCase):
    def test_paint_order_follows_upload_order_not_id(self):
        # ids chosen so lexicographic order would put the red "second"
        # page first; explicit order must still paint it on top
        red = Image.new("RGBA", (10, 10), (255, 0, 0, 255))
        blue = Image.new("RGBA", (10, 10), (0, 0, 255, 255))
        images = {"zzz": red, "aaa": blue}
        png, bounds = render_montage(
            images, {"zzz": (0, 0), "aaa": (0, 0)}, order=["aaa", "zzz"]
        )
        out = Image.open(io.BytesIO(png))
        # later-in-order red overlays blue
        self.assertEqual(out.getpixel((5, 5))[:3], (255, 0, 0))
        self.assertEqual(bounds, (0, 0, 10, 10))

    def test_negative_translation_shifts_canvas_origin(self):
        red = Image.new("RGBA", (10, 10), (255, 0, 0, 255))
        png, bounds = render_montage(
            {"a": red}, {"a": (-4, -7)}, order=["a"]
        )
        out = Image.open(io.BytesIO(png))
        self.assertEqual((out.width, out.height), (10, 10))
        self.assertEqual(bounds, (-4, -7, 10, 10))
        self.assertEqual(out.getpixel((0, 0))[:3], (255, 0, 0))


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.store = self.app.extensions["store"]

    def upload(self, name="a.png", color=(200, 100, 50, 255)):
        resp = self.client.post(
            "/api/pages",
            data={"files": (io.BytesIO(make_png(color)), name)},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.get_json()["added"][0]

    def test_full_flow_over_http(self):
        a = self.upload("a.png", (255, 0, 0, 255))
        b = self.upload("b.png", (0, 255, 0, 255))

        # page image fetch
        self.assertEqual(self.client.get(f"/api/pages/{a}/image").status_code, 200)

        # good pair
        resp = self.client.post("/api/pairs", json={
            "page_a": a, "ax": 80, "ay": 50,
            "page_b": b, "bx": 20, "by": 50, "tolerance": 5,
        })
        self.assertEqual(resp.status_code, 200)
        rng = resp.get_json()["state"]["solution"]["ranges"][b]
        self.assertEqual(rng["dx_min"], 55)

        # montage download
        m = self.client.get("/api/montage")
        self.assertEqual(m.status_code, 200)
        self.assertEqual(m.mimetype, "image/png")
        self.assertTrue(m.data.startswith(b"\x89PNG"))

        # infeasible pin -> 409, state retained
        bad = self.client.post("/api/pins", json={"page_id": b, "x": 999, "y": 0})
        self.assertEqual(bad.status_code, 409)
        self.assertIn("rolled_back", bad.get_json())
        # montage still served
        self.assertEqual(self.client.get("/api/montage").status_code, 200)

        # feasible pin
        ok = self.client.post("/api/pins", json={"page_id": b, "x": 60, "y": 0})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(
            ok.get_json()["state"]["solution"]["ranges"][b]["dx_min"], 60
        )

        # validation: non-PNG rejected
        bad_file = self.client.post(
            "/api/pages",
            data={"files": (io.BytesIO(b"not an image"), "x.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_file.status_code, 400)

        # reset clears everything
        self.assertEqual(self.client.post("/api/reset").status_code, 200)
        self.assertEqual(self.client.get("/api/montage").status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
