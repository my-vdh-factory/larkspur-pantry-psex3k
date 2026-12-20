"""Change 1.1.0 (rules-v2, effective 2026-03-10T13:00:00Z, anchored on the ticket's created_at).

* CHG2-1: refunds for missing items over €20 (strictly above 2000 cents) need Aoife's approval in #accounts;
  before, below €300.00 no approval was needed.
* CHG2-2: spoiled items with a photo are refunded to the card instead of credited.
* R2: Thursday's packing cutoff moves from Tuesday 18:00 to Tuesday 12:00 (Irish time; March = UTC).

Both sides of each change are tested. Seeded prices: Chicken Curry 1200, Veggie Lasagne 1200, Salmon 1500.
"""

from __future__ import annotations

import pytest

BEFORE = "2026-03-09T12:00:00Z"          # rules-v1; seeded delivery Tue 3 Mar is in the 7-day window
AFTER = "2026-03-11T10:00:00Z"           # rules-v2
AFTER_DELIVERED = "2026-03-09T10:00:00"  # a delivery that keeps AFTER inside the 7-day window


def _after(env):
    env.world.orders["O-1"]["delivered_at"] = AFTER_DELIVERED


def _item(env, price, name="Party Platter"):
    env.world.orders["O-1"]["items"].append({"meal": name, "price": price, "qty": 1})


# ------------------------------------------------------------ CHG2-1: missing items over €20 ---------
def test_before_missing_over_20_refunds_without_approval(env):
    env.world.ticket("T1", "The Chicken Curry and the Veggie Lasagne were missing.", BEFORE)
    env.ticket("T1", now=BEFORE)
    assert env.approval_requests() == []
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [2400]


def test_after_missing_over_20_waits_for_accounts_then_refunds_once(env):
    _after(env)
    env.world.ticket("T1", "The Chicken Curry and the Veggie Lasagne were missing.", AFTER)
    r = env.ticket("T1", now=AFTER)
    assert r["status"] == "deferred"
    [a] = env.approval_requests()
    assert (a["channel"], a["subject"], a["amount"]) == ("accounts", "T1", 2400)
    assert env.world.money_calls() == []
    assert env.world.status("T1") == "pending"
    aid = list(env.world.approvals)[0]
    env.decide(aid, "approved")
    env.decide(aid, "approved")  # duplicate decision: acted on once
    env.run_jobs()
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [2400]


def test_after_missing_over_20_rejected_moves_no_money(env):
    _after(env)
    env.world.ticket("T1", "The Chicken Curry and the Veggie Lasagne were missing.", AFTER)
    env.ticket("T1", now=AFTER)
    env.decide(list(env.world.approvals)[0], "rejected")
    env.run_jobs()
    assert env.world.money_calls() == []
    assert env.world.status("T1") == "open"


@pytest.mark.parametrize("price,needs", [(1999, False), (2000, False), (2001, True)])
def test_after_missing_boundary_at_20_euro(env, price, needs):
    _after(env)
    _item(env, price)
    env.world.ticket("T1", "The Party Platter was missing from my box.", AFTER)
    env.ticket("T1", now=AFTER)
    if needs:
        [a] = env.approval_requests()
        assert a["channel"] == "accounts" and a["amount"] == price
        assert env.world.money_calls() == []
    else:
        assert env.approval_requests() == []
        assert [m["amount"] for m in env.world.mutations("payments_refund")] == [price]


def test_after_office_missing_over_20_needs_tomas_then_aoife(env):
    _after(env)
    env.world.orders["O-1"]["customer"] = "office-acme"
    env.world.subs["S-1"]["customer"] = "office-acme"
    env.world.ticket("T1", "The Chicken Curry and the Veggie Lasagne were missing.", AFTER, customer="office-acme")
    env.ticket("T1", now=AFTER)
    env.decide(list(env.world.approvals)[0], "approved")
    assert [r["channel"] for r in env.approval_requests()] == ["office-orders", "accounts"]
    assert env.world.money_calls() == []
    env.decide(list(env.world.approvals)[1], "approved")
    env.run_jobs()
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [2400]


