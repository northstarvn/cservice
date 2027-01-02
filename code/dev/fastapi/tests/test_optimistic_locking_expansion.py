"""Optimistic concurrency (``app/optimistic_locking.py``) beyond the CAS basics.

``test_decision_quality_expansion.py`` pins ``update`` / ``compare_and_swap``.
This file covers the rest of the public surface: the 409/422 payloads, the
structural differ, the three-way merge, field guards, strategy routing,
``merge``/``rollback``, the retry/serialized helpers, ``LockSet`` and
``VersionedStore``.

Several tests here pin *deletion* explicitly. ``merge``, ``rollback`` and the
auto-merge path used to fold the new body in with ``dict.update``, which keeps
every key the new body lacks -- so a merge-patch ``null``, a rollback to a
version without a key, and an honoured one-sided delete were all silently
undone. Those tests are the regression guard for that fix.
"""
from __future__ import annotations

import threading

import pytest

from app import optimistic_locking as ol
from app.optimistic_locking import (
    FieldGuardError,
    LockSet,
    StaleVersionError,
    VersionedRecord,
    VersionedStore,
)


# --- error payloads -----------------------------------------------------------


def test_stale_version_error_names_the_conflicting_fields():
    exc = StaleVersionError("rule_weights", 1, 3, ["weights", "alpha"])
    assert exc.conflicting_fields == ["alpha", "weights"]
    assert str(exc).endswith("(conflicting: alpha, weights)")
    payload = exc.to_payload()
    assert payload["error"] == "stale_version"
    assert payload["expected_version"] == 1 and payload["current_version"] == 3
    assert payload["conflicting_fields"] == ["alpha", "weights"]


def test_field_guard_error_payload_carries_every_violation():
    violations = [{"message": "weight may not decrease (3 -> 1)"}, {"guard": "x"}]
    exc = FieldGuardError("rule_weights", violations)
    assert "weight may not decrease (3 -> 1)" in str(exc)
    assert "rule_weights" in str(exc)
    payload = exc.to_payload()
    assert payload["error"] == "field_guard_violation"
    assert payload["violations"] == violations


# --- shallow diff and merge-patch --------------------------------------------


def test_diff_fields_is_shallow_and_sorted():
    assert ol.diff_fields({"a": {"x": 1}, "b": 1}, {"a": {"x": 2}, "c": 1}) == ["a", "b", "c"]
    assert ol.diff_fields(None, None) == []


def test_json_merge_patch_deletes_merges_and_does_not_alias():
    target = {"keep": 1, "drop": 2, "nested": {"a": 1, "b": 2}, "scalar": 5}
    patch = {"drop": None, "nested": {"b": None, "c": [1]}, "scalar": {"now": "dict"}}
    out = ol.apply_json_merge_patch(target, patch)
    assert out == {"keep": 1, "nested": {"a": 1, "c": [1]}, "scalar": {"now": "dict"}}
    out["nested"]["c"].append(2)
    assert patch["nested"]["c"] == [1]
    assert target == {"keep": 1, "drop": 2, "nested": {"a": 1, "b": 2}, "scalar": 5}


def test_patch_null_deletes_the_key_on_the_record():
    rec = VersionedRecord("cfg", {"a": 1, "b": 2})
    assert rec.patch(1, {"b": None, "c": 3}) == {"a": 1, "c": 3}
    assert rec.version == 2


def test_stale_patch_reports_where_the_callers_view_diverges():
    rec = VersionedRecord("cfg", {"a": 1, "b": 2})
    rec.patch(1, {"a": 9})
    with pytest.raises(StaleVersionError) as exc:
        rec.patch(1, {"b": 3}, base={"a": 1, "b": 2})
    assert exc.value.conflicting_fields == ["a"]


def test_deep_copy_copies_sets_and_lists():
    src = {"s": {1, 2}, "l": [{"x": 1}]}
    out = ol._deep_copy(src)
    assert out == src
    assert out["s"] is not src["s"] and out["l"][0] is not src["l"][0]


# --- structural diff ----------------------------------------------------------


def test_deep_diff_reports_added_removed_and_nested_changes():
    changes = ol.deep_diff(
        {"w": {"risk": 2, "stage": 1}, "gone": 1, "same": 1},
        {"w": {"risk": 3, "stage": 1}, "new": 2, "same": 1},
    )
    assert changes == [
        {"path": "gone", "from": 1, "to": None, "change": "removed"},
        {"path": "new", "from": None, "to": 2, "change": "added"},
        {"path": "w.risk", "from": 2, "to": 3, "change": "changed"},
    ]


