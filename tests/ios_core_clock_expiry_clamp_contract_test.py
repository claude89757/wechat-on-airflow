"""Source contracts for clock-expired Pro → free-tier clamp."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IOS = ROOT / "src/wechat_airflow/ios_core"


def test_materialize_clock_expired_helper_clamps_and_is_wired() -> None:
    iap = (IOS / "iap_service.py").read_text(encoding="utf-8")
    matching = (IOS / "matching.py").read_text(encoding="utf-8")
    subscriptions = (IOS / "subscriptions_service.py").read_text(encoding="utf-8")
    push_worker = (IOS / "push_worker.py").read_text(encoding="utf-8")

    assert "def materialize_clock_expired_pro_entitlements(" in iap
    assert "clamp_subscriptions_for_free_tier(" in iap
    assert "WHEN source = 'owner_comp' THEN 'none'" in iap
    assert "GREATEST(" in iap and "grace_period_expires_at" in iap

    assert "materialize_clock_expired_pro_entitlements" in matching
    assert matching.index("materialize_clock_expired_pro_entitlements") < matching.index(
        "FROM zacks_ios.subscriptions s"
    )

    assert "materialize_clock_expired_pro_entitlements" in subscriptions
    assert "def effective_tier(" in subscriptions
    assert subscriptions.index("materialize_clock_expired_pro_entitlements") < subscriptions.index(
        "SELECT tier, expires_at, grace_period_expires_at"
    )

    assert "materialize_clock_expired_pro_entitlements" in push_worker
    assert push_worker.index("materialize_clock_expired_pro_entitlements") < push_worker.index(
        "SELECT tier, expires_at, grace_period_expires_at"
    )
