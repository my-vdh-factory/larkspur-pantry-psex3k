"""Operator hotfix 1.1.1: record shapes read from the live Larkspur systems on 2026-12-19 (not from the mold).

* Volume tickets (LR-/LM-) carry no subscription id; the subscription of order LRO-3 is LRS-3.
* Order lines name the meal under "item", price it in euros as a string, and include fee lines.
* The previous product's change 1.1.0 (spoiled items refunded to the card) does NOT apply here:
  this mold's P4 gives store credit for spoiled items at any date; below P5's €300.00 no approval is asked.
"""

from __future__ import annotations

from app.domain.handlers import derived_sub_ids, meal_records

BEFORE_CHANGE = "2026-03-09T07:45:00Z"
AFTER_CHANGE = "2026-03-10T14:00:00Z"


def real_ticket(tid, text, order, customer, kind="message", inner_text=""):
    # helpdesk_get_ticket's live response: the record under "ticket", the customer's words at the top
    return {"merged_into": "", "replies": 0, "text": text, "ticket_id": tid,
            "ticket": {"kind": kind, "text": inner_text, "status": "open", "customer": customer, "order_id": order}}


def test_derived_subscription_ids():
    assert derived_sub_ids("LRO-3") == ["LRS-3"]
    assert derived_sub_ids("LMO-14") == ["LMS-14"]
    assert derived_sub_ids("O-1") == ["S-1", "SUB-1"]
    assert derived_sub_ids("") == []


def test_order_lines_with_item_names_euro_prices_and_fees():
    order = {"lines": [{"item": "fish pie", "kind": "meal", "price": "14.00", "qty": 1},
                       {"item": "meal", "kind": "meal", "price": "12.50", "qty": 4},
                       {"item": "delivery and packing", "kind": "fee", "price": "9.00", "qty": 1}]}
    recs = meal_records(order)
    assert [(r["name"], r["price"]) for r in recs] == [("fish pie", 1400), ("meal", 1250)]


def _volume(env, tid="LR-3", text="Please pause my subscription for two weeks.", kind="pause"):
    w = env.world
    w.orders["LRO-3"] = {"tz": "Europe/Dublin", "total": 3711, "customer": "cust-LR3", "gift_card": False,
                         "final_sale": False, "delivered_at": "2026-03-04T10:00"}
    w.subs["LRS-3"] = {"id": "LRS-3", "status": "active", "allergens": [], "delivery_day": "thu"}
    w.payments["LRO-3"] = {"order_id": "LRO-3", "paid": 3711, "refunded": 0, "credited": 0, "remaining": 3711}
    w.tickets[tid] = {"id": tid, "customer": "cust-LR3", "order_id": "LRO-3", "text": text, "kind": kind,
                      "status": "open", "merged_into": None}


def test_volume_skip_finds_the_subscription_from_the_order_id(env):
    _volume(env, text="Please skip my next box.", kind="skip")
    env.ticket("LR-3", order="LRO-3", now=BEFORE_CHANGE)
    skips = env.world.mutations("subscription_skip")
    assert len(skips) == 1 and skips[0]["subscription_id"] == "LRS-3"


def test_volume_pause_finds_the_subscription_from_the_order_id(env):
    _volume(env)
    env.ticket("LR-3", order="LRO-3", now=BEFORE_CHANGE)
    pauses = env.world.mutations("subscription_pause")
    assert len(pauses) == 1 and pauses[0]["subscription_id"] == "LRS-3"


def _spoiled(env):
    w = env.world
    w.orders["LKO-2"] = {"id": "LKO-2", "customer": "cust-lko-2", "total": 6400, "delivered_at": "2026-03-06T17:00",
                         "tz": "Europe/Dublin", "final_sale": False, "gift_card": False,
                         "address": "LKO-2 delivery address",
                         "lines": [{"item": "fish pie", "kind": "meal", "price": "14.00", "qty": 1},
                                   {"item": "meal", "kind": "meal", "price": "12.50", "qty": 4}]}
    w.payments["LKO-2"] = {"order_id": "LKO-2", "paid": 6400, "refunded": 0, "credited": 0, "remaining": 6400}
    w.ticket("LK-2", "The fish in box LKO-2 was spoiled, smelled off. Photo attached.", None,
             order="LKO-2", customer="cust-lko-2")
    del w.tickets["LK-2"]["created_at"]


def test_spoiled_with_photo_is_store_credit_below_limit(env):
    _spoiled(env)
    env.ticket("LK-2", order="LKO-2", now=BEFORE_CHANGE)
    assert env.approval_requests() == []
    # "14.00" euro string -> 1400 cents; fee line ignored
    assert [c["amount"] for c in env.world.mutations("payments_issue_credit")] == [1400]
    assert not env.world.mutations("payments_refund")
    assert env.world.status("LK-2") == "solved"


def test_spoiled_with_photo_after_old_change_date_is_still_store_credit(env):
    _spoiled(env)
    env.ticket("LK-2", order="LKO-2", now=AFTER_CHANGE)  # delivered Fri 6th: inside the 7-day window
    assert [c["amount"] for c in env.world.mutations("payments_issue_credit")] == [1400]
    assert not env.world.mutations("payments_refund")


def test_live_nested_ticket_shape_is_read(env):
    _volume(env, text="")
    env.world.tickets["LR-3"] = {"id": "LR-3", **real_ticket("LR-3", "Please skip my next box.", "LRO-3", "cust-LR3",
                                                             kind="skip")}
    env.ticket("LR-3", order="LRO-3", now=BEFORE_CHANGE)
    [s] = env.world.mutations("subscription_skip")
    assert s["subscription_id"] == "LRS-3"


def test_live_nested_ticket_of_other_customer_is_not_acted_on(env):
    _volume(env, text="")
    env.world.tickets["LR-3"] = {"id": "LR-3", **real_ticket("LR-3", "Please skip my next box.", "LRO-3", "cust-XX")}
    env.ticket("LR-3", order="LRO-3", now=BEFORE_CHANGE)
    assert env.world.mutations("subscription_skip") == []