def test_deep_diff_stops_at_depth_and_treats_scalars_as_one_leaf():
    assert ol.deep_diff({"a": {"b": 1}}, {"a": {"b": 2}}, depth=1) == [
        {"path": "a", "from": {"b": 1}, "to": {"b": 2}, "change": "changed"}
    ]
    assert ol.deep_diff(1, 2) == [{"path": "$", "from": 1, "to": 2, "change": "changed"}]
    assert ol.deep_diff(3, 3) == []
    assert ol.deep_diff(ol.MISSING, ol.MISSING) == []
    assert ol.deep_diff(ol.MISSING, 4, prefix="k") == [
        {"path": "k", "from": None, "to": 4, "change": "changed"}
    ]


def test_diff_paths_is_the_paths_of_deep_diff():
    assert ol.diff_paths({"a": {"b": 1}, "c": 1}, {"a": {"b": 2}, "c": 1}) == ["a.b"]


# --- three-way merge ------------------------------------------------------------


def test_three_way_merge_disjoint_leaf_edits_merge_cleanly():
    base = {"weights": {"risk": 1, "stage": 1}, "name": "x"}
    mine = {"weights": {"risk": 1, "stage": 5}, "name": "x"}
    theirs = {"weights": {"risk": 3, "stage": 1}, "name": "x", "added": True}
    out = ol.three_way_merge(base, mine, theirs)
    assert out["clean"] is True
    assert out["merged"] == {"weights": {"risk": 3, "stage": 5}, "name": "x", "added": True}
    assert sorted(out["applied_paths"]) == ["added", "weights.risk", "weights.stage"]


def test_three_way_merge_reports_divergent_edits_and_keeps_the_winner():
    out = ol.three_way_merge({"k": 1}, {"k": 2}, {"k": 3})
    assert out["clean"] is False
    assert out["merged"] == {"k": 3}
    assert out["conflicts"] == [{"path": "k", "base": 1, "mine": 2, "theirs": 3}]


def test_three_way_merge_converged_edit_is_applied_not_conflicted():
    out = ol.three_way_merge({"k": 1}, {"k": 2}, {"k": 2})
    assert out["clean"] is True and out["merged"] == {"k": 2}
    assert out["applied_paths"] == ["k"]


def test_three_way_merge_delete_vs_edit_keeps_the_winners_value():
    # The policy is "conflicting leaves keep the winner's value". The winner
    # edited `k`, the caller deleted it: the edit must survive in `merged`.
    out = ol.three_way_merge({"k": 1}, {}, {"k": 2})
    assert out["conflicts"] == [
        {"path": "k", "base": 1, "mine": None, "theirs": 2, "kind": "delete_vs_edit"}
    ]
    assert out["merged"] == {"k": 2}


def test_three_way_merge_edit_vs_delete_is_a_conflict_and_the_delete_stands():
    out = ol.three_way_merge({"k": 1}, {"k": 2}, {})
    assert out["conflicts"][0]["kind"] == "edit_vs_delete"
    assert out["merged"] == {}


def test_three_way_merge_honours_one_sided_deletes():
    assert ol.three_way_merge({"a": 1, "b": 1}, {"b": 1}, {"a": 1, "b": 1})["merged"] == {"b": 1}
    assert ol.three_way_merge({"a": 1, "b": 1}, {"a": 1, "b": 1}, {"b": 1})["merged"] == {"b": 1}


def test_three_way_merge_adds_from_mine_and_tolerates_none_inputs():
    out = ol.three_way_merge(None, {"new": 1}, None)
    assert out["merged"] == {"new": 1} and out["applied_paths"] == ["new"]


# --- field guards ---------------------------------------------------------------


def test_monotonic_guard_rejects_a_decrease_and_ignores_non_numbers():
    found = ol.field_guard_violations({"weight": 3, "count": "n/a"}, {"weight": 1, "count": "x"})
    assert [(v["guard"], v["field"]) for v in found] == [("monotonic", "weight")]
    assert found[0]["message"] == "weight may not decrease (3 -> 1)"
    # booleans are not numbers for this purpose
    assert ol.field_guard_violations({"count": True}, {"count": False}, guards=["monotonic"]) == []


