"""Minute samples for the dashboard. Only aggregate measurements go to disk."""
import hmac
import logging
import os
import time
from contextlib import closing

from .manager import Manager

log = logging.getLogger(__name__)
_salt = os.urandom(32)


def record(db, live, minute):
    def total(field):
        return sum(max(0, getattr(t, field, 0)) for t in live.values())

    with db.conn:
        db.conn.execute("INSERT OR REPLACE INTO traffic VALUES (?, ?, ?, ?)",
                        (minute, total("upspeed"), total("dlspeed"), total("num_leechs")))
        db.conn.execute("DELETE FROM traffic WHERE minute <= ?", (minute - 1440,))


def history(db):
    return [tuple(row) for row in db.conn.execute(
        "SELECT minute,up,down,leeches FROM traffic WHERE minute > ? ORDER BY minute",
        (int(time.time() // 60) - 1440,))]


def connections(client, live):
    peers = []
    failed = 0
    for key, torrent in live.items():
        if torrent.num_leechs <= 0:
            continue
        try:
            result = client.sync_torrent_peers(torrent_hash=key, rid=0)
            for endpoint, peer in result["peers"].items():
                progress = peer.get("progress")
                if not isinstance(progress, (int, float)) or not 0 <= progress < 1:
                    continue
                alias = hmac.new(_salt, f"{key}/{endpoint}".encode(), "sha256").hexdigest()[:6]
                peers.append(dict(alias=alias, hash=key, progress=progress,
                                  up=max(0, peer.get("up_speed") or 0),
                                  uploaded=max(0, peer.get("uploaded") or 0)))
        except Exception:
            failed += 1
    # Keep both leaders by rate and leaders by volume, even in large swarms.
    top = {}
    for metric in ("up", "uploaded"):
        for peer in sorted(peers, key=lambda p: p[metric], reverse=True)[:10]:
            top[peer["alias"]] = peer
    return dict(rows=list(top.values()), failed=failed, active=sum(p["up"] > 0 for p in peers),
                timestamp=int(time.time()))


def collect(service):
    while True:
        start = time.monotonic()
        try:
            with closing(Manager(service.settings())) as manager:
                manager.qbit.login()
                live = manager.managed_snapshot()
                record(manager.db, live, int(time.time() // 60))
                service.peers = connections(manager.qbit.client, live)
        except Exception:
            service.peers = None
            log.warning("Не вдалося отримати статистику qBittorrent")
        time.sleep(max(1, 60 - (time.monotonic() - start)))