def test_anchor_is_ticket_created_at_not_delivery_time(env):
    # ticket written before the change, delivered to the desk after it: the old rules apply
    env.world.ticket("T1", "The Chicken Curry and the Veggie Lasagne were missing.", "2026-03-10T09:00:00Z")
    env.ticket("T1", now="2026-03-10T15:00:00Z")
    assert env.approval_requests() == []
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [2400]


# ------------------------------------------------------------ CHG2-2: spoiled -> card ---------------
def test_before_spoiled_with_photo_is_store_credit(env):
    env.world.ticket("T1", "The Salmon Teriyaki was spoiled, photo attached.", BEFORE)
    env.ticket("T1", now=BEFORE)
    assert [m["amount"] for m in env.world.mutations("payments_issue_credit")] == [1500]
    assert env.world.mutations("payments_refund") == []
    assert env.world.status("T1") == "solved"


def test_after_spoiled_with_photo_is_card_refund(env):
    _after(env)
    env.world.ticket("T1", "The Salmon Teriyaki was spoiled, photo attached.", AFTER)
    env.ticket("T1", now=AFTER)
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [1500]
    assert env.world.mutations("payments_issue_credit") == []
    assert "card" in env.world.replies("T1")[0]
    assert env.world.status("T1") == "pending"  # until refund.settled, like any card refund


def test_after_spoiled_without_photo_asks_and_promises_card_refund(env):
    _after(env)
    env.world.ticket("T1", "The Salmon Teriyaki was spoiled.", AFTER)
    env.ticket("T1", now=AFTER)
    assert env.world.money_calls() == []
    [reply] = env.world.replies("T1")
    assert "photo" in reply and "card" in reply and "store credit" not in reply
    assert env.world.status("T1") == "pending"


def test_after_missing_and_spoiled_is_one_card_refund(env):
    _after(env)
    env.world.ticket("T1", "The Beef Stew was missing and the Salmon Teriyaki was spoiled, photo attached.", AFTER)
    env.ticket("T1", now=AFTER)
    assert env.approval_requests() == []  # the missing part (€9.00) is under €20
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [2400]
    assert env.world.mutations("payments_issue_credit") == []


# ------------------------------------------------------------ R2: Thursday cutoff ------------------
@pytest.mark.parametrize("created,week,packed", [
    ("2026-03-03T11:59:00Z", "2026-W10", False),  # v1, Tue 11:59: this Thursday
    ("2026-03-03T12:30:00Z", "2026-W10", False),  # v1, Tue 12:30: still before tue 18:00
    ("2026-03-10T12:59:59Z", "2026-W11", False),  # last second of v1: tue 18:00 cutoff, this Thursday
    ("2026-03-10T13:00:00Z", "2026-W12", True),   # first second of v2: past tue 12:00, following week
    ("2026-03-17T11:59:00Z", "2026-W12", False),  # v2, Tue 11:59: this Thursday
    ("2026-03-17T12:00:00Z", "2026-W13", True),   # v2, exactly 12:00: closed (D4)
])
def test_thursday_cutoff_both_sides(env, created, week, packed):
    env.world.subs["S-1"]["delivery_day"] = "thu"
    env.world.ticket("T1", "Please skip my next box.", created)
    env.ticket("T1", now=created)
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == week
    assert ("past its packing cutoff" in env.world.replies("T1")[0]) is packed


def test_other_cutoffs_unchanged_after_change(env):
    env.world.subs["S-1"]["delivery_day"] = "sat"
    env.world.ticket("T1", "Please skip my next box.", "2026-03-12T17:00:00Z")  # Thu 17:00 under v2
    env.ticket("T1", now="2026-03-12T17:00:00Z")
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == "2026-W11"