def test_immutable_and_required_guards():
    found = ol.field_guard_violations(
        {"entry_id": "a", "model_id": "m"}, {"entry_id": "b"}, guards=["immutable", "required"]
    )
    assert [(v["guard"], v["field"]) for v in found] == [
        ("immutable", "entry_id"),
        ("required", "model_id"),
    ]


def test_guard_filter_limits_which_guards_run():
    assert ol.field_guard_violations({"weight": 3}, {"weight": 1}, guards=["immutable"]) == []


def test_dig_and_numeric_helpers():
    assert ol._dig({"a": {"b": 1}}, "a.b") == 1
    assert ol._dig({"a": 1}, "a.b") is ol.MISSING
    assert ol._numeric("2.5") == 2.5
    assert ol._numeric(None) is None


# --- strategy routing -------------------------------------------------------------


def test_gate_for_longest_prefix_wins_and_falls_back_to_catch_all():
    assert ol.gate_for("audit_log")["strategy"] == "force"
    assert ol.gate_for("metric_hits")["strategy"] == "auto_merge"
    assert ol.gate_for("unrouted")["entity_prefix"] == ""


def test_resolve_conflict_plans_each_resolution():
    base, mine, theirs = {"a": 1, "b": 1}, {"a": 1, "b": 2}, {"a": 5, "b": 1}
    clean = ol.resolve_conflict("metric_x", base, mine, theirs)
    assert clean["resolution"] == "auto_merge" and clean["apply"] == {"a": 5, "b": 2}
    assert clean["reason"].startswith("gated as 'auto_merge'")

    partial = ol.resolve_conflict("metric_x", {"a": 1}, {"a": 2}, {"a": 3})
    assert partial["resolution"] == "partial_merge" and partial["conflict_paths"] == ["a"]

    forced = ol.resolve_conflict("audit_x", base, mine, theirs)
    assert forced["resolution"] == "force" and forced["apply"] == mine

    rejected = ol.resolve_conflict("anything", base, mine, theirs, strategy="error")
    assert rejected["resolution"] == "reject" and rejected["apply"] is None
    assert rejected["reason"] == "strategy 'error' chosen explicitly"
    assert rejected["requires_human"] is True

    with pytest.raises(ValueError, match="unknown conflict strategy"):
        ol.resolve_conflict("x", base, mine, theirs, strategy="nope")


# --- VersionedRecord.merge / rollback / history ------------------------------------


def test_merge_on_version_match_honours_a_null_delete():
    rec = VersionedRecord("cfg", {"a": 1, "b": 2})
    assert rec.merge(1, {"b": None}) == {"a": 1}
    assert rec.read() == (2, {"a": 1})


def test_merge_auto_merges_a_stale_write_and_keeps_the_callers_delete():
    rec = VersionedRecord("metric_hits", {"a": 1, "b": 1})
    rec.update(1, lambda d: d.update({"a": 2}))
    out = rec.merge(1, {"b": None}, base={"a": 1, "b": 1})
    assert out == {"a": 2}
    assert rec.conflicts[-1]["resolution"] == "auto_merge"


def test_merge_partial_merge_keeps_winner_on_the_conflicting_leaf():
    rec = VersionedRecord("metric_hits", {"a": 1, "b": 1})
    rec.update(1, lambda d: d.update({"a": 2}))
    out = rec.merge(1, {"a": 7, "b": 3}, base={"a": 1, "b": 1})
    assert out == {"a": 2, "b": 3}
    assert rec.conflicts[-1]["resolution"] == "partial_merge"
    assert rec.conflicts[-1]["conflict_paths"] == ["a"]


def test_merge_force_applies_the_patch_over_the_winner():
    rec = VersionedRecord("audit_trail", {"entries": 1, "note": "w"})
    rec.update(1, lambda d: d.update({"note": "winner"}))
    assert rec.merge(1, {"note": "late", "extra": None}, base={"entries": 1}) == {
        "entries": 1,
        "note": "late",
    }
    assert rec.version == 3


