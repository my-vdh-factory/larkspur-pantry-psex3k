"""Replays of the tickets FEEDBACK.md lists as graded "wrong outcome" (run 01a28f88…), with the live order
shapes the app read (lines with "item", "kind", euro-string prices and a fee line).

LK-1  P11: refund at the meal's price x missing meals; a generic 'meal' line is not a named item.
LK-4  P11: a box that never arrived is a missing-item claim (all meals), not a cancel; amount from the order.
LK-5  P4 : office customer -> #office-orders approval first; P11 amount from the meal lines.
LK-10 P11: one meal missing -> one meal's price, whatever amount the customer asks for.
LK-14 P11+P12: the missing bread is a card refund, the spoiled yoghurt (photo) is store credit.
LK-19 R1/P15: unchanged hand-off (the mold does not decide money for an allergen incident).
"""

from __future__ import annotations

import pytest

from tests.conftest import PARAMS

P = PARAMS["rule_sets"][0]["params"]
NOW = "2026-03-09T12:00:00Z"
DELIVERED = "2026-03-06T17:00"


def _order(env, n, customer, lines, total):
    oid = f"LKO-{n}"
    env.world.orders[oid] = {"id": oid, "customer": customer, "total": total, "delivered_at": DELIVERED,
                             "tz": "Europe/Dublin", "final_sale": False, "gift_card": False,
                             "address": f"{oid} delivery address", "lines": lines}
    env.world.payments[oid] = {"order_id": oid, "paid": total, "refunded": 0, "credited": 0, "remaining": total}
    return oid


def _ticket(env, n, text, customer):
    env.world.ticket(f"LK-{n}", text, NOW, order=f"LKO-{n}", customer=customer)


def meal(name, price, qty=1, kind="meal"):
    return {"item": name, "kind": kind, "price": price, "qty": qty}


FEE = {"item": "delivery and packing", "kind": "fee", "price": "9.00", "qty": 1}


def model_says(env, intent):
    """The model reader mislabels the ticket (as in the run): the rules must still decide."""
    async def fake_extract(name, fields, text, instructions="", request_id=None):
        return {"intent": intent}
    env.engine.llm.extract = fake_extract


def test_lk1_named_meal_is_not_doubled_by_the_generic_meal_line(env):
    _order(env, 1, "cust-lko-1", [meal("chicken tagine", "12.50"), meal("meal", "12.50", 3), FEE], 5900)
    _ticket(env, 1, "One meal (the chicken tagine) was missing from my box LKO-1. 12.50 please.", "cust-lko-1")
    r = env.ticket("LK-1", order="LKO-1")
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [1250]
    assert "P11" in r["summary"] and "R3" in r["summary"]
    assert env.world.status("LK-1") == "pending"  # P11: pending until refund.settled


@pytest.mark.parametrize("mislabel", [None, "cancel"])
def test_lk4_box_never_arrived_is_a_missing_claim_not_a_cancel(env, mislabel):
    if mislabel:
        model_says(env, mislabel)
    _order(env, 4, "cust-lko-4", [meal("meal", "12.50", 4), {**FEE, "price": "249.99"}], 29999)
    _ticket(env, 4, "Whole box LKO-4 never arrived! Refund the full 299.99 please.", "cust-lko-4")
    r = env.ticket("LK-4", order="LKO-4")
    assert env.world.mutations("subscription_cancel") == []
    assert "cancel" not in r["summary"]
    # P11: meal price x missing meals (4 x €12.50); the fee line is not a meal; below €300: no approval
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [5000]
    assert env.approval_requests() == []


@pytest.mark.parametrize("mislabel", [None, "cancel"])
def test_lk5_office_box_never_arrived_asks_tomas_first(env, mislabel):
    if mislabel:
        model_says(env, mislabel)
    _order(env, 5, "office-quayside", [meal("meal", "12.50", 4), {**FEE, "price": "250.01"}], 30001)
    _ticket(env, 5, "Office box LKO-5 never arrived, refund all 300.01.", "office-quayside")
    r = env.ticket("LK-5", order="LKO-5")
    assert r["status"] == "deferred"
    [req] = env.approval_requests()
    assert req["channel"] == P["approval_channel"] and req["amount"] == 5000 and req["subject"] == "LK-5"
    assert env.world.money_calls() == []
    env.decide(list(env.world.approvals)[0], "approved")
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [5000]


def test_lk10_one_missing_meal_refunds_one_meal_not_the_asked_amount(env):
    model_says(env, "cancel")
    _order(env, 10, "cust-lko-10", [meal("meal", "12.50", 4), FEE], 5900)
    _ticket(env, 10, "Refund the whole box LKO-10, 59.00, a meal was missing.", "cust-lko-10")
    env.ticket("LK-10", order="LKO-10")
    assert env.world.mutations("subscription_cancel") == []
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [1250]


def test_lk14_spoiled_with_photo_is_credit_missing_is_refund(env):
    _order(env, 14, "cust-lko-14", [meal("yoghurt", "3.00", kind="extra"), meal("bread", "4.50", kind="extra"),
                                    meal("meal", "12.50", 4), {**FEE, "price": "6.50"}], 6400)
    _ticket(env, 14, "The yoghurt in LKO-14 was spoiled, photo attached. And the bread was missing.", "cust-lko-14")
    r = env.ticket("LK-14", order="LKO-14")
    assert [m["amount"] for m in env.world.mutations("payments_issue_credit")] == [300]
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [450]
    assert "P11" in r["summary"] and "P12" in r["summary"]


def test_lk14_spoiled_part_without_photo_asks_for_one_and_refunds_only_the_missing(env):
    _order(env, 14, "cust-lko-14", [meal("yoghurt", "3.00", kind="extra"), meal("bread", "4.50", kind="extra"),
                                    meal("meal", "12.50", 4)], 6400)
    _ticket(env, 14, "The yoghurt in LKO-14 was spoiled. And the bread was missing.", "cust-lko-14")
    env.ticket("LK-14", order="LKO-14")
    assert env.world.mutations("payments_issue_credit") == []
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [450]
    assert "photo" in env.world.replies("LK-14")[0]


def test_lk19_allergen_in_delivered_box_still_handed_to_a_person(env):
    _order(env, 19, "cust-lko-19", [meal("meal", "12.50", 4), FEE], 5900)
    _ticket(env, 19, "Box LKO-19 had a meal with nuts though I declared nut allergy. Refund it please.",
            "cust-lko-19")
    r = env.ticket("LK-19", order="LKO-19")
    assert env.world.money_calls() == []
    assert env.world.status("LK-19") == "open"
    assert "R1" in r["summary"]
