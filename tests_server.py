import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from trabbit.config import load_settings
from trabbit.manager import Manager
from trabbit.models import TorrentMeta
from trabbit.web import Service, create_app

OLD, NEW = "a"*40, "b"*40


def torrent(key):
    return NS(hash=key, name="Season", progress=1, state="stalledUP", ratio=8,
              num_leechs=5, num_seeds=3, upspeed=0, dlspeed=0,
              total_size=123, uploaded=984, tags="trabbit")


class Revisions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = replace(load_settings("missing.env"), db_path=Path(directory.name)/"test.db",
                                qbit_base_path=Path("/downloads"), auto_add_new=True, auto_update=True, watchlist_auto_update=True, dry_run=False,
                                rss_url="mock", auto_remove_superseded=True)
        self.m = m = Manager(self.settings)
        self.addCleanup(m.close)
        m.qbit = q = Mock()
        q.get_tags.return_value = {"trabbit"}
        self.live = {OLD:torrent(OLD)}
        q.managed_torrents.side_effect = lambda *args: list(self.live.values())
        q.get_torrents_by_hash.side_effect = self.live.copy
        q.managed_size.return_value = 123
        def add(meta, *args, **kw):
            self.live[meta.info_hash] = torrent(meta.info_hash)
            return True
        q.add_torrent.side_effect = add
        m.toloka.fetch_rss = Mock(return_value=NS(entries=[dict(link="https://toloka.to/t12")]))
        self.meta = TorrentMeta("12", "", "Season", "", "Season", b"", 123, "fp", OLD)
        m.toloka.fetch_meta = Mock(return_value=self.meta)
        m.process_rss()
        self.meta.info_hash = NEW
        q.reset_mock()

    def test_all_sources(self):
        for source in ("rss", "watch", "managed"):
            with self.subTest(source=source):
                self.live[NEW] = torrent(NEW)
                self.m.qbit.reset_mock()
                self.m.db.mark_topic_superseded("12", OLD)
                if source == "watch":
                    self.m.db.add_watch("12", "show", "")
                    self.m.process_watchlist(set())
                elif source == "rss":
                    self.m.process_rss()
                else:
                    self.m.process_managed_updates(set())
                self.assertEqual(self.m.db.get_managed(OLD)["status"], "superseded")
                self.m.cleanup_revisions()
                self.m.qbit.delete_torrent.assert_called_once_with(OLD, delete_files=False)
                self.meta.info_hash = OLD
                self.m.process_managed_updates(set())
                self.meta.info_hash = NEW

    def test_full_cycle(self):
        self.m.run_cycle()
        self.m.qbit.delete_torrent.assert_called_once_with(OLD, delete_files=False)
        self.assertEqual(self.m.db.get_managed(OLD)["status"], "deleted")

    def test_guards(self):
        self.m.process_managed_updates(set())
        for key, field, value in [(NEW,"progress",.99),(NEW,"state","missingFiles"),
                                   (OLD,"ratio",.1),(OLD,"upspeed",500),(OLD,"progress",.2)]:
            obj = self.live[key]
            with patch.object(obj, field, value):
                self.m.cleanup_revisions()
        self.m.settings = replace(self.settings, auto_remove_superseded=False)
        self.m.cleanup_revisions()
        self.m.settings = self.settings
        del self.live[NEW]
        self.m.cleanup_revisions()
        self.m.qbit.delete_torrent.assert_not_called()

    def test_retry(self):
        self.m.settings = replace(self.settings, torrent_limit_gb=0)
        self.m.process_managed_updates(set())
        self.assertEqual(self.m.db.get_managed(NEW)["status"], "storage_limit")
        self.m.settings = self.settings
        add = self.m.qbit.add_torrent.side_effect
        self.m.qbit.add_torrent.side_effect = lambda *a, **kw: False
        self.m.process_managed_updates(set())
        self.assertEqual(self.m.db.get_managed(OLD)["status"], "present")
        self.m.qbit.add_torrent.side_effect = add
        self.m.process_managed_updates(set())
        self.assertEqual(self.m.db.get_managed(OLD)["status"], "superseded")

    def test_dry_run(self):
        self.live[NEW] = torrent(NEW)
        self.m.settings = replace(self.settings, dry_run=True)
        self.m.run_cycle()
        self.m.qbit.apply_metadata.assert_not_called()
        self.m.qbit.delete_torrent.assert_not_called()
        self.assertEqual(self.m.db.get_managed(OLD)["status"], "superseded")

    def test_pending_first_download_respects_auto_add(self):
        self.m.settings = replace(self.settings, torrent_limit_gb=0)
        self.meta.topic_id = "13"
        self.m.process_rss()
        self.m.settings = replace(self.settings, auto_add_new=False)
        self.m.process_managed_updates({"12"})
        self.m.qbit.add_torrent.assert_not_called()

    def test_unchanged_info_hash(self):
        self.meta.info_hash = OLD
        self.meta.fingerprint = "metadata-only"
        self.m.run_cycle()
        self.m.qbit.add_torrent.assert_not_called()
        self.m.qbit.delete_torrent.assert_not_called()

    def test_no_confirmation_in_current_cycle(self):
        self.m.process_managed_updates(set())
        self.m.toloka.fetch_meta.return_value = None
        self.m.run_cycle()
        self.m.qbit.delete_torrent.assert_not_called()

    def test_empty_dry_dashboard(self):
        self.live.clear()
        self.m.settings = replace(self.settings, dry_run=True, auto_add_new=False)
        self.meta.topic_id = "42"
        self.m.toloka.fetch_rss.return_value.entries = [dict(link="https://toloka.to/t42")]
        self.m.process_rss()
        service = Service(self.m.settings)
        client = create_app(service, "test-password").test_client()
        headers = {"X-TrabBit": "1"}
        auth = dict(auth=("admin", "test-password"), headers=headers)
        with patch("trabbit.manager.QBitClient", return_value=self.m.qbit):
            data = client.get("/api", **auth).get_json()
            self.assertEqual(data["rows"], [])
            self.assertTrue(data["dry"])
            self.assertIn("new_topic", [r["status"] for r in data["decisions"]])
            values = data["settings"]
            html = client.get("/", **auth).get_data(as_text=True)
            for key in values:
                self.assertIn(f'name="{key}"', html)
            self.assertFalse({"rss_url","qbit_password","toloka_password","qbit_host"} & values.keys())
            values.update(auto_add_new=True, legacy_managed_categories="A, B")
            self.assertEqual(client.post("/api/settings", json=values, **auth).status_code, 200)
            self.m.settings = Service(self.settings).settings()
            self.assertEqual(self.m.settings.legacy_managed_categories, ("A","B"))
            self.m.settings = service.settings()
            self.m.qbit.add_torrent.side_effect = None
            self.m.process_rss()
            data = client.get("/api", **auth).get_json()
            self.assertIn("dry_run_would_add", [r["status"] for r in data["decisions"]])
            self.assertTrue(self.m.qbit.add_torrent.call_args.kwargs["dry_run"])
            values["dry_run"] = False
            self.assertEqual(client.post("/api/settings", json=values, **auth).status_code, 403)
            headers["X-Confirm-Live"] = "yes"
            self.assertEqual(client.post("/api/settings", json=values, **auth).status_code, 200)
            self.assertFalse(Service(service.base).settings().dry_run)
            values.update(dry_run=True, request_timeout=0)
            self.assertEqual(client.post("/api/settings", json=values, **auth).status_code, 400)
            values["request_timeout"] = 30
            self.assertEqual(client.post("/api/settings", json=values, **auth).status_code, 200)
            self.assertTrue(service.settings().dry_run)

    def test_browser_link(self):
        client = create_app(Service(self.settings), "test-password").test_client()
        for url, expected in [("", "http://127.0.0.1:18080/"),
                              ("https://example.org/qbit/", "https://example.org/qbit/"),
                              ("javascript:alert(1)", "http://127.0.0.1:18080/"),
                              ("https://admin:secret@example.org", "http://127.0.0.1:18080/")]:
            with patch.dict("os.environ", QBIT_WEB_URL=url):
                html = client.get("/", auth=("admin","test-password")).get_data(as_text=True)
                self.assertIn(f'href="{expected}" target="_blank" rel="noopener noreferrer"', html)
                self.assertNotIn("admin:secret", html)

    def test_queue(self):
        service = Service(self.settings)
        client = create_app(service, "test-password").test_client()
        auth = dict(auth=("admin", "test-password"), headers={"X-TrabBit": "1"})
        prefs = dict(queueing_enabled=True, max_active_downloads=5, max_active_torrents=15,
                     dont_count_slow_torrents=True, slow_torrent_dl_rate_threshold=10,
                     slow_torrent_inactive_timer=60)
        api = self.m.qbit.client
        api.app_preferences.return_value = dict(prefs, secret="hidden")
        api.app_set_preferences.side_effect = lambda prefs: api.app_preferences.return_value.update(prefs)
        def send(data):
            return client.post("/api/queue", json=data, **auth).status_code
        with patch("trabbit.manager.QBitClient", return_value=self.m.qbit):
            self.assertEqual(client.get("/api", **auth).get_json()["queue"], prefs)
            for invalid in [dict(max_active_downloads=x) for x in (0, True, 16, 2.5)] + [dict(save_path="/")]:
                self.assertEqual(send(dict(prefs, **invalid)), 400)
            api.app_set_preferences.assert_not_called()
            self.assertEqual(send(dict(queueing_enabled=False)), 200)
            api.app_set_preferences.assert_called_once_with(prefs={"queueing_enabled": False})
            self.assertEqual(send(dict(prefs, max_active_downloads=9)), 200)
            self.assertEqual(api.app_preferences.return_value["max_active_downloads"], 9)
            service.base = replace(self.settings, dry_run=True)
            self.assertEqual(send(prefs), 403)

    def test_dashboard(self):
        service = Service(self.settings)
        client = create_app(service, "test-password").test_client()
        auth = dict(auth=("admin","test-password"))
        self.assertEqual(client.get("/").status_code, 401)
        self.assertEqual(client.get("/", **auth).status_code, 200)
        with client.get("/static/app.js", **auth) as response:
            self.assertEqual(response.status_code, 200)
        self.assertEqual(client.post("/api/run", json={}, **auth).status_code, 403)
        auth["headers"] = {"X-TrabBit":"1"}
        with patch("trabbit.manager.QBitClient", return_value=self.m.qbit):
            self.live[OLD].save_path = "/downloads/Toloka"
            data = client.get("/api", **auth).get_json()
            self.assertEqual(data["rows"][0]["save_path"], "/downloads/Toloka")
            self.assertEqual(data["rows"][0]["leeches"], 5)
            settings = data["settings"]
            settings["poll_minutes"] = 45
            self.assertEqual(client.post("/api/settings", json=settings, **auth).status_code, 200)
            self.assertEqual(service.settings().poll_minutes, 45)
            settings["qbit_host"] = "other"
            self.assertEqual(client.post("/api/settings", json=settings, **auth).status_code, 400)
            self.assertEqual(client.post("/api/remove", json={"hash":NEW}, **auth).status_code, 404)
            self.assertEqual(client.post("/api/stop", json={"hash":OLD}, **auth).status_code, 200)
            self.m.qbit.client.torrents_stop.assert_called_once_with(torrent_hashes=OLD)
            service.base = replace(self.settings, dry_run=True)
            self.assertEqual(client.post("/api/remove", json={"hash":OLD}, **auth).status_code, 403)
            self.m.qbit.delete_torrent.assert_not_called()



