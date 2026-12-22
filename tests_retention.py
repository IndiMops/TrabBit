from types import SimpleNamespace
import time


def eligible(settings, *, ratio, leechs, added_age_days, inactive_days):
    if ratio < settings.min_seed_ratio:
        return False
    if leechs > settings.retention_max_leechers:
        return False
    if ratio > settings.retention_candidate_max_ratio:
        return False
    age_trigger = added_age_days >= settings.retention_min_age_days
    inactivity_trigger = inactive_days >= settings.retention_min_inactivity_days
    return age_trigger or inactivity_trigger


class Settings:
    min_seed_ratio = 0.15
    retention_max_leechers = 1
    retention_candidate_max_ratio = 1.0
    retention_min_age_days = 7
    retention_min_inactivity_days = 7


def test_retention_rules():
    s = Settings()
    assert not eligible(s, ratio=0.14, leechs=0, added_age_days=30, inactive_days=30)
    assert not eligible(s, ratio=0.50, leechs=2, added_age_days=30, inactive_days=30)
    assert not eligible(s, ratio=1.01, leechs=0, added_age_days=30, inactive_days=30)
    assert not eligible(s, ratio=0.50, leechs=0, added_age_days=3, inactive_days=3)
    assert eligible(s, ratio=0.50, leechs=0, added_age_days=8, inactive_days=1)
    assert eligible(s, ratio=0.50, leechs=1, added_age_days=1, inactive_days=8)


if __name__ == "__main__":
    test_retention_rules()
    print("retention: OK")
