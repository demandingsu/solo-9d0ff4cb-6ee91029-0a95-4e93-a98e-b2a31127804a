"""In-memory project state with snapshot / rollback semantics.

Every constraint-changing mutation (adding a pair, pinning a page, deleting
a pair or pin) first snapshots the pair/pin state.  The constraint system
is then re-solved:

* feasible  -> the new state becomes the "last good" state and a fresh
  montage PNG is rendered;
* infeasible -> the mutation is rolled back to the snapshot and the
  previous montage and pin positions are retained.

Uploaded images are immutable and therefore not part of the snapshot.
"""

from __future__ import annotations

import copy
import io
import threading
import uuid

from PIL import Image

from .render import render_montage
from .solver import PairConstraint, Pin, solve


class StoreError(Exception):
    pass


class ProjectStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._reset_locked()

    def _reset_locked(self):
        # page order matters: the first uploaded page is the reference
        self.page_order = []
        self.pages = {}          # id -> {id, filename, width, height}
        self.images = {}         # id -> PIL RGBA image
        self.image_bytes = {}    # id -> original png bytes
        self.pairs = []          # list of dicts
        self.pins = {}           # page_id -> {"x": int, "y": int}

        # last-good artefacts
        self.last_good = None    # snapshot dict or None
        self.montage_png = None
        self.montage_bounds = None
        self.last_solution = None  # SolveResult of the accepted state

    # ------------------------------------------------------------------ #
    # introspection
    # ------------------------------------------------------------------ #
    def state(self):
        with self._lock:
            sol = self.last_solution
            return {
                "pages": [self.pages[pid] for pid in self.page_order],
                "first_page": self.page_order[0] if self.page_order else None,
                "pairs": copy.deepcopy(self.pairs),
                "pins": copy.deepcopy(self.pins),
                "solution": self._solution_json(sol) if sol else None,
                "has_montage": self.montage_png is not None,
                "montage_bounds": self.montage_bounds,
            }

    @staticmethod
    def _solution_json(sol):
        return {
            "feasible": sol.feasible,
            "reason": sol.reason,
            "pending": list(sol.pending),
            "ranges": {
                pid: {
                    "dx_min": r.dx_min,
                    "dx_max": r.dx_max,
                    "dy_min": r.dy_min,
                    "dy_max": r.dy_max,
                }
                for pid, r in sol.ranges.items()
            },
            "translations": {
                pid: {"dx": xy[0], "dy": xy[1]}
                for pid, xy in sol.translations.items()
            },
        }

    def page_image_bytes(self, page_id):
        with self._lock:
            if page_id not in self.pages:
                raise StoreError("页不存在")
            return self.image_bytes[page_id]

    def montage(self):
        with self._lock:
            if self.montage_png is None:
                raise StoreError("还没有可用拼稿")
            return self.montage_png, self.montage_bounds

    # ------------------------------------------------------------------ #
    # upload / reset
    # ------------------------------------------------------------------ #
    def add_pages(self, files):
        """files: list of (filename, png-bytes). Returns added page ids."""
        with self._lock:
            added = []
            for filename, data in files:
                try:
                    img = Image.open(io.BytesIO(data))
                    img.load()
                except Exception as exc:  # noqa: BLE001
                    raise StoreError(f"{filename} 不是有效图片: {exc}") from exc
                if img.format != "PNG":
                    raise StoreError(f"{filename} 不是 PNG（收到 {img.format}）")
                rgba = img.convert("RGBA")
                pid = "p" + uuid.uuid4().hex[:10]
                self.page_order.append(pid)
                self.pages[pid] = {
                    "id": pid,
                    "filename": filename,
                    "width": rgba.width,
                    "height": rgba.height,
                }
                self.images[pid] = rgba
                self.image_bytes[pid] = data
                added.append(pid)

            # a new unconnected page changes nothing for existing
            # constraints; refresh the pending list / montage anyway
            self._recompute(allow_render=True)
            return added

    def reset(self):
        with self._lock:
            self._reset_locked()

    # ------------------------------------------------------------------ #
    # constraint mutations
    # ------------------------------------------------------------------ #
    def add_pair(self, page_a, ax, ay, page_b, bx, by, tolerance):
        with self._lock:
            self._validate_page(page_a)
            self._validate_page(page_b)
            if page_a == page_b:
                raise StoreError("一对点必须落在两个不同的页上")
            self._validate_point(page_a, ax, ay)
            self._validate_point(page_b, bx, by)
            if tolerance < 0:
                raise StoreError("容差不能为负")

            snapshot = self._snapshot()
            pair = {
                "id": "pair" + uuid.uuid4().hex[:8],
                "page_a": page_a,
                "ax": ax,
                "ay": ay,
                "page_b": page_b,
                "bx": bx,
                "by": by,
                "tolerance": tolerance,
            }
            self.pairs.append(pair)
            return self._commit_or_rollback(snapshot, "补点")

    def delete_pair(self, pair_id):
        with self._lock:
            snapshot = self._snapshot()
            before = len(self.pairs)
            self.pairs = [p for p in self.pairs if p["id"] != pair_id]
            if len(self.pairs) == before:
                self._restore(snapshot)
                raise StoreError("点对不存在")
            # deletion only relaxes constraints -> always feasible
            return self._commit_or_rollback(snapshot, "删除点对")

    def pin_page(self, page_id, x, y):
        with self._lock:
            self._validate_page(page_id)
            snapshot = self._snapshot()
            self.pins[page_id] = {"x": x, "y": y}
            return self._commit_or_rollback(snapshot, "固定页位置")

    def unpin_page(self, page_id):
        with self._lock:
            if page_id not in self.pins:
                raise StoreError("该页未固定")
            snapshot = self._snapshot()
            del self.pins[page_id]
            return self._commit_or_rollback(snapshot, "取消固定")

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    def _validate_page(self, pid):
        if pid not in self.pages:
            raise StoreError(f"页 {pid} 不存在")

    def _validate_point(self, pid, x, y):
        page = self.pages[pid]
        if not (0 <= x < page["width"] and 0 <= y < page["height"]):
            raise StoreError(
                f"点 ({x}, {y}) 超出页 {pid} 范围 "
                f"({page['width']}x{page['height']})"
            )

    def _snapshot(self):
        return {
            "pairs": copy.deepcopy(self.pairs),
            "pins": copy.deepcopy(self.pins),
            "last_good": self.last_good,
            "montage_png": self.montage_png,
            "montage_bounds": self.montage_bounds,
            "last_solution": self.last_solution,
        }

    def _restore(self, snapshot):
        self.pairs = snapshot["pairs"]
        self.pins = snapshot["pins"]
        self.last_good = snapshot["last_good"]
        self.montage_png = snapshot["montage_png"]
        self.montage_bounds = snapshot["montage_bounds"]
        self.last_solution = snapshot["last_solution"]

    def _build_constraints(self):
        pair_cs = [
            PairConstraint(
                p["page_a"], p["ax"], p["ay"],
                p["page_b"], p["bx"], p["by"], p["tolerance"],
            )
            for p in self.pairs
        ]
        pins = [Pin(pid, v["x"], v["y"]) for pid, v in self.pins.items()]
        return pair_cs, pins

    def _recompute(self, allow_render):
        """Solve the current state. On success refresh montage (if asked).

        Returns (solution, montage_bounds_or_None).
        """
        if not self.page_order:
            self.last_solution = None
            return None, None

        pair_cs, pins = self._build_constraints()
        sol = solve(self.page_order, pair_cs, pins, self.page_order[0])
        self.last_solution = sol

        bounds = None
        if sol.feasible and allow_render and sol.translations:
            png, bounds = render_montage(
                self.images, sol.translations, order=self.page_order
            )
            self.montage_png = png
            self.montage_bounds = bounds
            self.last_good = {
                "pairs": copy.deepcopy(self.pairs),
                "pins": copy.deepcopy(self.pins),
            }
        return sol, bounds

    def _commit_or_rollback(self, snapshot, action):
        """Re-solve after a mutation; roll back if infeasible."""
        if not self.page_order:
            self._restore(snapshot)
            raise StoreError("请先上传页")

        pair_cs, pins = self._build_constraints()
        sol = solve(self.page_order, pair_cs, pins, self.page_order[0])

        if not sol.feasible:
            self._restore(snapshot)
            return {
                "accepted": False,
                "rolled_back": True,
                "action": action,
                "error": sol.reason,
                "state": self.state(),
            }

        # feasible -> render and accept as the new last-good state
        png, bounds = render_montage(
            self.images, sol.translations, order=self.page_order
        )
        self.montage_png = png
        self.montage_bounds = bounds
        self.last_solution = sol
        self.last_good = {
            "pairs": copy.deepcopy(self.pairs),
            "pins": copy.deepcopy(self.pins),
        }
        return {
            "accepted": True,
            "rolled_back": False,
            "action": action,
            "state": self.state(),
        }
