"""Flask application: embroidery draft stitching page."""

from __future__ import annotations

import io

from flask import Flask, jsonify, request, send_file, send_from_directory

from .store import ProjectStore, StoreError


def create_app():
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 64 MB total
    store = ProjectStore()
    app.extensions["store"] = store

    def fail(message, status=400):
        return jsonify({"error": message}), status

    @app.errorhandler(StoreError)
    def handle_store_error(exc):
        return fail(str(exc))

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/state")
    def get_state():
        return jsonify(store.state())

    @app.post("/api/pages")
    def upload_pages():
        files = request.files.getlist("files")
        if not files:
            return fail("未收到文件，字段名须为 files")
        payload = []
        for f in files:
            payload.append((f.filename or "unnamed.png", f.read()))
        added = store.add_pages(payload)
        return jsonify({"added": added, "state": store.state()})

    @app.get("/api/pages/<page_id>/image")
    def page_image(page_id):
        data = store.page_image_bytes(page_id)
        return send_file(
            io.BytesIO(data),
            mimetype="image/png",
            download_name=f"{page_id}.png",
        )

    @app.post("/api/pairs")
    def add_pair():
        data = request.get_json(silent=True) or {}
        required = ("page_a", "ax", "ay", "page_b", "bx", "by", "tolerance")
        missing = [k for k in required if k not in data]
        if missing:
            return fail(f"缺少字段: {', '.join(missing)}")
        try:
            result = store.add_pair(
                data["page_a"],
                int(data["ax"]), int(data["ay"]),
                data["page_b"],
                int(data["bx"]), int(data["by"]),
                int(data["tolerance"]),
            )
        except (TypeError, ValueError) as exc:
            return fail(f"坐标和容差必须是整数: {exc}")
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.delete("/api/pairs/<pair_id>")
    def delete_pair(pair_id):
        return jsonify(store.delete_pair(pair_id))

    @app.post("/api/pins")
    def pin_page():
        data = request.get_json(silent=True) or {}
        for k in ("page_id", "x", "y"):
            if k not in data:
                return fail(f"缺少字段: {k}")
        try:
            result = store.pin_page(data["page_id"], int(data["x"]), int(data["y"]))
        except (TypeError, ValueError) as exc:
            return fail(f"固定坐标必须是整数: {exc}")
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.delete("/api/pins/<page_id>")
    def unpin_page(page_id):
        return jsonify(store.unpin_page(page_id))

    @app.get("/api/montage")
    def get_montage():
        png, bounds = store.montage()
        resp = send_file(
            io.BytesIO(png),
            mimetype="image/png",
            download_name="montage.png",
        )
        resp.headers["X-Montage-Bounds"] = ",".join(str(v) for v in bounds)
        return resp

    @app.post("/api/reset")
    def reset():
        store.reset()
        return jsonify({"ok": True, "state": store.state()})

    return app