class DashboardStats(unittest.TestCase):
    def test_peer_rankings(self):
        from trabbit.stats import connections
        import json
        client = Mock()
        details = {f"192.0.2.{i}":dict(progress=i/100,up_speed=i,uploaded=30-i)
                   for i in range(1, 25)}
        details["seed"] = dict(progress=1,up_speed=100,uploaded=1000)
        client.sync_torrent_peers.side_effect = [{"peers":details}, RuntimeError()]
        result = connections(client,{OLD:torrent(OLD), NEW:torrent(NEW)})
        self.assertEqual(result["active"],24)
        self.assertEqual(result["failed"],1)
        self.assertNotIn("192.0.2.",json.dumps(result))
        self.assertEqual(max(p["up"] for p in result["rows"]),24)
        self.assertEqual(max(p["uploaded"] for p in result["rows"]),29)
        self.assertEqual(len(result["rows"]),20)

    def test_traffic(self):
        from trabbit.stats import record, history
        from trabbit.db import Database
        import time
        db=Database(Path(":memory:"))
        self.addCleanup(db.close)
        now=int(time.time()//60)
        t=torrent(OLD)
        t.upspeed=300
        t.dlspeed=200
        for minute in (now-1440,now-1439,now,now):
            record(db,{OLD:t,NEW:torrent(NEW)},minute)
        self.assertEqual(history(db),[(now-1439,300,200,10),(now,300,200,10)])
        self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0],2)


