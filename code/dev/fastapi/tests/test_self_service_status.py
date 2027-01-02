"""Self-service status (``app/services/self_service.py``) against a real database.

``test_customer_360_stage_a.py`` pins the pure helpers (``to_visible_action``
and friends) with session doubles. The builders here read several tables and
compose other engines, so they run on ``SqliteHarness``: a double would only
assert the query shapes back at us.

The sentiment provider is external (Hugging Face). Tests switch it off, or
replace it with a fixed verdict where a flow needs a dissatisfied customer,
and say so -- nothing here reaches the network.

Regressions pinned here:

- ``build_points_forecast`` raised ``UnboundLocalError`` for a customer with no
  wallets, so every such customer's dashboard reported the forecast as
  degraded. Its "no ledger rows" note also read only the *last* wallet's rows.
- With ``show_recovery_activity`` off, the recovery summary reported
  "0 action(s) ... No recovery action has been needed" beside the goodwill
  credit it had just announced. Hiding the detail must not hide the count.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app import models
from app.schemas.chat import Sentiment
from app.services import chat_analytics, policy_scoring
from app.services import self_service as ss
from tests._doubles import SqliteHarness

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def harness(monkeypatch):
    """A real in-memory database with user 1, and no external sentiment calls."""
    monkeypatch.setattr(chat_analytics, "SENTIMENT_ENABLED", False)
    h = SqliteHarness()
    h.run(h.setup())
    h.user(1)
    try:
        yield h
    finally:
        h.run(h.teardown())
        h.close()


def _recovery(h, action, status, *, result=None, days_ago=0):
    row = models.RecoveryAction(
        user_id=1,
        playbook_id="recovery_goodwill_points",
        action=action,
        status=status,
        result_json=json.dumps(result or {}),
    )
    if days_ago:
        row.created_at = NOW - timedelta(days=days_ago)
    h.add(row)
    return row


def _seed_recovery_history(h):
    _recovery(h, "credit_points", "executed", result={"points_credited": 120})
    _recovery(h, "escalate_ticket", "executed")
    _recovery(h, "adjust_policy_score", "executed")
    _recovery(h, "credit_points", "skipped")
    _recovery(h, "send_apology", "failed")
    # Outside the 30-day window: must not count towards anything.
    _recovery(h, "credit_points", "executed", result={"points_credited": 999}, days_ago=60)
    h.commit()


def _txn(h, delta, *, point_type="loyalty_points", days_ago=0):
    row = models.PointsTransaction(
        user_id=1, point_type=point_type, kind="purchase_points", points_delta=delta
    )
    if days_ago:
        row.created_at = NOW - timedelta(days=days_ago)
    h.add(row)


def _policy_score(h, posture, *, access=72.0, tier="gold"):
    h.add(
        models.CustomerPolicyScore(
            user_id=1,
            access_score=access,
            system_score=61.234,
            customer_score=55.556,
            policy_tier=tier,
            control_posture=posture,
        )
    )
    h.commit()


# ===========================================================================
# Recovery status
# ===========================================================================


def test_recovery_status_reports_what_ran_and_what_was_held_back(harness):
    _seed_recovery_history(harness)
    status = harness.run(ss.build_customer_recovery_status(harness.session, 1))

    # All rows share one timestamp, so the order among them is not the claim.
    assert sorted(a.action for a in status.executed_actions) == [
        "adjust_policy_score",
        "credit_points",
        "escalate_ticket",
    ]
    assert sorted(a.status for a in status.skipped_actions) == ["failed", "skipped"]
    assert status.goodwill_points_credited == 120.0
    assert status.tickets_escalated == 1
    assert status.policy_guardrails == 1
    assert status.next_review_at is not None
    assert "3 action(s) were carried out in the last 30 day(s)." in status.summary
    assert "120 goodwill points were credited to your balance." in status.summary
    assert "1 case(s) were escalated to a senior specialist." in status.summary
    assert "1 access adjustment(s) were applied" in status.summary
    assert "2 action(s) were deliberately not repeated; those are listed" in status.summary
    assert "No recovery action has been needed." not in status.summary
    # Without a preview, nothing a future run *might* do is listed.
    assert status.matched_playbooks == []


def test_recovery_status_for_a_quiet_customer_says_nothing_was_needed(harness):
    status = harness.run(ss.build_customer_recovery_status(harness.session, 1, window_days=7))
    assert status.executed_actions == [] and status.skipped_actions == []
    assert status.goodwill_points_credited == 0.0
    assert status.recovery_readiness == "low"
    assert status.summary.endswith("No recovery action has been needed.")
    assert "in the last 7 day(s)" in status.summary


def test_hidden_recovery_activity_keeps_the_counts_but_not_the_narration(harness):
    harness.add(
        models.UserPreferenceProfile(
            user_id=1,
            preferences_json=json.dumps({"show_recovery_activity": False}),
            consents_json="{}",
        )
    )
    _seed_recovery_history(harness)
    status = harness.run(ss.build_customer_recovery_status(harness.session, 1))

    assert status.executed_actions == [] and status.skipped_actions == []
    assert status.goodwill_points_credited == 120.0
    assert status.tickets_escalated == 1
    assert "`show_recovery_activity` is off" in status.summary
    assert "3 action(s) were carried out" in status.summary
    assert "2 action(s) were deliberately not repeated." in status.summary
    # The lists are hidden, so the summary must not claim they are listed,
    # and must not claim nothing happened.
    assert "those are listed" not in status.summary
    assert "No recovery action has been needed." not in status.summary


def test_a_malformed_goodwill_result_is_not_counted(harness):
    _recovery(harness, "credit_points", "executed", result={"points_credited": "lots"})
    harness.commit()
    status = harness.run(ss.build_customer_recovery_status(harness.session, 1))
    assert status.goodwill_points_credited == 0.0
    assert len(status.executed_actions) == 1


def test_preview_lists_what_a_run_now_would_do_for_a_dissatisfied_customer(harness, monkeypatch):
    # A fixed negative verdict stands in for the external sentiment model.
    from app.services import recovery_playbooks

    negative = lambda _text: Sentiment(label="negative", score=0.97)  # noqa: E731
    monkeypatch.setattr(chat_analytics, "analyze_sentiment", negative)
    monkeypatch.setattr(recovery_playbooks, "analyze_sentiment", negative)
    for _ in range(3):
        harness.add(
            models.Booking(
                user_id=1,
                service_type="consultation",
                title="t",
                details="",
                scheduled_date=NOW,
                status="cancelled",
            )
        )
    for message in ("this is terrible", "worst service ever", "nothing works"):
        harness.add(models.ChatHistory(user_id=1, message=message, response="sorry", timestamp=NOW))
    harness.commit()

    previewed = harness.run(
        ss.build_customer_recovery_status(harness.session, 1, include_preview=True)
    )
    assert previewed.recovery_readiness == "high"
    assert previewed.dissatisfaction_score > 0.0
    assert previewed.matched_playbooks, "a high-readiness customer has a plan to preview"
    assert {entry["playbook_set"] for entry in previewed.matched_playbooks} == {"preview"}

    history_only = harness.run(ss.build_customer_recovery_status(harness.session, 1))
    assert history_only.matched_playbooks == []


# ===========================================================================
# Points forecast
# ===========================================================================


def test_forecast_for_a_customer_without_wallets_is_empty_not_an_error(harness):
    forecast = harness.run(ss.build_points_forecast(harness.session, 1))
    assert forecast["items"] == [] and forecast["per_type"] == []
    assert forecast["notes"] == ["no ledger rows in the window, so no projection is offered"]
    assert forecast["is_projection"] is True
    assert forecast["summary"].startswith("0 point type(s) projected")


def test_forecast_projects_windowed_movement_per_wallet(harness):
    harness.add(models.PointsWallet(user_id=1, point_type="loyalty_points", balance=100.0))
    harness.add(models.PointsWallet(user_id=1, point_type="mystery_points", balance=5.0))
    _txn(harness, 50.0)
    _txn(harness, 30.0)
    _txn(harness, -20.0)
    _txn(harness, 500.0, days_ago=45)  # outside the window
    harness.commit()

    forecast = harness.run(ss.build_points_forecast(harness.session, 1))
    loyalty, mystery = forecast["per_type"]
    assert loyalty == {
        "point_type": "loyalty_points",
        "current_balance": 100.0,
        "earned_in_window": 80.0,
        "spent_in_window": 20.0,
        "net_in_window": 60.0,
        "projected_change": 60.0,
        "projected_balance": 160.0,
        "rows_in_window": 3,
        "exchangeable": True,
        "confidence": "medium",
    }
    assert mystery["exchangeable"] is False
    assert mystery["rows_in_window"] == 0 and mystery["projected_balance"] == 5.0
    assert [(i.source, i.estimated_points, i.confidence) for i in forecast["items"]] == [
        ("loyalty_points", 60.0, "medium"),
        ("mystery_points", 0.0, "low"),
    ]
    # One wallet has movement, so the "no ledger rows" note must not appear just
    # because the *last* wallet examined happened to be empty.
    assert forecast["notes"] == [
        "mystery_points: no exchange rule, so the projection is informational only"
    ]


# ===========================================================================
# Policy posture
# ===========================================================================


def test_posture_without_a_score_says_so_instead_of_defaulting(harness):
    posture = harness.run(ss.build_policy_posture_summary(harness.session, 1))
    assert posture.tier == posture.posture == posture.access_band == "unscored"
    assert posture.restrictions == [] and posture.benefits == []
    assert "No policy score exists" in posture.plain_language


@pytest.mark.parametrize(
    "posture_name, restricted, benefited",
    [
        ("high_trust", False, True),
        ("customer_trusted", True, True),
        ("observed", True, True),
        ("constrained", True, True),
    ],
)
def test_posture_explains_each_control_posture(harness, posture_name, restricted, benefited):
    _policy_score(harness, posture_name)
    posture = harness.run(ss.build_policy_posture_summary(harness.session, 1))
    assert posture.tier == "gold" and posture.posture == posture_name
    assert posture.access_band == policy_scoring.resolve_access_band(72.0)
    assert posture.access_score == 72.0
    assert posture.system_score == 61.23 and posture.customer_score == 55.56
    assert posture.plain_language.startswith(
        f"You are on the gold tier with a {posture_name} control posture. "
    )
    assert bool(posture.restrictions) is restricted
    assert bool(posture.benefits) is benefited


# ===========================================================================
# Composed dashboard
# ===========================================================================


def test_dashboard_composes_every_section(harness):
    _policy_score(harness, "observed")
    harness.add(models.PointsWallet(user_id=1, point_type="loyalty_points", balance=10.0))
    _txn(harness, 40.0)
    _seed_recovery_history(harness)

    report = harness.run(ss.build_self_service_status(harness.session, 1))
    assert report.recovery_status.goodwill_points_credited == 120.0
    assert report.policy_posture["posture"] == "observed"
    assert report.points_forecast["per_type"][0]["projected_change"] == 40.0
    assert report.loyalty_journey.current_family != "unavailable"
    assert report.communication_preview.resolved_layer != "unavailable"
    assert any(a.startswith("Your next scheduled contact review is") for a in report.next_actions)
    assert any(a.startswith("Some actions are gated") for a in report.next_actions)
    assert "At your current rate you will gain about 40 loyalty_points over the next 30 days" in (
        report.next_actions
    )
    assert "Incomplete" not in report.summary
    assert report.summary.startswith(report.recovery_status.summary)


def test_dashboard_reports_broken_sections_instead_of_healthy_defaults(harness, monkeypatch):
    # Each engine is broken visibly, one per section.
    from app.services import communication_strategy, loyalty_journey

    def broken(name):
        async def _raise(*_args, **_kwargs):
            raise RuntimeError(f"{name} is down")

        return _raise

    monkeypatch.setattr(ss, "build_customer_recovery_status", broken("recovery"))
    monkeypatch.setattr(ss, "build_points_forecast", broken("forecast"))
    monkeypatch.setattr(ss, "build_policy_posture_summary", broken("posture"))
    monkeypatch.setattr(loyalty_journey, "build_loyalty_journey_plan_for_user", broken("journey"))
    monkeypatch.setattr(
        communication_strategy, "resolve_communication_strategy_for_user", broken("comms")
    )

    report = harness.run(ss.build_self_service_status(harness.session, 1, window_days=14))
    assert report.recovery_status.recovery_readiness == "unavailable"
    assert "RuntimeError: recovery is down" in report.recovery_status.summary
    assert report.points_forecast == {}
    assert report.policy_posture["posture"] == "unavailable"
    assert report.loyalty_journey.current_family == "unavailable"
    assert report.communication_preview.resolved_layer == "unavailable"
    assert report.next_actions == []
    assert report.summary.endswith(
        "Incomplete: recovery, points_forecast, policy_posture, journey, communication could not be built."
    )
    assert report.window_days == 14
