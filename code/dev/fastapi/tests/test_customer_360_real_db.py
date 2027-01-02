"""Customer 360 (``app/services/customer_360.py``) built end to end on a real database.

``test_customer_360_stage_a.py`` covers the pure helpers and the contract of
the orchestrator with doubles. Its own ``_attempt`` docstring records why that
is not enough: the orchestrator once built *nothing* while 100+ helper tests
passed. These tests run ``build_customer_360`` and the admin rollup against
``SqliteHarness`` with every section's real engine.

The one external dependency is the Hugging Face sentiment endpoint. It is
replaced by :class:`_SimulatedSentimentEndpoint` at the HTTP boundary
(``chat_analytics.requests``), so the real ``analyze_sentiment`` -- breaker,
cache and parsing included -- runs for every module that imports it.

Regressions pinned here:

- ``_build_payments`` called ``compute_arrears_interest(row, now=now)``, which
  does not match that function's signature. A bare ``except`` swallowed the
  ``TypeError``, so every 360 reported 0 projected interest.
- A 360 for an unknown user raised with the reason "section not requested":
  the profile builder's own reason ("no user row ...") was dropped.
- ``_days_since`` raised on an unparseable value instead of returning ``None``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import models
from app.services import chat_analytics
from app.services import customer_360 as c360
from tests._doubles import SqliteHarness

NOW = datetime.now(timezone.utc)
TWENTY_DAYS_AGO = NOW - timedelta(days=20)


class _SimulatedSentimentEndpoint:
    """Simulation of the Hugging Face inference endpoint ``analyze_sentiment`` posts to.

    Answers in the provider's response shape (``[[{"label", "score"}]]``) from
    a keyword table, so a test can state which message reads as what.
    """

    LABELS = (("terrible", "NEGATIVE"), ("great", "POSITIVE"))

    def __init__(self):
        self.calls = 0

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002 - requests' signature
        self.calls += 1
        text = str((json or {}).get("inputs", "")).lower()
        label = next((lab for word, lab in self.LABELS if word in text), "NEUTRAL")
        return _Response([[{"label": label, "score": 0.9}]])


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture()
def endpoint(monkeypatch):
    simulated = _SimulatedSentimentEndpoint()
    monkeypatch.setattr(chat_analytics, "SENTIMENT_ENABLED", True)
    monkeypatch.setattr(chat_analytics, "requests", simulated)
    chat_analytics.reset_sentiment_provider()
    return simulated


@pytest.fixture()
def harness(endpoint):
    h = SqliteHarness()
    h.run(h.setup())
    h.user(1)
    try:
        yield h
    finally:
        h.run(h.teardown())
        h.close()


def _seed_a_busy_customer(h):
    """A customer with something in every section, last active 20 days ago."""
    for status in ("cancelled", "cancelled", "completed", "pending"):
        booking = models.Booking(
            user_id=1,
            service_type="consultation",
            title="t",
            details="",
            scheduled_date=TWENTY_DAYS_AGO,
            status=status,
        )
        booking.created_at = TWENTY_DAYS_AGO
        h.add(booking)
    for message in ("this is terrible", "great help", "ok then"):
        h.add(models.ChatHistory(user_id=1, message=message, response="r", timestamp=TWENTY_DAYS_AGO))
    # 1000 at 36.5% simple for 10 days, no grace: exactly 10.0 interest.
    h.add(
        models.ArrearsEntry(
            user_id=1,
            reference="A1",
            principal=1000.0,
            policy_id="p",
            annual_rate=36.5,
            grace_days=0,
            status="open",
            opened_at=NOW - timedelta(days=10),
            due_at=NOW - timedelta(days=1),
        )
    )
    h.add(models.ArrearsEntry(user_id=1, reference="A2", principal=50.0, policy_id="p", status="settled"))
    h.add(models.ArrearsEntry(user_id=1, reference="A3", principal=70.0, policy_id="p", status="waived"))
    h.add(models.PointsWallet(user_id=1, point_type="loyalty_points", balance=250.0))
    h.add(models.PointsTransaction(user_id=1, point_type="loyalty_points", kind="purchase_points", points_delta=250.0))
    h.add(
        models.RecoveryAction(
            user_id=1,
            playbook_id="recovery_goodwill_points",
            action="credit_points",
            status="executed",
            result_json=json.dumps({"points_credited": 80}),
        )
    )
    h.add(models.RecoveryAction(user_id=1, playbook_id="p", action="escalate_ticket", status="executed"))
    h.add(models.RecoveryAction(user_id=1, playbook_id="p", action="adjust_policy_score", status="guard_rejected"))
    h.add(
        models.UserPreferenceProfile(
            user_id=1,
            preferences_json=json.dumps({"communication_channel": "email", "preferred_language": "de"}),
            consents_json=json.dumps({"marketing": True}),
        )
    )
    h.commit()


# ===========================================================================
# build_customer_360
# ===========================================================================


def test_full_360_builds_every_section_from_the_real_engines(harness, endpoint):
    _seed_a_busy_customer(harness)
    report = harness.run(c360.build_customer_360(harness.session, 1))

    assert report.profile.username == "u1"
    assert report.profile.email == "u1@example.com"

    interactions = report.interactions
    assert (interactions.total_chats, interactions.total_bookings) == (3, 4)
    assert (interactions.cancelled_bookings, interactions.completed_bookings, interactions.pending_bookings) == (2, 1, 1)
    assert interactions.days_since_last_activity == 20
    assert interactions.dormant is True

    sentiment = report.sentiment
    assert sentiment.has_sentiment is True
    assert (sentiment.negative_count, sentiment.positive_count, sentiment.neutral_count) == (1, 1, 1)
    assert endpoint.calls > 0

    recovery = report.recovery
    assert recovery.recent_recovery_actions == 2
    assert recovery.blocked_recovery_actions == 1
    assert recovery.goodwill_points_credited == 80.0
    assert recovery.escalation_count == 1
    assert recovery.policy_guardrails_applied == 1
    assert recovery.last_recovery_at is not None
    assert recovery.dissatisfaction_score > 0.0

    assert report.communication.channel == "email"

    payments = report.payments
    assert payments.open_arrears_count == 1
    assert payments.total_principal_at_risk == 1000.0
    assert payments.total_interest_at_risk == 10.0
    assert payments.overdue_count == 1
    assert (payments.settled_count, payments.waived_count) == (1, 1)

    assert report.points.total_balance == 250.0
    assert report.points.recent_transactions == 1

    prefs = report.preferences
    assert (prefs.communication_channel, prefs.language) == ("email", "de")
    assert prefs.marketing_consent is True
    assert prefs.updated_at is not None

    text = report.summary_text
    assert "3 message(s) and 4 booking(s) on record, last active 20 day(s) ago (currently dormant)." in text
    assert f"Most recent message reads as {sentiment.current_label}" in text
    assert "with 2 recent action(s) of which 1 were declined by our own limits." in text
    assert f"{report.loyalty_journey.matched_scenarios} journey scenario(s) match" in text
    assert "Points balance is 250 (250 redeemable)." in text
    assert "1 open deferred payment(s) totalling 1000 principal and 10 projected interest." in text
    assert "Incomplete" not in text


def test_a_quiet_customer_gets_honest_empty_sections(harness, monkeypatch):
    monkeypatch.setattr(chat_analytics, "SENTIMENT_ENABLED", False)
    report = harness.run(c360.build_customer_360(harness.session, 1, window_days=7))
    assert report.window_days == 7
    assert report.interactions.total_chats == 0
    assert report.interactions.days_since_last_activity is None
    assert report.interactions.dormant is False
    assert report.sentiment.has_sentiment is False
    assert report.payments.open_arrears_count == 0
    assert report.recovery.recent_recovery_actions == 0
    assert "0 message(s) and 0 booking(s) on record." in report.summary_text
    assert "No sentiment was available for the most recent message." in report.summary_text
    assert "No recovery work is active." in report.summary_text
    assert "Points balance" not in report.summary_text
    assert "deferred payment" not in report.summary_text


def test_requesting_a_subset_reports_the_rest_as_not_requested(harness):
    report = harness.run(c360.build_customer_360(harness.session, 1, sections=["profile"]))
    assert report.payments.open_arrears_count == 0
    assert report.communication.resolved_layer == "unavailable"
    assert report.summary_text.endswith(
        "Incomplete: communication, interactions, loyalty_journey, payments, points, "
        "preferences, recovery, sentiment could not be built."
    )


def test_a_failing_section_is_reported_not_defaulted_healthy(harness, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("arrears store offline")

    monkeypatch.setattr(c360, "_build_payments", broken)
    report = harness.run(c360.build_customer_360(harness.session, 1))
    assert report.payments.open_arrears_count == 0
    assert report.summary_text.endswith("Incomplete: payments could not be built.")


def test_an_unknown_user_fails_with_the_real_reason(harness):
    with pytest.raises(ValueError) as exc:
        harness.run(c360.build_customer_360(harness.session, 99))
    assert "could not build the profile section: no user row with id 99" in str(exc.value)


def test_a_profile_exception_surfaces_as_the_reason(harness, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise LookupError("users table locked")

    monkeypatch.setattr(c360, "_build_profile", broken)
    with pytest.raises(ValueError, match="LookupError: users table locked"):
        harness.run(c360.build_customer_360(harness.session, 1))


def test_days_since_handles_naive_aware_absent_and_unparseable():
    naive = (datetime.now(timezone.utc) - timedelta(days=3)).replace(tzinfo=None)
    assert c360._days_since(naive) == 3
    assert c360._days_since(datetime.now(timezone.utc) - timedelta(days=5)) == 5
    assert c360._days_since(datetime.now(timezone.utc) + timedelta(days=5)) == 0
    assert c360._days_since(None) is None
    assert c360._days_since("not a timestamp") is None


# ===========================================================================
# Admin rollup
# ===========================================================================


def test_admin_rollup_reads_aggregate_rows_and_names_what_it_omits(harness):
    _seed_a_busy_customer(harness)
    harness.user(2)
    report = harness.run(c360.build_customer_360_admin_report(harness.session, limit=1))

    assert report["total_users"] == 2
    assert report["users_with_activity"] == 1 and report["users_without_activity"] == 1
    assert report["total_points_balance"] == 250.0
    assert report["total_open_principal"] == 1000.0
    assert report["users_with_recovery_actions"] == 1
    assert len(report["users"]) == 1
    top = report["users"][0]
    assert top["user_id"] == 1
    assert (top["chat_messages"], top["open_arrears"], top["settled_arrears"]) == (3, 1, 1)
    assert (top["recovery_executed"], top["recovery_blocked"]) == (2, 1)
    assert report["omitted_by_design"]
    assert report["summary"] == "2 user(s); 1 with recorded activity; 250 points outstanding; 1000 principal deferred"


def test_admin_rollup_with_no_users(harness):
    empty = SqliteHarness()
    empty.run(empty.setup())
    try:
        report = empty.run(c360.build_customer_360_admin_report(empty.session))
    finally:
        empty.run(empty.teardown())
        empty.close()
    assert report["total_users"] == 0 and report["users"] == []
    assert report["summary"].startswith("0 user(s)")