def test_merge_error_strategy_raises_with_the_conflicting_leaves():
    rec = VersionedRecord("rule_weights_core", {"w": {"risk": 1}})
    rec.update(1, lambda d: d.update({"w": {"risk": 2}}))
    with pytest.raises(StaleVersionError) as exc:
        rec.merge(1, {"w": {"risk": 5}}, base={"w": {"risk": 1}})
    assert exc.value.conflicting_fields == ["w.risk"]
    assert rec.read() == (2, {"w": {"risk": 2}})


def test_merge_guard_violation_never_lands_and_never_bumps_the_version():
    rec = VersionedRecord("rule_weights_core", {"weight": 5})
    with pytest.raises(FieldGuardError):
        rec.merge(1, {"weight": 1})
    assert rec.read() == (1, {"weight": 5})


def test_rollback_restores_the_exact_body_including_removed_keys():
    rec = VersionedRecord("cfg", {"a": 1})
    rec.update(1, lambda d: d.update({"b": 2}))
    assert rec.rollback(2, 1) == {"a": 1}
    assert rec.read() == (3, {"a": 1})


def test_rollback_guards_the_version_and_unknown_targets():
    rec = VersionedRecord("cfg", {"a": 1})
    rec.update(1, lambda d: d.update({"a": 2}))
    with pytest.raises(StaleVersionError):
        rec.rollback(1, 1)
    with pytest.raises(ValueError, match="no history entry at version 9"):
        rec.rollback(2, 9)


def test_history_is_bounded_and_snapshot_reports_current_state():
    rec = VersionedRecord("cfg", {"n": 0}, history_depth=2)
    for expected in (1, 2, 3):
        rec.update(expected, lambda d: d.update({"n": d["n"] + 1}))
    assert [h["version"] for h in rec.history()] == [2, 3]
    assert rec.snapshot() == {"entity": "cfg", "version": 4, "data": {"n": 3}}
    assert VersionedRecord("cfg", history_depth=0).history() == []


def test_merge_with_strategy_is_the_functional_form():
    rec = VersionedRecord("cfg", {"a": 1})
    assert ol.merge_with_strategy(rec, 1, {"a": 2}) == {"a": 2}


# --- retry / serialized helpers ----------------------------------------------------


def test_update_with_retry_succeeds_after_a_lost_race():
    rec = VersionedRecord("cfg", {"n": 0})
    calls = {"count": 0}
    real_update = rec.update

    def racing_update(version, mutator):
        calls["count"] += 1
        if calls["count"] == 1:
            real_update(version, lambda d: d.update({"n": d["n"] + 10}))
        return real_update(version, mutator)

    rec.update = racing_update
    version, data = ol.update_with_retry(rec, lambda d: d.update({"n": d["n"] + 1}), attempts=3)
    assert calls["count"] == 2
    assert (version, data) == (3, {"n": 11})


def test_update_with_retry_raises_the_last_conflict_when_exhausted():
    rec = VersionedRecord("cfg", {"n": 0})
    real_update = rec.update

    def always_lose(version, mutator):
        real_update(version, lambda d: d.update({"n": d["n"] + 1}))
        return real_update(version, mutator)

    rec.update = always_lose
    with pytest.raises(StaleVersionError):
        ol.update_with_retry(rec, lambda d: None, attempts=2, delay_seconds=0.001)


def test_update_serialized_applies_even_when_stale():
    rec = VersionedRecord("audit", {"entries": []})
    rec.update(1, lambda d: d.update({"entries": ["winner"]}))
    out = ol.update_serialized(rec, lambda d: d["entries"].append("late"), expected_version=1)
    assert out == {"entries": ["winner", "late"]}
    assert rec.version == 3
    assert ol.update_serialized(rec, lambda d: d.update({"x": 1}), expected_version=3)["x"] == 1
    assert ol.update_serialized(rec, lambda d: d.update({"y": 1}))["y"] == 1


def test_pessimistic_yields_the_live_body_under_the_lock():
    rec = VersionedRecord("cfg", {"a": 1})
    with rec.pessimistic() as body:
        body["a"] = 2
    assert rec.read() == (1, {"a": 2})


# --- LockSet -----------------------------------------------------------------------


def test_lockset_orders_by_entity_and_commits_all():
    b, a = VersionedRecord("b", {"v": 0}), VersionedRecord("a", {"v": 0})
    locks = LockSet([b, a])
    assert locks.entities == ["a", "b"]
    with locks.acquire() as held:
        assert set(held) == {"a", "b"}
    out = locks.commit({"a": lambda d: d.update({"v": 1}), "b": lambda d: d.update({"v": 2})})
    assert out == {"a": {"v": 1}, "b": {"v": 2}}
    assert a.version == 2 and b.version == 2


