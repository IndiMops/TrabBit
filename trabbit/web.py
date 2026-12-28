"""Single-process home server with one serial maintenance worker."""
import hmac
import json
import logging
import os
import re
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime, timezone

from flask import Flask, Response, abort, jsonify, render_template, request
from waitress import serve

from . import stats
from .config import load_settings
from .db import Database
from .manager import Manager

log = logging.getLogger(__name__)
FLAGS = ("auto_add_new", "auto_update", "watchlist_auto_add",
         "watchlist_auto_update", "auto_remove_superseded", "dry_run",
         "readd_missing", "retention_scan_enabled")
TEXT = ("managed_tag", "ignore_tag", "legacy_managed_categories", "qbit_base_path")
INTEGERS = {"poll_minutes", "toloka_max_retries", "toloka_max_consecutive_429",
            "request_timeout", "retention_min_age_days", "retention_min_inactivity_days",
            "retention_max_leechers"}
RANGES = {"poll_minutes": (5, 10080), "torrent_limit_gb": (1, 1000000),
          "torrent_warning_gb": (0, 1000000), "min_seed_ratio": (0, 1000),
          "toloka_request_delay": (0, 600), "toloka_max_retries": (0, 20),
          "toloka_max_consecutive_429": (1, 50), "request_timeout": (1, 600),
          "retention_min_age_days": (0, 36500), "retention_min_inactivity_days": (0, 36500),
          "retention_candidate_max_ratio": (0.15, 1000), "retention_max_leechers": (0, 10000)}


QUEUE_FLAGS = {"queueing_enabled", "dont_count_slow_torrents"}
QUEUE_LIMITS = {"max_active_downloads", "max_active_torrents"}
QUEUE_SLOW = {"slow_torrent_dl_rate_threshold", "slow_torrent_inactive_timer"}


def queue_settings(client):
    prefs = client.app_preferences()
    return {key: prefs[key] for key in QUEUE_FLAGS | QUEUE_LIMITS | QUEUE_SLOW}


def validate_queue(data):
    if type(data.get("queueing_enabled")) is not bool:
        abort(400)
    if not data["queueing_enabled"]:
        if set(data) != {"queueing_enabled"}:
            abort(400)
        return
    if type(data.get("dont_count_slow_torrents")) is not bool:
        abort(400)
    numbers = QUEUE_LIMITS | (QUEUE_SLOW if data["dont_count_slow_torrents"] else set())
    if set(data) != QUEUE_FLAGS | numbers:
        abort(400)
    for key in numbers:
        minimum = 0 if key == "slow_torrent_dl_rate_threshold" else 1
        if type(data[key]) is not int or not minimum <= data[key] <= 999999:
            abort(400)
    if data["max_active_downloads"] > data["max_active_torrents"]:
        abort(400)


def public_settings(settings):
    values = {k: getattr(settings, k) for k in (*FLAGS, *RANGES, *TEXT)}
    values["qbit_base_path"] = str(settings.qbit_base_path)
    values["legacy_managed_categories"] = ", ".join(settings.legacy_managed_categories)
    return values


def validate(values):
    if not isinstance(values, dict) or set(values) != set(FLAGS).union(RANGES, TEXT):
        abort(400)
    for name in FLAGS:
        if type(values[name]) is not bool:
            abort(400)
    for name, (low, high) in RANGES.items():
        value = values[name]
        if type(value) not in (float, int) or not low <= value <= high:
            abort(400)
    if any(type(values[k]) is not int for k in INTEGERS):
        abort(400)
    for k in TEXT:
        if not isinstance(values[k], str) or len(values[k]) > 512 or not values[k].isprintable():
            abort(400)
        values[k] = values[k].strip()
    if any(not values[k] or "," in values[k] for k in ("managed_tag", "ignore_tag")):
        abort(400)
    path = Path(values["qbit_base_path"])
    if not path.is_absolute() or ".." in path.parts or values["managed_tag"] == values["ignore_tag"]:
        abort(400)
    if values["torrent_warning_gb"] > values["torrent_limit_gb"]:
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
            overrides = json.loads(db.get_meta("web_settings") or "{}")
        if "qbit_base_path" in overrides:
            overrides["qbit_base_path"] = Path(overrides["qbit_base_path"])
        if "legacy_managed_categories" in overrides:
            overrides["legacy_managed_categories"] = tuple(
                name.strip() for name in overrides["legacy_managed_categories"].split(",") if name.strip())
        return replace(self.base, **overrides)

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
        rows.append(dict(save_path=getattr(t, "save_path", ""), hash=key, topic=topic, name=t.name, state=t.state,
                         size=t.total_size, progress=t.progress, ratio=t.ratio,
                         seeds=t.num_seeds, leeches=t.num_leechs, up=t.upspeed,
                         down=t.dlspeed, uploaded=t.uploaded, old=old, note=note))
    annotate_errors(rows, manager.qbit.client)
    return rows


