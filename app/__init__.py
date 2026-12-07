"""Flask application: embroidery draft stitching page."""

from __future__ import annotations

import io
import logging

from flask import Flask, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

from .store import StoreError, ProjectStore

log = logging.getLogger("embroidery")


def create_app():
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 64 MB total
    store = ProjectStore()
    app.extensions["store"] = store

    def fail(message, status=400):
        return jsonify({"error": message}), status

    @app.errorhandler(StoreError)
    def handle_store_error(exc):
        return fail(str(exc), 400)

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc):
        # Keep API errors JSON instead of the default HTML error page so the
        # frontend can always show the reason (and refresh after a crash).
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.description or exc.name}), exc.code
        return exc

    @app.errorhandler(Exception)
    def handle_unexpected(exc):  # pragma: no cover - defence in depth
        log.exception("unhandled error")
        return jsonify({"error": f"服务器内部错误：{exc}"}), 500

    @app.after_request
    def no_cache_api(resp):
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/favicon.ico")
    def favicon():
        # No favicon asset; answer 204 so the browser does not log a 404.
        return ("", 204)

    @app.get("/api/state")
    def get_state():
        resp = jsonify(store.state())
        resp.headers["X-Project-Revision"] = str(store.current_revision())
        return resp

    @app.post("/api/pages")
    def upload_pages():
        files = request.files.getlist("files")
        if not files:
            return fail("未收到文件，字段名须为 files")
        payload = []
        for f in files:
            payload.append((f.filename or "unnamed.png", f.read()))
        added = store.add_pages(payload)
        return jsonify({
            "added": added,
            "state": store.state(),
            "warning": store.last_upload_warning,
        })

    @app.get("/api/pages/<page_id>/image")
    def page_image(page_id):
        data = store.page_image_bytes(page_id)
        return send_file(
            io.BytesIO(data),
            mimetype="image/png",
            download_name=f"{page_id}.png",
        )

    def _base_revision(data):
        raw = data.get("base_revision", request.headers.get("X-Base-Revision"))
        if raw is None or raw == "":
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise StoreError("base_revision 必须是整数")

    @app.post("/api/pairs")
    def add_pair():
        data = request.get_json(silent=True) or {}
        required = ("page_a", "ax", "ay", "page_b", "bx", "by", "tolerance")
        missing = [k for k in required if k not in data]
        if missing:
            return fail(f"缺少字段: {', '.join(missing)}")
        try:
            base_rev = _base_revision(data)
            result = store.add_pair(
                data["page_a"],
                int(data["ax"]), int(data["ay"]),
                data["page_b"],
                int(data["bx"]), int(data["by"]),
                int(data["tolerance"]),
                base_revision=base_rev,
            )
        except (TypeError, ValueError) as exc:
            return fail(f"坐标和容差必须是整数: {exc}")
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.delete("/api/pairs/<pair_id>")
    def delete_pair(pair_id):
        data = request.get_json(silent=True) or {}
        try:
            base_rev = _base_revision(data) if data else None
        except StoreError as exc:
            return fail(str(exc))
        result = store.delete_pair(pair_id, base_revision=base_rev)
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.post("/api/pins")
    def pin_page():
        data = request.get_json(silent=True) or {}
        for k in ("page_id", "x", "y"):
            if k not in data:
                return fail(f"缺少字段: {k}")
        try:
            base_rev = _base_revision(data)
            result = store.pin_page(
                data["page_id"], int(data["x"]), int(data["y"]),
                base_revision=base_rev,
            )
        except (TypeError, ValueError) as exc:
            return fail(f"固定坐标必须是整数: {exc}")
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.delete("/api/pins/<page_id>")
    def unpin_page(page_id):
        data = request.get_json(silent=True) or {}
        try:
            base_rev = _base_revision(data) if data else None
        except StoreError as exc:
            return fail(str(exc))
        result = store.unpin_page(page_id, base_revision=base_rev)
        return jsonify(result), (200 if result["accepted"] else 409)

    @app.get("/api/montage")
    def get_montage():
        png, bounds = store.montage()
        resp = send_file(
            io.BytesIO(png),
            mimetype="image/png",
            download_name="montage.png",
        )
        resp.headers["X-Montage-Bounds"] = ",".join(str(v) for v in bounds)
        resp.headers["X-Project-Revision"] = str(store.current_revision())
        return resp

    @app.post("/api/reset")
    def reset():
        state = store.reset()
        return jsonify({"ok": True, "state": state})

    return app