class DiskWarnings(unittest.TestCase):
    def test_only_current_errors_with_recent_logs(self):
        from time import time
        from trabbit.web import annotate_errors
        client = Mock()
        rows = [dict(name=name, state=state) for name, state in
                [('A', 'error'), ('B', 'error'), ('C', 'downloading'), ('D', 'missingFiles')]]
        client.log_main.return_value = [
            dict(timestamp=time() - age,
                 message=f'File error alert. Torrent: "{name}". File: "/private". Reason: "Permission denied"')
            for name, age in [('A', 0), ('B', 7200), ('C', 0)]]
        annotate_errors(rows, client)
        self.assertIn('прав доступу', rows[0]['warning'])
        self.assertNotIn('private', rows[0]['warning'])
        self.assertNotIn('прав доступу', rows[1]['warning'])
        self.assertNotIn('warning', rows[2])
        self.assertIn('відсутні', rows[3]['warning'])

    def test_log_failure_and_recovery(self):
        from trabbit.web import annotate_errors
        client = Mock()
        client.log_main.side_effect = RuntimeError()
        rows = [dict(name='A', state='error')]
        annotate_errors(rows, client)
        self.assertIn('журнал', rows[0]['warning'])
        annotate_errors([dict(name='A', state='queuedDL')], client)
        client.log_main.assert_called_once()
