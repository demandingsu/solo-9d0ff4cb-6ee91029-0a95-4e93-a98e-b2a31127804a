"""Difference-constraint solver for embroidery-piece translations.

Model
-----
Every page (sheet) i is placed by an integer pixel translation (dx_i, dy_i)
relative to the first page, whose translation is fixed at (0, 0).

For a matched point pair between page i and page j, with page-local
coordinates (ax, ay) on page i and (bx, by) on page j, the *same physical
point* implies:

    bx + dx_j = ax + dx_i   ->   dx_j - dx_i = ax - bx
    by + dy_j = ay + dy_i   ->   dy_j - dy_i = ay - by

With a tolerance t (the deviation of every pair must be within the
tolerance, independently in x and in y), each pair contributes four
difference constraints:

    dx_j - dx_i <= (ax - bx) + t
    dx_i - dx_j <= (bx - ax) + t
    dy_j - dy_i <= (ay - by) + t
    dy_i - dy_j <= (by - ay) + t

A fixed (pinned) page i at (px, py) pins both variables with upper and
lower bounds, which are also expressed as difference constraints against a
constant node x0 whose value is 0:

    dx_i <= px,  -dx_i <= -px   (analogously for y)

The difference system is solved with Floyd-Warshall.  A negative cycle
means the constraints are infeasible.  For every node reachable from x0
(via pin chains / pairs connecting back to the first page) the tightest
bounds give the feasible integer translation range:

    -dist[i][x0] <= v_i <= dist[x0][i]

Pages not reachable from the first page have no determined range and are
reported as "pending" (not connectable to the first page).
"""

from __future__ import annotations

from dataclasses import dataclass, field

INF = 10**100


@dataclass
class PairConstraint:
    page_a: str
    ax: int
    ay: int
    page_b: str
    bx: int
    by: int
    tolerance: int


@dataclass
class Pin:
    page_id: str
    x: int
    y: int


@dataclass
class PageRange:
    page_id: str
    dx_min: int
    dx_max: int
    dy_min: int
    dy_max: int


@dataclass
class SolveResult:
    feasible: bool
    # page id -> feasible integer range; only connected pages appear
    ranges: dict = field(default_factory=dict)
    # pages not connectable to the first page
    pending: list = field(default_factory=list)
    # page id -> chosen integer translation (lower bound of the range)
    translations: dict = field(default_factory=dict)
    # negative-cycle description when infeasible
    reason: str | None = None


def _floyd(nodes, edges):
    """edges: list of (u, v, w) meaning v - u <= w. Returns (idx, dist).

    Unreachable pairs stay exactly INF.  Both legs of every relaxation are
    guarded: adding a finite distance to INF must never produce a value just
    below INF, which would make disconnected nodes look reachable (and then
    yield enormous fake translations).
    """
    idx = {node: k for k, node in enumerate(nodes)}
    n = len(nodes)
    dist = [[INF] * n for _ in range(n)]
    for k in range(n):
        dist[k][k] = 0
    for u, v, w in edges:
        i, j = idx[u], idx[v]
        if w < dist[i][j]:
            dist[i][j] = w
    for k in range(n):
        dk = dist[k]
        for i in range(n):
            dik = dist[i][k]
            if dik == INF:
                continue
            di = dist[i]
            for j in range(n):
                dkj = dk[j]
                if dkj == INF:
                    continue
                nd = dik + dkj
                if nd < di[j]:
                    di[j] = nd
    return idx, dist


def _reachable(d, i, j):
    """True when a real finite path exists (INF sentinel must not count)."""
    return d[i][j] < INF // 2


def solve(page_ids, pairs, pins, first_page_id):
    """Solve the translation constraint system.

    page_ids: list of page ids in canonical (upload) order
    pairs:    list of PairConstraint
    pins:     list of Pin (first page is implicitly pinned at origin)
    first_page_id: id of the reference page

    Returns SolveResult.
    """
    x0 = "__const__"
    nodes = [x0] + list(page_ids)

    x_edges, y_edges = [], []

    def bound(edges, var, value):
        # var <= value  and  -var <= -value
        edges.append((x0, var, value))
        edges.append((var, x0, -value))

    # first page fixed at (0, 0)
    bound(x_edges, first_page_id, 0)
    bound(y_edges, first_page_id, 0)

    for pin in pins:
        if pin.page_id == first_page_id:
            continue
        bound(x_edges, pin.page_id, pin.x)
        bound(y_edges, pin.page_id, pin.y)

    for p in pairs:
        ex = p.ax - p.bx  # dx_b - dx_a == ex
        ey = p.ay - p.by  # dy_b - dy_a == ey
        t = p.tolerance
        x_edges.append((p.page_a, p.page_b, ex + t))
        x_edges.append((p.page_b, p.page_a, -ex + t))
        y_edges.append((p.page_a, p.page_b, ey + t))
        y_edges.append((p.page_b, p.page_a, -ey + t))

    idx_x, dist_x = _floyd(nodes, x_edges)
    idx_y, dist_y = _floyd(nodes, y_edges)

    # negative cycle => infeasible
    for k in range(len(nodes)):
        if dist_x[k][k] < 0:
            return SolveResult(False, reason=f"x 约束出现负环（节点 {nodes[k]}），无可行平移")
        if dist_y[k][k] < 0:
            return SolveResult(False, reason=f"y 约束出现负环（节点 {nodes[k]}），无可行平移")

    k0x = idx_x[x0]
    k0y = idx_y[x0]
    ranges = {}
    translations = {}
    pending = []

    for pid in page_ids:
        kx = idx_x[pid]
        ky = idx_y[pid]
        # reachable from x0 in both dimensions?  A page with no constraint
        # path back to the reference/fixed anchor stays pending and must
        # never receive a (garbage) translation or enter the montage.
        if not _reachable(dist_x, k0x, kx) or not _reachable(dist_y, k0y, ky):
            pending.append(pid)
            continue
        # -dist[i][x0] <= v <= dist[x0][i]
        dx_max = dist_x[k0x][kx]
        dx_min = -dist_x[kx][k0x]
        dy_max = dist_y[k0y][ky]
        dy_min = -dist_y[ky][k0y]
        if dx_min > dx_max or dy_min > dy_max:
            return SolveResult(
                False,
                reason=f"页 {pid} 的可行区间为空，约束冲突",
            )
        ranges[pid] = PageRange(pid, dx_min, dx_max, dy_min, dy_max)
        translations[pid] = (dx_min, dy_min)

    return SolveResult(
        feasible=True,
        ranges=ranges,
        pending=pending,
        translations=translations,
    )
