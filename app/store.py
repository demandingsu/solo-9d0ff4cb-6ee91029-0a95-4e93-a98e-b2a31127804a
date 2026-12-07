"""In-memory project state with transactional snapshot / rollback semantics.

Concurrency model
-----------------
* ``_lock`` (RLock) guards the *committed* state: page metadata, pairs,
  pins, the monotonic ``revision`` and the published last-good artefacts
  (``montage_png`` / ``montage_bounds`` / ``last_solution``).  Readers
  (``state``, ``montage``, ``page_image_bytes``) only hold this lock for a
  short reference/dict copy, so a download or state poll never waits for a
  slow re-render.
* ``_txn`` (Lock) serialises mutation transactions (add/delete pair,
  pin/unpin, upload, reset).  Each transaction builds a *candidate*
  pairs/pins state, solves and renders it **without** holding ``_lock``;
  only after the new PNG has been rendered successfully are the new pairs,
  pins, solution and artefacts swapped in atomically under ``_lock`` and
  ``revision`` bumped.

Failure semantics
----------------
* solver reports infeasible (negative cycle / empty range) -> candidate is
  discarded, the previous committed state and montage stay published and
  the API returns ``accepted=False`` with the reason (HTTP 409);
* rendering raises (e.g. canvas too large) -> the candidate is discarded
  the same way and the failure reason is returned; the orphan-edit bug
  (mutation already appended before a render crash, visible after refresh)
  cannot happen;
* an optional ``base_revision`` optimistic check lets two simultaneous edits
  get a "please retry" conflict instead of one stale result overwriting the
  other.  Mutations without it are simply serialised by ``_txn``.

Uploaded images are immutable and therefore not part of the transaction.
"""

from __future__ import annotations

import copy
import io
import threading
import uuid

from PIL import Image

from .render import RenderError, render_montage
from .solver import PairConstraint, Pin, solve


class StoreError(Exception):
    """400-class input / state error."""


class RevisionConflict(StoreError):
    """A mutation was based on a stale revision."""


class ProjectStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._txn = threading.Lock()
        self._reset_locked()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def _reset_locked(self):
        # page order matters: the first uploaded page is the reference
        self.page_order = []
        self.pages = {}          # id -> {id, filename, width, height}
        self.images = {}         # id -> PIL RGBA image
        self.image_bytes = {}    # id -> original png bytes
        self.pairs = []          # list of dicts
        self.pins = {}           # page_id -> {"x": int, "y": int}

        # monotonic version of the committed state; bumped on every commit
        self.revision = 0

        # warning from the most recent upload's render (None on success)
        self.last_upload_warning = None

        # last-good artefacts (published, immutable objects)
        self.last_good = None    # snapshot dict or None
        self.montage_png = None
        self.montage_bounds = None
        self.last_solution = None  # SolveResult of the accepted state

    def reset(self):
        with self._txn:
            with self._lock:
                self._reset_locked()
        return self.state()

    # ------------------------------------------------------------------ #
    # introspection (short critical sections only; never blocks on render)
    # ------------------------------------------------------------------ #
    def state(self):
        with self._lock:
            return self._state_locked()

    def _state_locked(self):
        sol = self.last_solution
        return {
            "revision": self.revision,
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

    def current_revision(self):
        with self._lock:
            return self.revision

    def page_image_bytes(self, page_id):
        with self._lock:
            if page_id not in self.pages:
                raise StoreError("页不存在")
            return self.image_bytes[page_id]

    def montage(self):
        """Return the last successfully rendered PNG (never a half state)."""
        with self._lock:
            if self.montage_png is None:
                raise StoreError("还没有可用拼稿")
            return self.montage_png, self.montage_bounds

    # ------------------------------------------------------------------ #
    # upload
    # ------------------------------------------------------------------ #
    def add_pages(self, files):
        """files: list of (filename, png-bytes). Returns added page ids."""
        # Decode / validate everything before touching committed state.
        decoded = []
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
            decoded.append((pid, filename, rgba, data))

        added = [pid for pid, _, _, _ in decoded]
        with self._txn:
            with self._lock:
                self.last_upload_warning = None
                new_order = list(self.page_order)
                new_pages = dict(self.pages)
                new_images = dict(self.images)
                new_bytes = dict(self.image_bytes)
                for pid, filename, rgba, data in decoded:
                    new_order.append(pid)
                    new_pages[pid] = {
                        "id": pid,
                        "filename": filename,
                        "width": rgba.width,
                        "height": rgba.height,
                    }
                    new_images[pid] = rgba
                    new_bytes[pid] = data

            # Solve/render the enlarged project off the publish lock.
            sol, png, bounds, render_error = self._solve_render(
                new_order, self.pairs, self.pins, new_images
            )

            with self._lock:
                self.page_order = new_order
                self.pages = new_pages
                self.images = new_images
                self.image_bytes = new_bytes
                self.last_solution = sol
                if png is not None:
                    self.montage_png = png
                    self.montage_bounds = bounds
                    self.last_good = {
                        "pairs": copy.deepcopy(self.pairs),
                        "pins": copy.deepcopy(self.pins),
                    }
                elif render_error is not None:
                    # Pages are kept (upload itself succeeded) but the fresh
                    # montage could not be produced; the previous artefact
                    # stays published and the route surfaces the warning.
                    self.last_upload_warning = render_error
                self.revision += 1

        return added

    # ------------------------------------------------------------------ #
    # constraint mutations
    # ------------------------------------------------------------------ #
    def add_pair(self, page_a, ax, ay, page_b, bx, by, tolerance,
                 base_revision=None):
        with self._lock:
            self._validate_page_locked(page_a)
            self._validate_page_locked(page_b)
            if page_a == page_b:
                raise StoreError("一对点必须落在两个不同的页上")
            self._validate_point_locked(page_a, ax, ay)
            self._validate_point_locked(page_b, bx, by)
            if tolerance < 0:
                raise StoreError("容差不能为负")

        pair = {
            "id": "pair" + uuid.uuid4().hex[:8],
            "page_a": page_a,
            "ax": ax, "ay": ay,
            "page_b": page_b,
            "bx": bx, "by": by,
            "tolerance": tolerance,
        }

        def candidate(pairs, pins):
            return pairs + [pair], pins

        return self._transact("补点", candidate, base_revision)

    def delete_pair(self, pair_id, base_revision=None):
        with self._lock:
            if not any(p["id"] == pair_id for p in self.pairs):
                raise StoreError("点对不存在")

        def candidate(pairs, pins):
            return [p for p in pairs if p["id"] != pair_id], pins

        # deletion only relaxes constraints, but go through the same
        # transactional path so render failures are still contained.
        return self._transact("删除点对", candidate, base_revision)

    def pin_page(self, page_id, x, y, base_revision=None):
        with self._lock:
            self._validate_page_locked(page_id)

        def candidate(pairs, pins):
            new_pins = dict(pins)
            new_pins[page_id] = {"x": x, "y": y}
            return pairs, new_pins

        return self._transact("固定页位置", candidate, base_revision)

    def unpin_page(self, page_id, base_revision=None):
        with self._lock:
            if page_id not in self.pins:
                raise StoreError("该页未固定")

        def candidate(pairs, pins):
            new_pins = {pid: v for pid, v in pins.items() if pid != page_id}
            return pairs, new_pins

        return self._transact("取消固定", candidate, base_revision)

    # ------------------------------------------------------------------ #
    # transaction internals
    # ------------------------------------------------------------------ #
    def _transact(self, action, build_candidate, base_revision):
        """Run one serialized mutation against candidate state.

        ``build_candidate(committed_pairs, committed_pins) ->
        (new_pairs, new_pins)`` must return fresh collections; the committed
        structures are never mutated until the final atomic commit.
        """
        with self._txn:
            with self._lock:
                current_rev = self.revision
                if base_revision is not None and int(base_revision) != current_rev:
                    return {
                        "accepted": False,
                        "rolled_back": False,
                        "conflict": True,
                        "code": "revision_conflict",
                        "action": action,
                        "error": "状态已在另一处被编辑更新，请刷新后重试",
                        "revision": current_rev,
                        "state": self._state_locked(),
                    }
                candidate_pairs, candidate_pins = build_candidate(
                    self.pairs, self.pins
                )

            sol, png, bounds, render_error = self._solve_render(
                self.page_order, candidate_pairs, candidate_pins, self.images
            )

            if not sol.feasible:
                # Constraint conflict: discard candidate, keep the published
                # pairs/pins/solution/montage exactly as they were.
                return {
                    "accepted": False,
                    "rolled_back": True,
                    "conflict": False,
                    "kind": "infeasible",
                    "action": action,
                    "error": sol.reason or "约束无解",
                    "state": self.state(),
                }

            if render_error is not None:
                # Rendering failed (e.g. canvas too large): the candidate
                # edit is discarded too, so a refresh can never resurrect
                # a pair/pin that was never successfully stitched.
                return {
                    "accepted": False,
                    "rolled_back": True,
                    "conflict": False,
                    "kind": "render_error",
                    "action": action,
                    "error": f"出图失败：{render_error}",
                    "state": self.state(),
                }

            with self._lock:
                self.pairs = candidate_pairs
                self.pins = candidate_pins
                self.last_solution = sol
                self.montage_png = png
                self.montage_bounds = bounds
                self.revision += 1
                self.last_good = {
                    "pairs": copy.deepcopy(self.pairs),
                    "pins": copy.deepcopy(self.pins),
                }
                state = self._state_locked()
                new_rev = self.revision

        return {
            "accepted": True,
            "rolled_back": False,
            "conflict": False,
            "action": action,
            "revision": new_rev,
            "state": state,
        }

    def _solve_render(self, page_order, pairs, pins, images):
        """Solve + render candidate state.

        Returns ``(sol, png_or_None, bounds_or_None, render_error_or_None)``.
        Never raises for render problems: they are reported via
        ``render_error`` so the transaction can roll back cleanly.
        """
        if not page_order:
            return None, None, None, None

        pair_cs = [
            PairConstraint(
                p["page_a"], p["ax"], p["ay"],
                p["page_b"], p["bx"], p["by"], p["tolerance"],
            )
            for p in pairs
        ]
        pin_cs = [Pin(pid, v["x"], v["y"]) for pid, v in pins.items()]
        sol = solve(page_order, pair_cs, pin_cs, page_order[0])
        if not sol.feasible or not sol.translations:
            return sol, None, None, None

        try:
            png, bounds = render_montage(
                images, sol.translations, order=page_order
            )
        except (RenderError, OverflowError, MemoryError, ValueError) as exc:
            return sol, None, None, str(exc)
        except Exception as exc:  # noqa: BLE001 - any render crash -> rollback
            return sol, None, None, f"{type(exc).__name__}: {exc}"
        return sol, png, bounds, None

    # ------------------------------------------------------------------ #
    # validation
    # ------------------------------------------------------------------ #
    def _validate_page_locked(self, pid):
        if pid not in self.pages:
            raise StoreError(f"页 {pid} 不存在")

    def _validate_point_locked(self, pid, x, y):
        page = self.pages[pid]
        if not (0 <= x < page["width"] and 0 <= y < page["height"]):
            raise StoreError(
                f"点 ({x}, {y}) 超出页 {pid} 范围 "
                f"({page['width']}x{page['height']})"
            )
