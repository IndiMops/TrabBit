from __future__ import annotations

import logging
import json
from dataclasses import dataclass
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Settings
from .db import Database
from .models import Decision, ManagedTorrent, RetentionCandidate, TorrentMeta
from .qbit import QBitClient
from .rules import RulesEngine
from .toloka import TolokaClient, TolokaRateLimitError
from .utils import human_size, now_iso

log = logging.getLogger("TolokaSeedManager.manager")


@dataclass(frozen=True)
class CycleResult:
    processed_topics: set[str]
    updated_topics: int
    retention_candidates: list[RetentionCandidate]
    used_bytes: int


class Manager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.confirmed: dict[str, str] = {}
        self.db = Database(settings.db_path)
        self.rules = RulesEngine(settings.rules_path)
        self.qbit = QBitClient(
            settings.qbit_host,
            settings.qbit_username,
            settings.qbit_password,
        )
        self.toloka = TolokaClient(
            settings.toloka_base_url,
            settings.toloka_login_url,
            settings.toloka_username,
            settings.toloka_password,
            settings.toloka_request_delay,
            settings.toloka_max_retries,
            settings.request_timeout,
            settings.debug_dir,
            settings.debug_save_html,
        )

    def close(self) -> None:
        self.qbit.logout()
        self.db.close()

    def login_qbit(self) -> None:
        self.qbit.login()
        if self.settings.dry_run:
            return
        # qBittorrent requires a category to exist before setCategory can be used.
        # Create every category declared in the rules up front, including categories
        # that may only be encountered for already-existing torrents.
        for category in self.rules.categories():
            self.qbit.ensure_category(
                category,
                self.rules.category_path(category, self.settings.qbit_base_path),
            )

    def login(self) -> None:
        self.login_qbit()
        self.toloka.login()

    def ensure_meta_targets(self, meta: TorrentMeta) -> None:
        save_dir = self.rules.category_path(
            meta.category,
            self.settings.qbit_base_path,
        )
        self.qbit.ensure_category(meta.category, save_dir)
        self.qbit.ensure_tags([self.settings.managed_tag, *meta.tags])

    def classify(self, meta: TorrentMeta) -> None:
        meta.category, meta.tags = self.rules.classify(
            title=meta.topic_title,
            torrent_name=meta.torrent_name,
            creator=meta.creator,
            subject=meta.subject,
            watched=meta.watched,
            priority=meta.priority,
            topic_details=meta.topic_details,
        )

    def current_managed_size(self) -> int:
        return self.qbit.managed_size(
            self.settings.managed_tag,
            self.settings.qbit_base_path,
            self.settings.ignore_tag,
            self.settings.legacy_managed_categories,
        )

    def _decision_for_rss(self, meta: TorrentMeta, qbit_by_hash: dict[str, object]) -> Decision:
        row = self.db.get_rss_item(f"topic:{meta.topic_id}")
        managed = self.db.get_managed(meta.info_hash)
        present = meta.info_hash.lower() in qbit_by_hash

        if present:
            return Decision("sync", "already_in_qbit", meta.category, meta.tags)

        if managed and managed["status"] == "deleted" and not self.settings.readd_missing:
            return Decision("skip", "deleted", meta.category, meta.tags)
        if any(r["qbit_present"] and r["status"] != "superseded" and r["info_hash"] != meta.info_hash
               for r in self.db.get_managed_for_topic(meta.topic_id)):
            return Decision("add_update" if self.settings.auto_update else "skip_update",
                            "updated_topic", meta.category, meta.tags)

        if row is None:
            return Decision(
                "add" if self.settings.auto_add_new else "skip",
                "new_topic",
                meta.category,
                meta.tags,
            )

        old_hash = (row["info_hash"] or "").lower()
        if old_hash == meta.info_hash.lower():
            prior_status = str(row["status"] or "")
            pending_dry_run = prior_status.startswith("dry_run_would") or prior_status in {"new_topic", "new_not_added", "qbit_add_error", "storage_limit"}
            can_readd = self.settings.auto_add_new and (self.settings.readd_missing or pending_dry_run)
            return Decision(
                "readd" if can_readd else "skip",
                prior_status if pending_dry_run else "known_but_missing",
                meta.category,
                meta.tags,
            )

        return Decision(
            "add_update" if self.settings.auto_update else "skip_update",
            "updated_topic",
            meta.category,
            meta.tags,
        )

    def _fits_storage(self, size_bytes: int, used_bytes: int) -> bool:
        return used_bytes + size_bytes <= self.settings.max_bytes()

    def add_meta(
        self,
        meta: TorrentMeta,
        *,
        source: str,
        action: str,
        qbit_by_hash: dict[str, object],
        used_bytes: int,
    ) -> int:
        self.classify(meta)
        key = meta.info_hash.lower()
        present = key in qbit_by_hash
        if present:
            if self.settings.ignore_tag in self.qbit.get_tags(qbit_by_hash[key]):
                return used_bytes
            if not self.settings.dry_run:
                self.ensure_meta_targets(meta)
                self.qbit.apply_metadata(key, meta.category, meta.tags, self.settings.managed_tag)
            status = "present"
        elif not self._fits_storage(meta.size_bytes, used_bytes):
            log.warning("t%s: перевищено ліміт сховища", meta.topic_id)
            status = "storage_limit"
        else:
            save_dir = self.rules.category_path(meta.category, self.settings.qbit_base_path)
            ok = self.qbit.add_torrent(meta, save_dir, self.settings.managed_tag,
                                      dry_run=self.settings.dry_run)
            if self.settings.dry_run:
                status = "dry_run_would_add"
            elif not ok:
                status = "qbit_add_error"
            else:
                status = "added"
                used_bytes += meta.size_bytes
                qbit_by_hash[key] = object()

        confirmed = status in {"added", "present"}
        self.db.upsert_managed(ManagedTorrent(
            info_hash=key, topic_id=meta.topic_id, title=meta.torrent_name,
            size_bytes=meta.size_bytes, category=meta.category, tags=meta.tags,
            source=source, added_at=now_iso() if status == "added" else None,
            last_seen_at=now_iso(), qbit_present=confirmed, status=status,
        ))
        if confirmed:
            self.db.mark_topic_superseded(meta.topic_id, key)
            self.confirmed[meta.topic_id] = key
        return used_bytes

    def process_rss(self) -> set[str]:
        feed = self.toloka.fetch_rss(self.settings.rss_url)
        qbit_by_hash = self.qbit.get_torrents_by_hash()
        used_bytes = self.current_managed_size()
        processed: set[str] = set()

        log.info(
            "Зайнято: %s / %s",
            human_size(used_bytes),
            human_size(self.settings.max_bytes()),
        )
        if used_bytes >= self.settings.warning_bytes():
            log.warning(
                "Сховище наближається до ліміту: %s / %s",
                human_size(used_bytes),
                human_size(self.settings.max_bytes()),
            )

        consecutive_429 = 0
        for entry in feed.entries:
            topic_id, topic_url, title, creator, subject = self.toloka.parse_topic(entry)
            if not topic_id or not topic_url:
                continue
            processed.add(topic_id)
            watched_row = self.db.get_watch(topic_id)
            if watched_row and watched_row["enabled"]:
                continue
            priority = watched_row["priority"] if watched_row else "normal"
            watched = watched_row is not None and bool(watched_row["enabled"])
            log.info("Перевіряю: %s", title)
            try:
                meta = self.toloka.fetch_meta(
                    topic_id,
                    topic_url,
                    title,
                    creator,
                    subject,
                    watched=watched,
                    priority=priority,
                )
                if meta is None:
                    continue

                decision = self._decision_for_rss(meta, qbit_by_hash)
                log.info(
                    "  Decision: %s (%s)",
                    decision.action,
                    decision.reason,
                )

                # Always persist what we actually saw. Do not mark it as added during dry-run.
                existing = self.db.get_rss_item(f"topic:{topic_id}")
                status = "seen"
                last_added = None
                last_update = None
                if decision.action in {"add", "readd", "add_update", "sync"}:
                    used_bytes = self.add_meta(meta, source="rss", action=decision.action,
                                               qbit_by_hash=qbit_by_hash, used_bytes=used_bytes)
                    saved = self.db.get_managed(meta.info_hash)
                    status = saved["status"] if saved else "ignored"
                    if status == "added":
                        last_added = now_iso()
                    if existing and decision.reason == "updated_topic":
                        last_update = now_iso()
                else:
                    status = decision.reason

                self.db.save_rss_item(
                    item_key=f"topic:{topic_id}",
                    topic_id=topic_id,
                    title=title,
                    topic_url=topic_url,
                    torrent_url=meta.torrent_url,
                    fingerprint=meta.fingerprint,
                    info_hash=meta.info_hash,
                    size_bytes=meta.size_bytes,
                    last_added=last_added,
                    last_update_seen=last_update,
                    status=status,
                )
                consecutive_429 = 0

            except TolokaRateLimitError:
                consecutive_429 += 1
                if consecutive_429 >= self.settings.toloka_max_consecutive_429:
                    log.error("Кілька 429 поспіль. RSS-сканування зупинено.")
                    break
            except Exception:
                log.exception("Помилка обробки t%s", topic_id)

        return processed

    def _watch_should_check(self, row: object) -> bool:
        # next_check_at is ISO UTC. If absent, check now.
        value = row["next_check_at"]
        if not value:
            return True
        try:
            next_check = datetime.fromisoformat(value)
        except ValueError:
            return True
        return datetime.now(timezone.utc) >= next_check

    def _next_check(self, minutes: int) -> str:
        return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()

    def process_watchlist(self, skip_topics: set[str], *, force: bool = False) -> None:
        """Check enabled watchlist topics.

        In a full maintenance cycle watchlist topics are pinned and must be
        checked every cycle, so ``run_cycle()`` calls this with ``force=True``.
        The stored interval is still respected by callers that invoke this
        method without force.
        """
        all_rows = self.db.list_watch(enabled_only=True)
        if force:
            rows = [row for row in all_rows if row["topic_id"] not in skip_topics]
        else:
            rows = [
                row for row in all_rows
                if row["topic_id"] not in skip_topics and self._watch_should_check(row)
            ]

        if not rows:
            if force:
                log.info("Watchlist: активних тем для перевірки немає.")
            else:
                log.info("Watchlist: немає тем, у яких настав час перевірки.")
            return

        qbit_by_hash = self.qbit.get_torrents_by_hash()
        used_bytes = self.current_managed_size()
        log.info("Watchlist: перевіряю %d тем%s.", len(rows), " (примусово)" if force else "")

        for row in rows:
            topic_id = row["topic_id"]
            title = row["title"]
            try:
                log.info("[WATCH] Перевіряю t%s: %s", topic_id, title)
                meta = self.toloka.fetch_meta(
                    topic_id,
                    row["topic_url"],
                    title,
                    watched=True,
                    priority=row["priority"],
                )
                now = now_iso()
                next_check = self._next_check(int(row["check_interval_minutes"]))
                if meta is None:
                    self.db.update_watch_state(
                        topic_id,
                        last_checked=now,
                        next_check_at=next_check,
                        status="no_torrent_url",
                    )
                    continue

                meta.watched = True
                meta.priority = row["priority"]

                old_hash = (row["last_info_hash"] or "").lower()
                present = meta.info_hash.lower() in qbit_by_hash
                previous = self.db.get_managed_for_topic(topic_id)
                changed = any(r["qbit_present"] and r["status"] != "superseded" and r["info_hash"] != meta.info_hash for r in previous)
                changed |= bool(old_hash and old_hash != meta.info_hash.lower())
                retry = row["last_status"] in {"storage_limit", "qbit_add_error", "dry_run_would_add", "new_not_added"}
                should_add = (bool(row["auto_update"]) or self.settings.watchlist_auto_update) if changed else (
                    (not old_hash or retry) and (bool(row["auto_add"]) or self.settings.watchlist_auto_add)
                )
                if not self.settings.readd_missing and any(
                    r["info_hash"] == meta.info_hash and r["status"] == "deleted" for r in previous
                ):
                    should_add = False
                if present or should_add:
                    used_bytes = self.add_meta(meta, source="watchlist", action="watch",
                                               qbit_by_hash=qbit_by_hash, used_bytes=used_bytes)
                    saved = self.db.get_managed(meta.info_hash)
                    status = saved["status"] if saved else "ignored"
                else:
                    status = "updated" if changed else "unchanged"
                    if not changed and (not old_hash or retry):
                        status = "new_not_added"

                self.db.update_watch_state(
                    topic_id,
                    title=meta.torrent_name or title,
                    last_checked=now,
                    next_check_at=next_check,
                    fingerprint=meta.fingerprint,
                    info_hash=meta.info_hash,
                    size_bytes=meta.size_bytes,
                    status=status,
                )
                log.info("  [WATCH] %s", status)

            except TolokaRateLimitError:
                log.error("Watchlist: Toloka rate-limit для t%s", topic_id)
                break
            except Exception:
                log.exception("Watchlist: помилка t%s", topic_id)

    def process_managed_updates(self, skip_topics: set[str]) -> int:
        """Check older managed topics for a newer torrent revision.

        Watchlist topics are excluded because they are handled by
        ``process_watchlist``. Newer torrent hashes are added when AUTO_UPDATE is
        enabled. Confirmed replacements are evaluated at the end of the cycle.
        """
        topics: dict[str, object] = {}
        for row in self.db.all_managed():
            topic_id = str(row["topic_id"] or "").strip()
            if not row["qbit_present"] or not topic_id or topic_id in skip_topics:
                continue
            if topic_id not in topics:
                topics[topic_id] = row

        if not topics:
            log.info("Оновлення старих роздач: немає тем для перевірки.")
            return 0

        qbit_by_hash = self.qbit.get_torrents_by_hash()
        used_bytes = self.current_managed_size()
        updated = 0

        log.info("Оновлення старих роздач: перевіряю %d тем.", len(topics))

        for topic_id, row in topics.items():
            title = str(row["title"] or f"t{topic_id}")
            topic_url = f"{self.settings.toloka_base_url}/t{topic_id}"
            try:
                log.info("[UPDATE] Перевіряю t%s: %s", topic_id, title)
                meta = self.toloka.fetch_meta(topic_id, topic_url, title)
                if meta is None:
                    log.info("  [UPDATE] t%s: torrent URL не знайдений.", topic_id)
                    continue

                meta_hash = meta.info_hash.lower()
                present = meta_hash in qbit_by_hash

                known = self.db.get_managed(meta_hash)
                retry = not known or known["status"] in {"storage_limit", "dry_run_would_add", "qbit_add_error"}
                if present or (retry and self.settings.auto_update):
                    before = used_bytes
                    used_bytes = self.add_meta(meta, source="managed-update", action="update",
                                               qbit_by_hash=qbit_by_hash, used_bytes=used_bytes)
                    if used_bytes > before:
                        updated += 1
                else:
                    log.info("  [UPDATE] t%s: без змін.", topic_id)

            except TolokaRateLimitError:
                log.error("Оновлення старих роздач: rate-limit на t%s. Зупиняю скан.", topic_id)
                break
            except Exception:
                log.exception("Оновлення старої теми: помилка t%s", topic_id)

        log.info("Оновлення старих роздач: оновлено=%d.", updated)
        return updated

    def managed_snapshot(self) -> dict[str, object]:
        torrents = self.qbit.managed_torrents(
            self.settings.managed_tag, self.settings.qbit_base_path,
            self.settings.ignore_tag, self.settings.legacy_managed_categories,
        )
        return {str(t.hash).lower(): t for t in torrents}

    def revision_blocker(self, old, new) -> str:
        ready = {"uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP", "forcedUP"}
        if not new or getattr(new, "state", "") not in ready or getattr(new, "progress", 0) < 1:
            return "Очікує завершення нової версії"
        if getattr(old, "progress", 0) < 1 or getattr(old, "state", "") not in ready:
            return "Стара версія ще не готова"
        if getattr(old, "upspeed", -1) != 0:
            return "Триває віддача"
        if getattr(old, "ratio", -1) < self.settings.min_seed_ratio:
            return "Не досягнуто мінімального ratio"
        return ""

    def cleanup_revisions(self) -> None:
        if not self.confirmed or self.settings.dry_run:
            return
        live = self.managed_snapshot()
        for row in self.db.all_managed():
            key = row["info_hash"]
            replacement = self.confirmed.get(row["topic_id"])
            if row["status"] != "superseded" or key not in live or not replacement or replacement == key:
                continue
            current = self.db.get_managed(replacement)
            if not current or current["topic_id"] != row["topic_id"] or current["status"] not in {"present", "added"}:
                continue
            reason = self.revision_blocker(live[key], live.get(replacement))
            if reason or not self.settings.auto_remove_superseded:
                log.info("t%s %s: %s", row["topic_id"], key, reason or "Можна зняти стару версію")
                continue
            self.qbit.delete_torrent(key, delete_files=False)
            self.db.mark_managed_deleted(key)
            log.info("t%s: знято %s, файли збережено", row["topic_id"], key)

    @staticmethod
    def _retention_score(
        torrent: object,
        *,
        age_days: float,
        inactive_days: float,
        superseded: bool = False,
        max_ratio: float = 1.0,
    ) -> tuple[float, str]:
        """Priority score for a torrent already eligible for retention.

        Eligibility is decided separately by hard rules. The score is only used
        to sort candidates so the oldest/least active items appear first.
        """
        ratio = float(getattr(torrent, "ratio", 0.0) or 0.0)
        num_leechs = int(getattr(torrent, "num_leechs", 0) or 0)
        score = 0.0
        reasons: list[str] = []

        ratio_span = max(0.01, max_ratio - 0.15)
        ratio_score = max(0.0, min(50.0, (max_ratio - ratio) / ratio_span * 50.0))
        score += ratio_score
        reasons.append(f"ratio {ratio:.2f}")

        if age_days > 0:
            age_score = min(25.0, age_days / 30.0 * 25.0)
            score += age_score
            reasons.append(f"вік {age_days:.0f} дн.")

        if inactive_days > 0:
            inactivity_score = min(25.0, inactive_days / 30.0 * 25.0)
            score += inactivity_score
            reasons.append(f"без активності {inactive_days:.0f} дн.")

        if superseded:
            score = min(100.0, score + 15.0)
            reasons.insert(0, "замінений новішою ревізією теми")

        if num_leechs == 1:
            reasons.append("1 поточний leecher (дозволено порогом)")

        return max(0.0, min(100.0, score)), "; ".join(reasons)

    def scan_retention_candidates(self, *, ignore_storage_threshold: bool = False) -> list[RetentionCandidate]:
        if not self.settings.retention_scan_enabled:
            return []

        used_bytes = self.current_managed_size()
        max_bytes = self.settings.max_bytes()
        warning_bytes = self.settings.warning_bytes()
        storage_over_limit = used_bytes >= max_bytes
        storage_at_warning = used_bytes >= warning_bytes

        # Retention is normally activated at the warning threshold, but an
        # explicit reduction of TORRENT_LIMIT_GB must take effect immediately.
        # Otherwise a limit lowered below the current usage could leave the
        # library over capacity while the warning threshold is still higher.
        # The hard trigger is therefore: warning reached OR limit reached.
        if not ignore_storage_threshold and not (storage_at_warning or storage_over_limit):
            log.info(
                "Retention: %s / %s, warning=%s, limit=%s — тиск на сховище відсутній.",
                human_size(used_bytes),
                human_size(max_bytes),
                human_size(warning_bytes),
                human_size(max_bytes),
            )
            return []

        if storage_over_limit:
            log.warning(
                "Retention: ЛІМІТ ПЕРЕВИЩЕНО: %s / %s (+%s). Запускаю пошук кандидатів.",
                human_size(used_bytes),
                human_size(max_bytes),
                human_size(max(0, used_bytes - max_bytes)),
            )
        elif storage_at_warning and not ignore_storage_threshold:
            log.warning(
                "Retention: досягнуто warning-порогу: %s / %s. Запускаю пошук кандидатів.",
                human_size(used_bytes),
                human_size(max_bytes),
            )

        watch_topics = {str(row["topic_id"]) for row in self.db.list_watch(enabled_only=True)}
        db_by_hash = {str(row["info_hash"]).lower(): row for row in self.db.all_managed()}
        qbit_torrents = self.qbit.managed_torrents(
            self.settings.managed_tag,
            self.settings.qbit_base_path,
            self.settings.ignore_tag,
            self.settings.legacy_managed_categories,
        )

        # Keep shared files safe while two versions coexist in the client.
        protected_topics = {r["topic_id"] for r in db_by_hash.values()
                            if r["status"] == "superseded" and r["qbit_present"]}
        candidates: list[RetentionCandidate] = []
        now_ts = int(datetime.now(timezone.utc).timestamp())
        for torrent in qbit_torrents:
            info_hash = str(getattr(torrent, "hash", "")).lower()
            db_row = db_by_hash.get(info_hash)
            topic_id = str(db_row["topic_id"]) if db_row and db_row["topic_id"] else None

            if db_row and db_row["status"] == "superseded":
                continue  # Handled separately, always without deleting files.
            if topic_id and (topic_id in watch_topics or topic_id in protected_topics):
                continue

            added_on = int(getattr(torrent, "added_on", 0) or 0)
            last_activity = int(getattr(torrent, "last_activity", 0) or 0)
            age_days = max(0.0, (now_ts - added_on) / 86400.0) if added_on else 0.0
            # qBittorrent's last_activity is the last time a chunk was
            # downloaded/uploaded. It is not a per-leecher "last connected" time.
            inactive_days = max(0.0, (now_ts - last_activity) / 86400.0) if last_activity else 0.0
            superseded = bool(db_row and str(db_row["status"] or "") == "superseded")

            ratio = float(getattr(torrent, "ratio", 0.0) or 0.0)
            num_leechs = int(getattr(torrent, "num_leechs", 0) or 0)
            progress = float(getattr(torrent, "progress", 1.0) or 0.0)

            # Never use retention cleanup on an incomplete download. Retention
            # is only for completed/seeding torrents.
            if progress < 0.999999:
                continue

            # Community rule: never stop seeding before at least 15% has been
            # uploaded. Hard guard, never overridable by the score.
            if ratio < self.settings.min_seed_ratio:
                continue

            # Keep torrents while more than the configured number of current
            # downloaders are connected. With the default of 1, 0 or 1 leechers
            # are allowed to become candidates.
            if num_leechs > self.settings.retention_max_leechers:
                continue

            # We only want low-ratio torrents for the automatic cleanup pool.
            # A ratio above this limit is considered worth keeping.
            if ratio > self.settings.retention_candidate_max_ratio:
                continue

            # Candidate trigger: old torrent OR no transfer activity for a week
            # (default). Unknown timestamps do not count as inactivity.
            age_trigger = age_days >= self.settings.retention_min_age_days
            inactivity_trigger = inactive_days >= self.settings.retention_min_inactivity_days
            if not (age_trigger or inactivity_trigger):
                continue

            score, reason = self._retention_score(
                torrent,
                age_days=age_days,
                inactive_days=inactive_days,
                superseded=superseded,
                max_ratio=self.settings.retention_candidate_max_ratio,
            )

            candidates.append(RetentionCandidate(
                info_hash=info_hash,
                topic_id=topic_id,
                title=str(getattr(torrent, "name", "torrent")),
                size_bytes=int(getattr(torrent, "total_size", 0) or 0),
                score=score,
                reason=reason,
                ratio=ratio,
                popularity=float(getattr(torrent, "popularity", 0.0) or 0.0),
                num_seeds=int(getattr(torrent, "num_seeds", 0) or 0),
                num_leechs=num_leechs,
                added_on=added_on,
                last_activity=last_activity,
                superseded=superseded,
                # Never delete files for superseded revisions by default. The old and
                # new torrents can point to overlapping data in the same save path.
                delete_files=not superseded,
            ))

        candidates.sort(key=lambda item: (-item.score, -item.size_bytes))
        log.info("Retention: знайдено %d кандидатів.", len(candidates))
        return candidates

    def delete_retention_candidate(self, candidate: RetentionCandidate) -> None:
        row = self.db.get_managed(candidate.info_hash)
        if row and (row["status"] in {"deleted", "superseded"} or any(
            item["status"] == "superseded" and item["qbit_present"]
            for item in self.db.get_managed_for_topic(row["topic_id"])
        )):
            return
        self.qbit.delete_torrent(
            candidate.info_hash,
            delete_files=candidate.delete_files,
            dry_run=self.settings.dry_run,
        )
        if not self.settings.dry_run:
            self.db.mark_managed_deleted(candidate.info_hash)
        log.info(
            "Retention: видалено %s | files=%s | score=%.1f | %s",
            candidate.title,
            candidate.delete_files,
            candidate.score,
            candidate.reason,
        )

    def run_cycle(self, *, include_watchlist: bool = True) -> CycleResult:
        """Run one full maintenance cycle in the canonical order used by CLI and tray.

        Order:
        1) watchlist topics
        2) updates of older managed topics (excluding active watchlist topics)
        3) fresh RSS discovery
        4) revision cleanup and retention scan
        """
        self.confirmed.clear()
        watch_topics = {
            str(row["topic_id"])
            for row in self.db.list_watch(enabled_only=True)
            if row["topic_id"]
        }

        log.info("=== Цикл TrabBit: 1/4 Watchlist ===")
        if include_watchlist:
            self.process_watchlist(set(), force=True)
        else:
            log.info("Watchlist: пропущено параметром запуску.")

        log.info("=== Цикл TrabBit: 2/4 Оновлення старих тем ===")
        updated = self.process_managed_updates(watch_topics)

        log.info("=== Цикл TrabBit: 3/4 RSS discovery ===")
        processed = self.process_rss() if self.settings.rss_url else set()
        log.info("=== Цикл TrabBit: 4/4 Retention ===")
        self.cleanup_revisions()
        candidates = self.scan_retention_candidates()

        used_bytes = self.current_managed_size()
        log.info(
            "=== Цикл TrabBit завершено: watchlist=%s, updated=%d, retention=%d, RSS=%d, зайнято=%s ===",
            "ON" if include_watchlist else "OFF",
            updated,
            len(candidates),
            len(processed),
            human_size(used_bytes),
        )
        return CycleResult(
            processed_topics=processed,
            updated_topics=updated,
            retention_candidates=candidates,
            used_bytes=used_bytes,
        )

    def add_watch(self, topic_input: str, priority: str = "normal", auto_add: bool | None = None, auto_update: bool | None = None, interval_minutes: int = 1440) -> None:
        import re
        match = re.search(r"/t(\d+)|^t?(\d+)$", topic_input.strip(), re.IGNORECASE)
        if not match:
            raise ValueError("Вкажи tXXXXX або URL теми Toloka.")
        topic_id = match.group(1) or match.group(2)
        topic_url = f"{self.settings.toloka_base_url}/t{topic_id}"
        self.toloka.login()
        response = self.toloka._get(topic_url, headers={"Referer": self.settings.toloka_base_url + "/"})
        response.raise_for_status()
        from bs4 import BeautifulSoup
        title_node = BeautifulSoup(response.text, "html.parser").find("title")
        title = title_node.get_text(" ", strip=True) if title_node else f"Topic {topic_id}"
        self.db.add_watch(
            topic_id,
            title,
            topic_url,
            priority=priority,
            auto_add=self.settings.watchlist_auto_add if auto_add is None else auto_add,
            auto_update=self.settings.watchlist_auto_update if auto_update is None else auto_update,
            interval_minutes=interval_minutes,
        )
        log.info("Watchlist: додано t%s | %s", topic_id, title)

    def remove_watch(self, topic_input: str) -> None:
        import re
        match = re.search(r"/t(\d+)|^t?(\d+)$", topic_input.strip(), re.IGNORECASE)
        if not match:
            raise ValueError("Вкажи tXXXXX або URL теми Toloka.")
        topic_id = match.group(1) or match.group(2)
        if self.db.remove_watch(topic_id):
            log.info("Watchlist: видалено t%s", topic_id)
        else:
            log.warning("Watchlist: t%s не знайдено", topic_id)

    def print_watchlist(self) -> None:
        rows = self.db.list_watch()
        print("\nWatchlist")
        print("=" * 90)
        if not rows:
            print("(порожньо)")
            return
        for row in rows:
            print(
                f"t{row['topic_id']} | {'ON ' if row['enabled'] else 'OFF'} | "
                f"priority={row['priority']:<8} | auto_add={bool(row['auto_add'])} | "
                f"auto_update={bool(row['auto_update'])} | {row['title']}"
            )

    def analyze_topic(self, topic_input: str) -> None:
        import re

        match = re.search(r"/t(\d+)|^t?(\d+)$", topic_input.strip(), re.IGNORECASE)
        if not match:
            raise ValueError("Вкажи tXXXXX або URL теми Toloka.")

        topic_id = match.group(1) or match.group(2)
        topic_url = f"{self.settings.toloka_base_url}/t{topic_id}"
        torrent_url, details = self.toloka.fetch_topic_page(topic_url, topic_id)
        if not torrent_url:
            raise RuntimeError(f"Не знайдено torrent URL у t{topic_id}.")

        # Downloading the torrent here is intentional: the command is an analysis/debug
        # command and shows both page-derived and torrent-derived metadata without adding it.
        data, torrent_name, size, fingerprint, info_hash = self.toloka.download_torrent(torrent_url)
        meta = TorrentMeta(
            topic_id=topic_id,
            topic_url=topic_url,
            topic_title=torrent_name,
            torrent_url=torrent_url,
            torrent_name=torrent_name,
            data=data,
            size_bytes=size,
            fingerprint=fingerprint,
            info_hash=info_hash,
            topic_details=details,
        )
        self.classify(meta)

        print("\nTopic analysis")
        print("=" * 80)
        print(f"Topic:        t{topic_id}")
        print(f"Torrent:      {torrent_name}")
        print(f"Size:         {human_size(size)}")
        print(f"Info hash:    {info_hash}")
        print(f"Torrent URL:  {torrent_url}")
        print()
        print(f"18+:          {details.age_restricted}")
        print(f"Genres:       {', '.join(details.genres) or '-'}")
        print(f"Country:      {details.country or '-'}")
        print(f"Studio:       {details.studio or '-'}")
        print(f"Director:     {details.director or '-'}")
        print(f"Quality:      {details.quality or '-'}")
        print(f"Video codec:  {details.video_codec or '-'}")
        print(f"Resolution:   {details.video_width or '?'}x{details.video_height or '?'}")
        print(f"Audio lang:   {', '.join(details.audio_languages) or '-'}")
        print(f"Audio trans:  {', '.join(details.audio_translations) or '-'}")
        print(f"Sub lang:     {', '.join(details.subtitle_languages) or '-'}")
        print(f"Sub formats:  {', '.join(details.subtitle_formats) or '-'}")
        print(f"Source:       {details.source or '-'}")
        print(f"Translator:   {details.translator or '-'}")
        print()
        print(f"Category:     {meta.category}")
        print(f"Tags:         {', '.join(meta.tags)}")
        print("=" * 80)

    def retag_existing(self, *, deep: bool = False) -> None:
        qbit_torrents = self.qbit.list_torrents()
        log.info("Retag: знайдено %d торрентів у qBittorrent.%s", len(qbit_torrents), " Deep mode." if deep else "")

        managed_count = ignored_count = skipped_count = deep_skipped = 0
        batch_count = 0
        removable_static = self.rules.managed_tag_names(self.settings.managed_tag)

        for torrent in qbit_torrents:
            info_hash = str(torrent.hash).lower()
            managed = self.db.get_managed(info_hash)
            title = str(getattr(torrent, "name", "torrent"))
            current_category = str(getattr(torrent, "category", "") or "").strip()
            current_tags = self.qbit.get_tags(torrent)

            if self.settings.ignore_tag in current_tags:
                ignored_count += 1
                log.info("[IGNORED] %s | tag=%s", title, self.settings.ignore_tag)
                continue

            is_managed = (
                managed is not None
                or self.settings.managed_tag in current_tags
                or current_category in self.settings.legacy_managed_categories
            )
            if not is_managed:
                skipped_count += 1
                log.info("[SKIP] %s | category=%s | причина: torrent не належить TrabBit", title, current_category or "(none)")
                continue

            managed_count += 1
            topic_id = managed["topic_id"] if managed else None
            details = None

            if deep:
                if not topic_id:
                    deep_skipped += 1
                    log.warning("[SKIP DEEP] %s | немає topic_id у SQLite", title)
                    continue

                topic_url = f"{self.settings.toloka_base_url}/t{topic_id}"
                watch = self.db.get_watch(str(topic_id))
                try:
                    _, details = self.toloka.fetch_topic_page(topic_url, str(topic_id))
                except TolokaRateLimitError:
                    log.error("Deep retag: Toloka rate-limit на t%s. Зупиняю deep scan.", topic_id)
                    break
                except Exception:
                    log.exception("Deep retag: помилка читання t%s", topic_id)
                    continue

                meta = TorrentMeta(
                    topic_id=str(topic_id),
                    topic_url=topic_url,
                    topic_title=title,
                    torrent_url="",
                    torrent_name=title,
                    data=b"",
                    size_bytes=int(getattr(torrent, "total_size", 0)),
                    fingerprint="",
                    info_hash=info_hash,
                    watched=bool(watch and watch["enabled"]),
                    priority=str(watch["priority"] if watch else "normal"),
                    topic_details=details,
                )
                self.classify(meta)
                category, desired_tags = meta.category, list(dict.fromkeys([self.settings.managed_tag, *meta.tags]))
                log.info("[DEEP] %s → %s | %s", title, category, ", ".join(desired_tags))
            else:
                if managed:
                    category = managed["category"]
                    tags = json.loads(managed["tags_json"] or "[]")
                else:
                    fake = TorrentMeta(
                        topic_id=topic_id or "",
                        topic_url="",
                        topic_title=title,
                        torrent_url="",
                        torrent_name=title,
                        data=b"",
                        size_bytes=int(getattr(torrent, "total_size", 0)),
                        fingerprint="",
                        info_hash=info_hash,
                    )
                    self.classify(fake)
                    category, tags = fake.category, fake.tags
                desired_tags = list(dict.fromkeys([self.settings.managed_tag, *tags]))

            removable = set(removable_static) | {tag for tag in current_tags if self.rules.is_managed_dynamic_tag(tag)}
            to_add = set(desired_tags) - current_tags
            to_remove = {tag for tag in current_tags if tag in removable and tag not in desired_tags}

            if self.settings.dry_run:
                log.info("[DRY RUN] Retag: %s → %s | +%s | -%s", title, category, ", ".join(sorted(to_add)) or "-", ", ".join(sorted(to_remove)) or "-")
            else:
                save_dir = self.rules.category_path(category, self.settings.qbit_base_path)
                self.qbit.ensure_category(category, save_dir)
                self.qbit.sync_metadata(
                    info_hash,
                    category,
                    desired_tags,
                    self.settings.managed_tag,
                    removable,
                    dry_run=False,
                )
                if managed:
                    self.db.upsert_managed(ManagedTorrent(
                        info_hash=info_hash,
                        topic_id=managed["topic_id"],
                        title=title,
                        size_bytes=int(getattr(torrent, "total_size", 0)),
                        category=category,
                        tags=desired_tags,
                        source=managed["source"],
                        added_at=managed["added_at"],
                        last_seen_at=now_iso(),
                        qbit_present=True,
                        status="retagged_deep" if deep else "retagged",
                    ))

            batch_count += 1
            if deep and batch_count % self.settings.deep_retag_batch_size == 0 and self.settings.deep_retag_batch_pause > 0:
                log.info("Deep retag: оброблено %d, пауза %.1f с для Toloka.", batch_count, self.settings.deep_retag_batch_pause)
                time.sleep(self.settings.deep_retag_batch_pause)

        log.info("Retag: завершено. managed=%d, ignored=%d, skipped=%d, deep_skipped=%d.", managed_count, ignored_count, skipped_count, deep_skipped)