def annotate_errors(rows, client):
    errors = {}
    for row in rows:
        if row["state"] == "missingFiles":
            row["warning"] = "Файли відсутні. Перевір шлях і підключення диска."
        elif row["state"] == "error":
            row["warning"] = "Помилка qBittorrent. Перевір журнал, права на запис і вільне місце."
            errors.setdefault(row["name"], []).append(row)
    if not errors:
        return
    try:
        entries = client.log_main(normal=False, info=False, warning=True, critical=True)
        cutoff = datetime.now(timezone.utc).timestamp() - 3600
        for entry in reversed(entries):
            if entry["timestamp"] < cutoff:
                continue
            message = entry["message"]
            if not message.startswith('File error alert. Torrent: "'):
                continue
            name, sep, detail = message.split('Torrent: "', 1)[1].partition('". File: "')
            if not sep or name not in errors:
                continue
            reason = detail.partition('". Reason: "')[2].lower()
            cause = next((label for key, label in (
                ("permission denied", "бракує прав доступу"),
                ("no space left", "закінчилося місце"),
                ("read-only file system", "диск доступний лише для читання"),
                ("input/output error", "збій введення-виведення"),
                ("disk quota exceeded", "перевищено квоту диска"),
            ) if key in reason), "перевір шлях, права на запис і вільне місце")
            for row in errors.pop(name):
                row["warning"] = "Помилка доступу до файлу або запису на диск — " + cause
    except Exception:
        log.warning("Could not read qBittorrent file errors")


DEFAULT_QBIT_WEB_URL = "http://127.0.0.1:18080/"


def qbit_web_url():
    # The Docker API host is not a browser destination.
    url = os.getenv("QBIT_WEB_URL", "").strip()
    if not url:
        return DEFAULT_QBIT_WEB_URL
    try:
        parts = urlsplit(url)
        if (parts.scheme in {"http", "https"} and parts.hostname and
                parts.username is None and not parts.query and not parts.fragment and
                not re.search(r"[\\\s]", url) and parts.port != 0):
            return url
    except ValueError:
        pass
    log.warning("Invalid QBIT_WEB_URL, using local SSH tunnel")
    return DEFAULT_QBIT_WEB_URL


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
        url = qbit_web_url()
        return render_template("index.html", qbit_url=url, ssh_hint=url == DEFAULT_QBIT_WEB_URL)

    @app.get("/api")
    def status():
        settings = service.settings()
        values = public_settings(settings)
        with closing(Manager(settings)) as manager:
            traffic = stats.history(manager.db)
            decisions = [dict(row) for row in manager.db.conn.execute("""
                SELECT topic_id AS topic, title, size_bytes AS size, status, last_seen AS seen, 'RSS' AS source
                FROM rss_items WHERE topic_id IS NOT NULL
                UNION ALL
                SELECT topic_id, title, last_size_bytes, last_status, last_checked, 'Спостереження'
                FROM watchlist WHERE enabled=1 AND last_checked IS NOT NULL
                UNION ALL
                SELECT topic_id, title, size_bytes, status, last_seen_at, 'Оновлення'
                FROM managed_torrents WHERE source='managed-update'
                  AND status IN ('dry_run_would_add','storage_limit','qbit_add_error')
                ORDER BY seen DESC LIMIT 200
            """)]
            watches = [dict(topic=r["topic_id"], title=r["title"], status=r["last_status"])
                       for r in manager.db.list_watch(enabled_only=True)]
            try:
                manager.qbit.login()
                rows = snapshot(manager)
            except Exception:
                log.exception("qBittorrent")
                rows = None
            queue = None
            if rows is not None:
                try:
                    queue = queue_settings(manager.qbit.client)
                except Exception:
                    log.warning("Could not read qBittorrent queue settings")
        return jsonify(queue=queue, decisions=decisions, traffic=traffic, peers=service.peers, demo=service.demo,
                       toloka=settings.toloka_base_url, rows=rows, watches=watches, settings=values, dry=settings.dry_run,
                       status=service.status, busy=service.lock.locked(), finished=service.finished)

    @app.post("/api/<action>")
    def change(action):
        lock = service.controls if action in {"stop", "start", "settings", "queue"} else service.lock
        if not lock.acquire(blocking=False):
            abort(409)
        try:
            data = request.get_json()
            if not isinstance(data, dict):
                abort(400)
            settings = service.settings()
            if action == "settings":
                validate(data)
                if settings.dry_run and not data["dry_run"] and request.headers.get("X-Confirm-Live") != "yes":
                    abort(403)
                with closing(Database(settings.db_path)) as db:
                    previous = json.loads(db.get_meta("web_settings") or "{}")
                    # Preserve environment defaults until explicitly edited.
                    for key, value in public_settings(settings).items():
                        if data[key] != value:
                            previous[key] = data[key]
                    db.set_meta("web_settings", json.dumps(previous))
                service.reschedule.set()
                service.wake.set()
            elif action == "queue":
                if settings.dry_run:
                    abort(403)
                validate_queue(data)
                with closing(Manager(settings)) as manager:
                    try:
                        manager.qbit.login()
                        manager.qbit.client.app_set_preferences(prefs=data)
                        actual = queue_settings(manager.qbit.client)
                    except Exception:
                        abort(502)
                    if any(actual[key] != value for key, value in data.items()):
                        abort(502)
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