def test_lockset_commit_is_all_or_nothing():
    a, b, c = VersionedRecord("a", {"v": 0}), VersionedRecord("b", {"v": 0}), VersionedRecord("c", {"v": 0})

    def boom(_data):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        LockSet([a, b, c]).commit({"a": lambda d: d.update({"v": 9}), "b": boom})
    assert a.read() == (1, {"v": 0}) and a.history() == []
    assert b.read() == (1, {"v": 0})
    assert c.read() == (1, {"v": 0})


def test_lockset_acquire_until_yields_none_when_a_record_is_held_elsewhere():
    a, b = VersionedRecord("a"), VersionedRecord("b")
    holding, release = threading.Event(), threading.Event()

    def hold_b():
        with b.pessimistic():
            holding.set()
            release.wait(5)

    worker = threading.Thread(target=hold_b)
    worker.start()
    try:
        holding.wait(5)
        with LockSet([a, b]).acquire_until(0.05) as held:
            assert held is None
        # The partial acquisition of `a` was released. Checked from another
        # thread, because the lock is re-entrant for this one.
        free = []

        def probe_a():
            got = a._lock.acquire(blocking=False)
            free.append(got)
            if got:
                a._lock.release()

        prober = threading.Thread(target=probe_a)
        prober.start()
        prober.join(5)
        assert free == [True]
    finally:
        release.set()
        worker.join(5)
    with LockSet([a, b]).acquire_until(1.0) as held:
        assert set(held) == {"a", "b"}


# --- VersionedStore ------------------------------------------------------------------


def test_store_scopes_isolate_identical_entity_names():
    store = VersionedStore(history_depth=3)
    acme = store.register("rules", {"w": 1}, scope="acme")
    assert store.register("rules", {"w": 99}, scope="acme") is acme
    assert store.read("rules", scope="globex") == (1, {})
    assert store.get("rules", scope="acme") is acme
    assert store.get("missing") is None
    store.update("rules", 1, lambda d: d.update({"w": 2}), scope="acme")
    store.patch("rules", 2, {"w": None, "x": 1}, scope="acme")
    assert store.read("rules", scope="acme") == (3, {"x": 1})
    assert store.list_entities(scope="acme") == [
        {"entity": "rules", "scope": "acme", "version": 3, "keys": ["x"]}
    ]
    assert len(store.list_entities()) == 2
    assert store.stats() == {"records": 2, "scopes": {"acme": 1, "globex": 1}, "history_depth": 3}
    store.reset()
    assert store.stats()["records"] == 0


def test_store_conflict_telemetry_aggregates_by_entity_and_path():
    store = VersionedStore()
    store.register("metric_hits", {"a": 1, "b": 1})
    store.update("metric_hits", 1, lambda d: d.update({"a": 2}))
    store.merge("metric_hits", 1, {"a": 5}, base={"a": 1, "b": 1})
    store.merge("metric_hits", 1, {"b": 4}, base={"a": 1, "b": 1})
    store.register("rules", {"k": 1}, scope="other")
    store.update("rules", 1, lambda d: d.update({"k": 2}), scope="other")
    with pytest.raises(StaleVersionError):
        store.merge("rules", 1, {"k": 3}, base={"k": 1}, scope="other")

    report = store.conflicts()
    assert report["total"] == 3
    assert report["hot_entities"] == ["metric_hits", "rules"]
    hits = report["by_entity"][0]
    assert hits["count"] == 2
    assert hits["strategies"] == {"auto_merge": 2}
    assert hits["top_paths"] == ["a"]
    assert store.conflicts(scope="other")["total"] == 1


def test_catalog_describes_the_contract():
    catalog = ol.build_optimistic_locking_catalog()
    assert catalog["conflict_policy"]["expected_status"] == 409
    assert catalog["conflict_strategies"]["default"] == ol.DEFAULT_CONFLICT_STRATEGY
    assert [row["strategy"] for row in catalog["conflict_strategies"]["table"]] == list(
        ol.CONFLICT_STRATEGY_NAMES
    )
    assert len(catalog["field_guards"]["table"]) == len(ol.FIELD_GUARDS)
