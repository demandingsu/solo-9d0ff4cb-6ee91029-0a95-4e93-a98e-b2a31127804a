"""Live end-to-end checks for the embroidery stitcher against a running server.

Start the server first, exactly as Docker Compose does:

    docker compose up --build          # http://localhost:8000
    # or locally:
    PYTHONPATH=/path/to/deps \\
      python -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 \\
      --timeout 120 "app:create_app()"

Then:

    python tests/e2e_live.py [base_url]

It exercises, over real HTTP with real PNG bytes:
  1. the three-PNG story: pairs only on the first two, second pinned
     top-left, third stays 待拼 and is absent from the montage;
  2. render failure -> JSON 409 with reason, edit rolled back, old PNG
     byte-identical, state after a simulated refresh consistent;
  3. downloads of the last successful PNG while a re-render is in flight;
  4. concurrent edits -> revision conflict/retry and/or serial commits.

Exit code is non-zero if any check fails.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sys
import threading
import time
import uuid

from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get(
    "BASE_URL", "http://127.0.0.1:8000"
)
HOST = BASE.split("//", 1)[1]
if "/" in HOST:
    HOST = HOST.split("/", 1)[0]

FAILURES = []
PASSES = []


def check(name, cond, detail=""):
    if cond:
        PASSES.append(name)
        print(f"  PASS  {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILURES.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def http_request(method, path, body=None, headers=None, raw=False):
    """Return (status, headers, bytes)."""
    conn = http.client.HTTPConnection(HOST, timeout=180)
    hdr = dict(headers or {})
    conn.request(method, path, body=body, headers=hdr)
    resp = conn.getresponse()
    data = resp.read()
    out_headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, out_headers, data


def api(method, path, payload=None, base_revision=None):
    headers = {}
    body = None
    if payload is not None:
        p = dict(payload)
        if base_revision is not None:
            p["base_revision"] = base_revision
        body = json.dumps(p).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, hdrs, data = http_request(method, path, body, headers)
    try:
        js = json.loads(data.decode("utf-8"))
    except Exception:
        js = None
    return status, hdrs, data, js


def png_solid(color, w=240, h=180):
    buf = io.BytesIO()
    Image.new("RGBA", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def png_noise(w, h):
    """High-frequency noise sheet saved as grayscale PNG (small upload); the
    server converts to RGBA for compositing.  Encoding the noisy montage is
    slow enough to widen the re-render window."""
    noise = Image.effect_noise((w, h), 128)
    buf = io.BytesIO()
    noise.save(buf, format="PNG")
    return buf.getvalue()


def multipart_upload(fields):
    """fields: list of (field_name, filename, bytes)."""
    boundary = "----e2e" + uuid.uuid4().hex
    chunks = []
    for field, filename, data in fields:
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\n'.encode()
        )
        chunks.append(b"Content-Type: image/png\r\n\r\n")
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    status, hdrs, data = http_request(
        "POST", "/api/pages", body,
        {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return status, json.loads(data.decode())


def montage_png():
    status, hdrs, data = http_request("GET", "/api/montage")
    return status, hdrs, data


def blue_pixel_count(png_bytes):
    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    colors = img.getcolors(maxcolors=20_000_000) or []
    return sum(cnt for cnt, col in colors
               if col[2] > 150 and col[0] < 100 and col[1] < 120), img.size


def main():
    print(f"== E2E against {BASE} ==")

    # ---- static page served ------------------------------------------------
    status, _, data = http_request("GET", "/")
    check("拼稿页 / 返回 200", status == 200, f"status={status}")
    check("首页引用 app.js", b"/static/app.js" in data)
    status, _, jsdata = http_request("GET", "/static/app.js")
    check("app.js 返回 200 且含版本守卫",
          status == 200 and b"base_revision" in jsdata
          and b"revision_conflict" in jsdata, f"status={status}")

    api("POST", "/api/reset")

    # ---- Scenario 1: three PNGs, pair first two, top-left pin -------------
    print("\n[1] 三张 PNG：只给前两张标点，第二张向左上对齐，第三张待拼")
    red = png_solid((220, 40, 40, 255))
    green = png_solid((40, 180, 70, 255))
    blue = png_solid((40, 60, 220, 255))
    status, up = multipart_upload([
        ("files", "sheet1-red.png", red),
        ("files", "sheet2-green.png", green),
        ("files", "sheet3-blue.png", blue),
    ])
    check("上传三张 PNG 200", status == 200, f"status={status}")
    pages = up["state"]["pages"]
    p1, p2, p3 = [p["id"] for p in pages]
    rev_upload = up["state"]["revision"]
    check("上传后 revision=1", rev_upload == 1, f"rev={rev_upload}")
    check("上传后三张页都在", len(pages) == 3)

    status, _, img1 = http_request("GET", f"/api/pages/{p1}/image")
    check("页图可下载", status == 200 and img1.startswith(b"\x89PNG"), f"status={status}")

    status, _, _, r = api("POST", "/api/pairs", {
        "page_a": p1, "ax": 30, "ay": 30,
        "page_b": p2, "bx": 150, "by": 120, "tolerance": 5,
    })
    check("前两张提交点对 200", status == 200, f"status={status} body={r}")
    sol = r["state"]["solution"]
    check("第三张列为待拼", sol["pending"] == [p3], f"pending={sol['pending']}")
    r2 = sol["ranges"][p2]
    check("第二张可行范围为左上平移 [-125,-115]x[-95,-85]",
          (r2["dx_min"], r2["dx_max"], r2["dy_min"], r2["dy_max"])
          == (-125, -115, -95, -85), str(r2))
    rev_pair = r["state"]["revision"]
    check("点对提交后 revision=2", rev_pair == 2, f"rev={rev_pair}")

    status, _, _, pr = api("POST", "/api/pins", {
        "page_id": p2, "x": r2["dx_min"], "y": r2["dy_min"],
    }, base_revision=rev_pair)
    check("第二张固定在左下界（左上对齐）200", status == 200, f"status={status}")
    check("固定响应 accepted", pr.get("accepted") is True)
    rev_pin = pr["state"]["revision"]

    status, mhdr, montage1 = montage_png()
    check("拼稿 PNG 下载 200", status == 200 and montage1.startswith(b"\x89PNG"))
    bounds = mhdr.get("x-montage-bounds")
    check("画布边界 -125,-95,365,275", bounds == "-125,-95,365,275", bounds)
    blue_n, size = blue_pixel_count(montage1)
    check("第三张蓝色未进入拼稿（蓝像素=0）", blue_n == 0, f"blue={blue_n} size={size}")
    out_img = Image.open(io.BytesIO(montage1)).convert("RGBA")
    check("拼稿左上角是第二张绿色", out_img.getpixel((2, 2))[:3] == (40, 180, 70),
          str(out_img.getpixel((2, 2))))
    st = api("GET", "/api/state")[3]
    check("刷新状态：点对 1 条、固定 1 个、p3 待拼",
          len(st["pairs"]) == 1 and st["pins"].get(p2) == {"x": -125, "y": -95}
          and st["solution"]["pending"] == [p3])

    # ---- Scenario 2: render failure -> reason + retain old result ----------
    print("\n[2] 出图失败：提示原因、回滚、保留原结果，刷新后无幽灵点对")
    old_hash = hashlib.sha256(montage1).hexdigest()
    status, _, _, bad = api("POST", "/api/pins",
                            {"page_id": p3, "x": 10 ** 9, "y": 10 ** 9},
                            base_revision=rev_pin)
    check("超大坐标固定返回 409", status == 409, f"status={status}")
    check("失败体带原因且标记 render_error",
          bad.get("accepted") is False and bad.get("kind") == "render_error"
          and "画布过大" in bad.get("error", ""), bad.get("error", "")[:100])
    st = api("GET", "/api/state")[3]
    check("刷新后失败固定未残留", p3 not in st["pins"])
    check("revision 未因失败增长", st["revision"] == rev_pin,
          f"rev={st['revision']} expected={rev_pin}")
    check("点对仍只有成功的那 1 条", len(st["pairs"]) == 1)
    status, _, montage2 = montage_png()
    check("旧拼稿仍可下载且字节不变",
          status == 200 and hashlib.sha256(montage2).hexdigest() == old_hash)

    # A failing PAIR (huge tolerance) must likewise not linger.
    status, _, _, badpair = api("POST", "/api/pairs", {
        "page_a": p1, "ax": 10, "ay": 10, "page_b": p3,
        "bx": 10, "by": 10, "tolerance": 10 ** 12,
    })
    check("超大容差点对 409 且为出图失败",
          status == 409 and badpair.get("kind") == "render_error",
          str(badpair.get("error"))[:100])
    st = api("GET", "/api/state")[3]
    check("刷新后失败点对未残留（仍 1 条）", len(st["pairs"]) == 1)
    status, _, montage3 = montage_png()
    check("旧拼稿字节再次保持不变", hashlib.sha256(montage3).hexdigest() == old_hash)

    # Infeasible (constraint conflict) also rolls back with a reason.
    status, _, _, conflict = api("POST", "/api/pairs", {
        "page_a": p1, "ax": 100, "ay": 50, "page_b": p2,
        "bx": 20, "by": 50, "tolerance": 5,
    }, base_revision=rev_pin)
    check("冲突点对 409 infeasible 并提示",
          status == 409 and conflict.get("kind") == "infeasible"
          and bool(conflict.get("error")), str(conflict.get("error"))[:100])
    st = api("GET", "/api/state")[3]
    check("冲突点对回滚、p2 固定保留",
          len(st["pairs"]) == 1 and st["pins"].get(p2) == {"x": -125, "y": -95})

    # ---- Recovery / 修好重拼: delete pair + unpin -> pending; re-add ------
    print("\n[2b] 修复后重拼：删点对、取消固定后转待拼，重新标点固定后恢复")
    st = api("GET", "/api/state")[3]
    pair_id = st["pairs"][0]["id"]
    status, _, _, d = api("DELETE", f"/api/pairs/{pair_id}",
                          payload={"base_revision": st["revision"]})
    check("删除点对 200", status == 200 and d.get("accepted"), f"status={status}")
    st = api("GET", "/api/state")[3]
    check("删点对后 p2 因仍被固定而保留合成，p3 仍待拼",
          st["solution"]["pending"] == [p3] and p2 in st["pins"],
          f"pending={st['solution']['pending']}")

    status, _, _, u = api("DELETE", f"/api/pins/{p2}",
                          payload={"base_revision": st["revision"]})
    check("取消 p2 固定 200", status == 200 and u.get("accepted"), f"status={status}")
    st = api("GET", "/api/state")[3]
    check("取消固定且无点对后 p2,p3 均待拼",
          set(st["solution"]["pending"]) == {p2, p3},
          str(st["solution"]["pending"]))
    status, _, montage_only_a = montage_png()
    check("待拼状态下仍可下载首图拼稿", status == 200 and len(montage_only_a) > 0)

    status, _, _, re = api("POST", "/api/pairs", {
        "page_a": p1, "ax": 30, "ay": 30,
        "page_b": p2, "bx": 150, "by": 120, "tolerance": 5,
    }, base_revision=st["revision"])
    check("重新提交点对 200", status == 200, f"status={status}")
    r2 = re["state"]["solution"]["ranges"][p2]
    status, _, _, rp = api("POST", "/api/pins",
                           {"page_id": p2, "x": r2["dx_min"], "y": r2["dy_min"]},
                           base_revision=re["state"]["revision"])
    check("重新固定左上对齐 200", status == 200, f"status={status}")
    status, _, montage_re = montage_png()
    blue_n, size = blue_pixel_count(montage_re)
    check("重拼后第三张仍不进入、绿色回左上角",
          blue_n == 0 and Image.open(io.BytesIO(montage_re)).convert("RGBA")
          .getpixel((2, 2))[:3] == (40, 180, 70), f"blue={blue_n} size={size}")

    # ---- Scenario 3: download during re-stitch -----------------------------
    print("\n[3] 重拼期间另一路请求可下载上次成功 PNG（加大连环页拉长渲染）")
    # Add two large noisy sheets and chain them into the composition so the
    # render window is measurable.
    big1 = png_noise(3200, 2400)
    big2 = png_noise(3200, 2400)
    t0 = time.monotonic()
    status, up2 = multipart_upload([
        ("files", "big1-noise.png", big1),
        ("files", "big2-noise.png", big2),
    ])
    check("上传两张大噪点页 200", status == 200, f"status={status} upload={time.monotonic()-t0:.1f}s")
    b1, b2 = up2["state"]["pages"][-2]["id"], up2["state"]["pages"][-1]["id"]
    cur_rev = up2["state"]["revision"]
    status, _, _, q1 = api("POST", "/api/pairs", {
        "page_a": p2, "ax": 100, "ay": 100, "page_b": b1,
        "bx": 100, "by": 100, "tolerance": 2,
    }, base_revision=cur_rev)
    check("大连环点对 p2-b1 200", status == 200, str(q1.get("error"))[:120])
    cur_rev = q1["state"]["revision"]
    status, _, _, q2 = api("POST", "/api/pairs", {
        "page_a": b1, "ax": 100, "ay": 100, "page_b": b2,
        "bx": 100, "by": 100, "tolerance": 2,
    }, base_revision=cur_rev)
    check("大连环点对 b1-b2 200", status == 200, str(q2.get("error"))[:120])
    cur_rev = q2["state"]["revision"]
    status, _, old_big = montage_png()
    check("大项目上次拼稿可下载", status == 200 and len(old_big) > 10000,
          f"{len(old_big)} bytes")
    old_big_hash = hashlib.sha256(old_big).hexdigest()

    reads = []
    state_reads = []
    reads_lock = threading.Lock()
    stop_readers = threading.Event()

    def reader(rid):
        while not stop_readers.is_set():
            t = time.monotonic()
            st, hdrs, data = montage_png()
            dt = time.monotonic() - t
            with reads_lock:
                reads.append((rid, st, len(data), dt,
                              hashlib.sha256(data).hexdigest()))

    def state_reader():
        while not stop_readers.is_set():
            t = time.monotonic()
            st, _, data = http_request("GET", "/api/state")
            dt = time.monotonic() - t
            with reads_lock:
                state_reads.append((st, dt, len(data)))

    readers = [threading.Thread(target=reader, args=(i,), daemon=True)
               for i in range(4)]
    state_thread = threading.Thread(target=state_reader, daemon=True)
    for t in readers:
        t.start()
    state_thread.start()
    time.sleep(0.1)  # let readers get going

    # Pin the TOPMOST large chain page b2 at the upper end of its feasible
    # range instead of its lower bound: the lower-bound chain shifts as a
    # whole and the canvas origin follows it (pixel-identical output), while
    # pinning b2 high moves the last-painted noise layer inside the canvas
    # and grows the canvas -> a visibly different new PNG.
    # Chain geometry with p2 pinned at (-125,-95), t=2, equal marks:
    #   dx_b2 in [-129,-121], dy_b2 in [-99,-91]; use the upper bounds.
    t = time.monotonic()
    status, _, _, mut = api("POST", "/api/pins",
                            {"page_id": b2, "x": -121, "y": -91},
                            base_revision=cur_rev)
    render_dt = time.monotonic() - t
    check("重拼（固定大连环末页 b2）200", status == 200 and mut.get("accepted"),
          f"status={status} render+http={render_dt:.2f}s err={mut.get('error')}")
    stop_readers.set()
    for t in readers:
        t.join(timeout=10)
    state_thread.join(timeout=10)

    new_big = montage_png()[2]
    new_big_hash = hashlib.sha256(new_big).hexdigest()
    with reads_lock:
        total_reads = len(reads)
        bad_status = [r for r in reads if r[1] != 200]
        slow = [r for r in reads if r[3] > 10.0]
        old_served = [r for r in reads if r[4] == old_big_hash]
        new_served = [r for r in reads if r[4] == new_big_hash]
        other = [r for r in reads if r[4] not in (old_big_hash, new_big_hash)]
        max_state_dt = max((r[1] for r in state_reads), default=99)
    check("重拼期间并发下载全部 200 PNG", not bad_status,
          f"reads={total_reads} bad={len(bad_status)}")
    check("拼稿下载传输未超时（< 10s，16MB 级）", not slow,
          f"max_dt={max((r[3] for r in reads), default=0):.3f}s")
    check("重拼期间状态查询不被渲染阻塞（< 1s）", max_state_dt < 1.0,
          f"state_polls={len(state_reads)} max_dt={max_state_dt:.3f}s")
    check("重拼窗口内确实下载到上次成功 PNG", len(old_served) > 0,
          f"old_hits={len(old_served)} new_hits={len(new_served)} other={len(other)}")
    check("新图生成成功后下载稿已更新（字节与旧稿不同）",
          new_big_hash != old_big_hash,
          f"old={len(old_big)}B new={len(new_big)}B")

    # ---- Scenario 4: concurrent edits --------------------------------------
    print("\n[4] 两次编辑同时提交：冲突提示重试；成功改动不被旧结果覆盖")
    st = api("GET", "/api/state")[3]
    base = st["revision"]
    results = []
    rlock = threading.Lock()

    # Both edits target the still-disconnected third page, whose pin is
    # always feasible at any integer coordinate.
    def edit_pin_p3_a():
        s, _, _, r = api("POST", "/api/pins",
                         {"page_id": p3, "x": 0, "y": 0},
                         base_revision=base)
        with rlock:
            results.append(("p3-a", s, r))

    def edit_pin_p3_b():
        s, _, _, r = api("POST", "/api/pins",
                         {"page_id": p3, "x": 5, "y": 6},
                         base_revision=base)
        with rlock:
            results.append(("p3-b", s, r))

    ts = [threading.Thread(target=edit_pin_p3_a), threading.Thread(target=edit_pin_p3_b)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    accepted = [r for _, s, r in results if s == 200 and r.get("accepted")]
    conflicts = [r for _, s, r in results
                 if s == 409 and r.get("code") == "revision_conflict"]
    check("并发同版本编辑：恰好一个成功、一个冲突可重试",
          len(accepted) == 1 and len(conflicts) == 1,
          f"results={[(n, s, (r or {}).get('code'), (r or {}).get('accepted')) for n, s, r in results]}")
    winner_value = results[0][2] if results[0][1] == 200 else results[1][2]
    winner_pin = winner_value["state"]["pins"][p3]
    check("成功的改动已发布（页位与固定值一致）",
          winner_value["state"]["solution"]["translations"][p3]
          == {"dx": winner_pin["x"], "dy": winner_pin["y"]},
          f"winner_pin={winner_pin}")

    # Retry against the fresh revision with a new final coordinate.
    fresh = api("GET", "/api/state")[3]
    s, _, _, retry = api("POST", "/api/pins",
                         {"page_id": p3, "x": 2, "y": 2},
                         base_revision=fresh["revision"])
    check("冲突后用新版本重试可成功", s == 200 and retry.get("accepted"),
          f"status={s} err={retry.get('error')}")
    st = api("GET", "/api/state")[3]
    check("重试后固定页与页位一并更新",
          st["pins"].get(p3) == {"x": 2, "y": 2}
          and st["solution"]["translations"][p3] == {"dx": 2, "dy": 2},
          f"rev={st['revision']}")

    # Four concurrent edits WITHOUT base revision: server serializes all.
    rev0 = st["revision"]
    barre = threading.Barrier(4)

    def repin_p3(i):
        barre.wait()
        api("POST", "/api/pins", {"page_id": p3, "x": 10 + i, "y": 20 + i})

    ts = [threading.Thread(target=repin_p3, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    st = api("GET", "/api/state")[3]
    check("无版本并发 4 次固定全部串行提交（revision +4）",
          st["revision"] == rev0 + 4, f"rev={st['revision']} base={rev0}")
    expected_vals = [{"x": 10 + i, "y": 20 + i} for i in range(4)]
    check("最终固定值是某次成功提交且页位与之一致",
          st["pins"].get(p3) in expected_vals
          and st["solution"]["translations"][p3]["dx"] == st["pins"][p3]["x"]
          and st["solution"]["translations"][p3]["dy"] == st["pins"][p3]["y"],
          f"pin={st['pins'].get(p3)}")

    # ---- summary -----------------------------------------------------------
    print(f"\n== {len(PASSES)} passed, {len(FAILURES)} failed ==")
    if FAILURES:
        for name, detail in FAILURES:
            print(f"  FAILED: {name} -- {detail}")
        sys.exit(1)
    print("ALL LIVE CHECKS PASSED")


if __name__ == "__main__":
    main()
