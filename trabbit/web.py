"""Single-process home server with one serial maintenance worker."""
import hmac
import json
import logging
import os
import re
import threading
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone

from flask import Flask, Response, abort, jsonify, render_template, request
from waitress import serve

from . import stats
from .config import load_settings
from .db import Database
from .manager import Manager

log = logging.getLogger(__name__)
FLAGS = ("auto_add_new", "auto_update", "watchlist_auto_add",
         "watchlist_auto_update", "auto_remove_superseded")
RANGES = {"poll_minutes": (5, 10080), "torrent_limit_gb": (1, 1000000),
          "torrent_warning_gb": (0, 1000000), "min_seed_ratio": (0, 1000)}


def validate(values):
    if not isinstance(values, dict) or set(values) != set(FLAGS).union(RANGES):
        abort(400)
    for name in FLAGS:
        if type(values[name]) is not bool:
            abort(400)
    for name, (low, high) in RANGES.items():
        value = values[name]
        if type(value) not in (float, int) or not low <= value <= high:
            abort(400)
    if type(values["poll_minutes"]) is not int or values["torrent_warning_gb"] > values["torrent_limit_gb"]:
        abort(400)


class Service:
    def __init__(self, base):
        self.base = base
        self.lock = threading.Lock()
        self.controls = threading.Lock()
        self.wake = threading.Event()
        self.reschedule = threading.Event()
        self.status = "Очікування"
        self.finished = None
        self.peers = None
        self.demo = False

    def settings(self):
        with closing(Database(self.base.db_path)) as db:
            return replace(self.base, **json.loads(db.get_meta("web_settings") or "{}"))

    def run(self):
        while True:
            minutes = self.base.poll_minutes
            try:
                with self.lock:
                    settings = self.settings()
                    minutes = settings.poll_minutes
                    self.status = "Перевіряю Toloka…"
                    with closing(Manager(settings)) as manager:
                        manager.login()
                        result = manager.run_cycle()
                        self.status = f"Цикл завершено · тем у RSS {len(result.processed_topics)}"
            except Exception:
                self.status = "Помилка циклу · перевірте журнал"
                log.exception("Помилка циклу")
            self.finished = datetime.now(timezone.utc).isoformat()
            while self.wake.wait(minutes * 60):
                self.wake.clear()
                if not self.reschedule.is_set():
                    break
                self.reschedule.clear()
                minutes = self.settings().poll_minutes


def snapshot(manager):
    live = manager.managed_snapshot()
    db = {row["info_hash"]: row for row in manager.db.all_managed()}
    current = {r["topic_id"]: key for key, r in db.items()
               if r["status"] in {"added", "present"} and key in live}
    rows = []
    for key, t in live.items():
        row = db.get(key)
        topic = row["topic_id"] if row else None
        old = bool(row and row["status"] == "superseded")
        note = ""
        if old:
            note = manager.revision_blocker(t, live.get(current.get(topic))) or "Готова до зняття"
        rows.append(dict(hash=key, topic=topic, name=t.name, state=t.state,
                         size=t.total_size, progress=t.progress, ratio=t.ratio,
                         seeds=t.num_seeds, leeches=t.num_leechs, up=t.upspeed,
                         down=t.dlspeed, uploaded=t.uploaded, old=old, note=note))
    return rows


def create_app(service, password):
    if len(password.strip()) < 12:
        raise ValueError("Вкажіть WEB_PASSWORD довжиною щонайменше 12 символів")
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 8192

    @app.before_request
    def auth():
        user = request.authorization
        if not (user and user.type == "basic" and user.username == "admin" and
                hmac.compare_digest((user.password or "").encode(), password.encode())):
            return Response(status=401, headers={"WWW-Authenticate": 'Basic realm="TrabBit", charset="UTF-8"'})
        if request.method == "POST" and request.headers.get("X-TrabBit") != "1":
            abort(403)

    @app.after_request
    def secure(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.get("/")
    def home():
        return render_template("index.html")

    @app.get("/api")
    def status():
        settings = service.settings()
        values = {k: getattr(settings, k) for k in (*FLAGS, *RANGES)}
        with closing(Manager(settings)) as manager:
            traffic = stats.history(manager.db)
            watches = [dict(topic=r["topic_id"], title=r["title"], status=r["last_status"])
                       for r in manager.db.list_watch(enabled_only=True)]
            try:
                manager.qbit.login()
                rows = snapshot(manager)
            except Exception:
                log.exception("qBittorrent")
                rows = None
        return jsonify(traffic=traffic, peers=service.peers, demo=service.demo,
                       toloka=settings.toloka_base_url, rows=rows, watches=watches, settings=values, dry=settings.dry_run,
                       status=service.status, busy=service.lock.locked(), finished=service.finished)

    @app.post("/api/<action>")
    def change(action):
        lock = service.controls if action in {"stop", "start", "settings"} else service.lock
        if not lock.acquire(blocking=False):
            abort(409)
        try:
            data = request.get_json()
            if not isinstance(data, dict):
                abort(400)
            settings = service.settings()
            if action == "settings":
                validate(data)
                with closing(Database(settings.db_path)) as db:
                    db.set_meta("web_settings", json.dumps(data))
                service.reschedule.set()
                service.wake.set()
            elif action == "run":
                service.reschedule.clear()
                service.wake.set()
            elif action in {"watch", "unwatch"}:
                topic = str(data.get("topic", "")).strip().removeprefix("t")
                if not re.fullmatch("[0-9]{1,12}", topic):
                    abort(400)
                with closing(Database(settings.db_path)) as db:
                    if action == "watch":
                        db.add_watch(topic, f"t{topic}", f"{settings.toloka_base_url}/t{topic}",
                                     priority="normal", auto_add=False, auto_update=False,
                                     interval_minutes=settings.poll_minutes)
                    else:
                        db.remove_watch(topic)
            elif action in {"stop", "start", "remove"}:
                if settings.dry_run:
                    abort(403)
                key = data.get("hash")
                if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", key):
                    abort(400)
                with closing(Manager(settings)) as manager:
                    manager.qbit.login()
                    if key not in manager.managed_snapshot():
                        abort(404)
                    if action == "remove":
                        manager.qbit.delete_torrent(key, delete_files=False)
                        manager.db.mark_managed_deleted(key)
                    elif action == "stop":
                        manager.qbit.client.torrents_stop(torrent_hashes=key)
                    else:
                        manager.qbit.client.torrents_start(torrent_hashes=key)
            else:
                abort(404)
            return jsonify(ok=True)
        finally:
            lock.release()

    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    worker = Service(load_settings())
    application = create_app(worker, os.getenv("WEB_PASSWORD", ""))
    worker.settings()
    threading.Thread(target=stats.collect, args=(worker,), daemon=True).start()
    threading.Thread(target=worker.run, daemon=True).start()
    serve(application, host=os.getenv("WEB_HOST", "127.0.0.1"), port=8787, max_request_body_size=8192)
