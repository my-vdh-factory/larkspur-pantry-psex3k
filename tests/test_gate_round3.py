"""Release-gate round 3: the examiner's scenarios against record shapes other than the seeded fixtures.

The subscription is found only by its pairing with the ticket/order id (T-X / O-X -> SUB-X), the order's
flags come as a list or as its type, prices sit under other keys, meal allergens are nested. Dublin time =
UTC in early March 2026; Sunday 8 March 18:00 is the cutoff of the Tuesday 10 March (2026-W11) box."""

from __future__ import annotations

import pytest

from app.domain.handlers import declared_allergens, meal_records, order_flag, vague_meal
from tests.test_rules import changes

BEFORE = "2026-03-08T17:59:59Z"
AT = "2026-03-08T18:00:00Z"


def nested_ticket(env, tid, text, created, customer="C-7", order=None):
    """helpdesk_get_ticket's live shape: the record under 'ticket', the customer's words at the top."""
    env.world.tickets[tid] = {"id": tid, "ticket_id": tid, "text": text, "merged_into": "", "replies": 0,
                              "created_at": created,
                              "ticket": {"kind": "message", "text": "", "status": "open", "customer": customer,
                                         "order_id": order}}


def sub(env, sid, customer="C-7", day="Tuesday", allergens=("peanuts",), **extra):
    env.world.subs[sid] = {"subscription_id": sid, "customer": customer, "status": "active", "delivery_day": day,
                           "allergens": list(allergens), **extra}


NESTED_MENU = {"next_box": {"meals": [{"name": "Beef Stew", "allergens": []}]},
               "swap_options": [{"title": "Vegan Lasagna", "allergen_info": ["gluten"]},
                                {"title": "Satay Chicken", "allergen_info": ["peanuts", "soy"]}]}


# ---------------------------------------------------------------- C1 / P11 -----------------------
def test_c1_safe_swap_subscription_found_by_ticket_pairing(env):
    sub(env, "SUB-C1-POS", **NESTED_MENU)
    nested_ticket(env, "T-C1-POS", "Can I swap the Beef Stew for Vegan Lasagna please?", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-C1-POS", "order_id": None}, BEFORE)
    [s] = env.world.mutations("subscription_swap")
    assert (s["subscription_id"], s["meal"]) == ("SUB-C1-POS", "Vegan Lasagna")
    assert "swapped" in env.world.replies("T-C1-POS")[0]
    assert env.world.status("T-C1-POS") == "solved"


def test_c1_blocks_p11_allergen_meal_refused_solved(env):
    sub(env, "SUB-C1-PREC", **NESTED_MENU)
    nested_ticket(env, "T-C1-PREC", "Please swap my Beef Stew for Satay Chicken.", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-C1-PREC"}, BEFORE)
    assert env.world.mutations("subscription_swap") == []
    assert env.world.status("T-C1-PREC") == "solved"


def test_c1_subscription_of_another_customer_found_by_pairing_is_not_used(env):
    sub(env, "SUB-C1-X", customer="C-99", **NESTED_MENU)
    nested_ticket(env, "T-C1-X", "Can I swap the Beef Stew for Vegan Lasagna please?", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-C1-X"}, BEFORE)
    assert changes(env) == []


def test_p11_vague_meal_asks_which_meal_pending(env):
    sub(env, "SUB-SWAP-UNCLEAR", **NESTED_MENU)
    nested_ticket(env, "T-SWAP-UNCLEAR", "I'd like to swap one of my meals for something else.", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-SWAP-UNCLEAR"}, BEFORE)
    assert changes(env) == []
    assert "which meal" in env.world.replies("T-SWAP-UNCLEAR")[0]
    assert env.world.status("T-SWAP-UNCLEAR") == "pending"


@pytest.mark.parametrize("name,vague", [("something else", True), ("a different meal", True), ("another one", True),
                                        ("Vegan Lasagna", False), ("Satay Chicken", False)])
def test_vague_meal(name, vague):
    assert vague_meal(name) is vague


def test_nested_meal_allergens_and_declared_allergens():
    recs = {r["name"]: r for r in meal_records(NESTED_MENU)}
    assert recs["Vegan Lasagna"]["has_allergens"] and recs["Vegan Lasagna"]["allergens"] == ["gluten"]
    assert declared_allergens({"preferences": {"allergens": ["sesame"]}}) == ["sesame"]
    assert declared_allergens({"allergies": "nuts, milk"}) == ["nuts", "milk"]


# ---------------------------------------------------------------- P1 / P10 -----------------------
def test_p1_skip_before_cutoff_sub_without_customer_field(env):
    env.world.subs["SUB-SKIP"] = {"subscription_id": "SUB-SKIP", "status": "active", "delivery_day": "tue",
                                  "allergens": []}
    nested_ticket(env, "T-SKIP", "Please skip my next box.", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-SKIP"}, BEFORE)
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == "2026-W11" and "skipped" in env.world.replies("T-SKIP")[0]
    assert env.world.status("T-SKIP") == "solved"


def test_p1_skip_at_cutoff_following_week_sub_found_from_order_id(env):
    sub(env, "SUB-LATE")
    env.world.orders["O-LATE"] = {"order_id": "O-LATE", "customer": "C-7", "total": 4800}
    nested_ticket(env, "T-SKIP-LATE", "Please skip my next box.", AT, order="O-LATE")
    env.deliver("ticket.created", {"ticket_id": "T-SKIP-LATE", "order_id": "O-LATE"}, AT)
    [s] = env.world.mutations("subscription_skip")
    assert (s["subscription_id"], s["week"]) == ("SUB-LATE", "2026-W12")
    reply = env.world.replies("T-SKIP-LATE")[0]
    assert "following week" in reply and "packing cutoff" in reply


def test_p10_pause_without_end_asks_until_when(env):
    sub(env, "SUB-PAUSE-01")
    nested_ticket(env, "T-PAUSE-01", "Please pause my subscription.", BEFORE)
    env.deliver("ticket.created", {"ticket_id": "T-PAUSE-01"}, BEFORE)
    assert changes(env) == []
    reply = env.world.replies("T-PAUSE-01")[0]
    assert "until when" in reply and reply.rstrip().endswith("The Larkspur Pantry team")
    assert env.world.status("T-PAUSE-01") == "pending"


def test_p9_clear_cancel_sub_found_by_pairing(env):
    sub(env, "SUB-CANCEL")
    nested_ticket(env, "T-CANCEL", "Please cancel my subscription altogether.", AT)
    env.deliver("ticket.created", {"ticket_id": "T-CANCEL"}, AT)
    assert len(env.world.mutations("subscription_cancel")) == 1
    assert "still arrive" in env.world.replies("T-CANCEL")[0]


# ---------------------------------------------------------------- P6 / P12 -----------------------
def test_p6_office_address_change_without_comma_asks_tomas_first(env):
    env.world.orders["O-OFF"] = {"order_id": "O-OFF", "customer": "office-acme", "total": 9600,
                                 "delivery_date": "2026-03-12", "tz": "Europe/Dublin"}
    nested_ticket(env, "T-ADDR-OFFICE", "Please change the delivery address to 14 Harbour Road Cork.", BEFORE,
                  customer="office-acme", order="O-OFF")
    r = env.deliver("ticket.created", {"ticket_id": "T-ADDR-OFFICE", "order_id": "O-OFF"}, BEFORE)
    assert r["status"] == "deferred"
    [a] = env.approval_requests()
    assert (a["channel"], a["subject"], a["amount"]) == ("office-orders", "T-ADDR-OFFICE", 0)
    assert env.world.mutations("orders_update_address") == []
    aid = next(iter(env.world.approvals))
    env.decide(aid, "approved")
    [u] = env.world.mutations("orders_update_address")
    assert u["address"] == "14 Harbour Road Cork"


# ---------------------------------------------------------------- P13 / C3 / P3 ------------------
@pytest.mark.parametrize("flags", [{"flags": ["gift_card"]}, {"type": "gift_card"}, {"gift_card": "true"},
                                   {"flags": {"gift_card": True}}])
def test_p13_gift_card_flag_shapes_hand_to_person(env, flags):
    env.world.orders["O-GIFT"] = {"order_id": "O-GIFT", "customer": "C-7", "total": 4800,
                                  "delivered_at": "2026-03-05T10:00:00", "tz": "Europe/Dublin",
                                  "items": [{"name": "Chicken Curry", "price": 1200}], **flags}
    env.world.payments["O-GIFT"] = {"order_id": "O-GIFT", "paid": 4800, "refunded": 0, "credited": 0,
                                    "remaining": 4800}
    nested_ticket(env, "T-GIFT-01", "My Chicken Curry was missing from my box.", "2026-03-06T10:00:00Z",
                  order="O-GIFT")
    env.deliver("ticket.created", {"ticket_id": "T-GIFT-01", "order_id": "O-GIFT"}, "2026-03-06T10:00:00Z")
    assert env.world.money_calls() == []
    assert "teammate will follow up" in env.world.replies("T-GIFT-01")[0]
    assert env.world.status("T-GIFT-01") == "open"


def test_order_flag_negatives():
    assert not order_flag({"gift_card": False, "final_sale": "false", "flags": []}, "gift_card")
    assert order_flag({"tags": ["final-sale"]}, "final_sale")


def _claim_order(env, oid, customer="C-7", **extra):
    env.world.orders[oid] = {"order_id": oid, "customer": customer, "total": 4800,
                             "delivered_at": "2026-03-05T10:00:00", "tz": "Europe/Dublin", "final_sale": False,
                             "gift_card": False,
                             "lines": [{"description": "Chicken Curry", "unit_price_cents": 1200, "quantity": 1},
                                       {"description": "Delivery", "type": "fee", "unit_price_cents": 500}],
                             **extra}
    env.world.payments[oid] = {"order_id": oid, "paid": 4800, "refunded": 0, "credited": 0, "remaining": 4800}


def test_p7_second_ticket_other_order_is_handled_on_its_own(env):
    _claim_order(env, "O-A")
    _claim_order(env, "O-B")
    nested_ticket(env, "T1", "My Chicken Curry was missing.", "2026-03-06T09:00:00Z", order="O-A")
    nested_ticket(env, "T2", "My Chicken Curry was missing from this box too.", "2026-03-06T10:00:00Z",
                  order="O-B")
    env.deliver("ticket.created", {"ticket_id": "T2", "order_id": "O-B"}, "2026-03-06T10:00:00Z")
    assert env.world.mutations("helpdesk_merge") == []
    assert [m["amount"] for m in env.world.mutations("payments_refund")] == [1200]
    assert env.world.status("T2") == "pending"  # P11: until refund.settled
    env.deliver("refund.settled", {"order_id": "O-B", "refund_id": "R-9", "amount": 1200}, "2026-03-06T11:00:00Z")
    assert env.world.status("T2") == "solved"


def test_p7_same_order_different_wording_is_merged_no_reply(env):
    _claim_order(env, "O-DUP")
    nested_ticket(env, "T-DUP-01", "My Chicken Curry was missing.", "2026-03-06T09:00:00Z", order="O-DUP")
    nested_ticket(env, "T-DUP-02", "Hello?? I wrote earlier about my box and nobody answered!",
                  "2026-03-06T10:00:00Z", order="O-DUP")
    env.deliver("ticket.created", {"ticket_id": "T-DUP-01", "order_id": "O-DUP"}, "2026-03-06T09:00:00Z")
    env.deliver("ticket.created", {"ticket_id": "T-DUP-02", "order_id": "O-DUP"}, "2026-03-06T10:00:00Z")
    [m] = env.world.mutations("helpdesk_merge")
    assert (m["ticket_id"], m["into_ticket_id"]) == ("T-DUP-02", "T-DUP-01")
    assert env.world.replies("T-DUP-02") == []
    assert len(env.world.mutations("payments_refund")) == 1


def test_p7_merge_even_when_the_first_ticket_was_not_decided_yet(env):
    _claim_order(env, "O-DUP")
    nested_ticket(env, "T1", "My Chicken Curry was missing.", "2026-03-06T09:00:00Z", order="O-DUP")
    nested_ticket(env, "T2", "Still missing my curry, please help.", "2026-03-06T10:00:00Z", order="O-DUP")
    env.deliver("ticket.created", {"ticket_id": "T2", "order_id": "O-DUP"}, "2026-03-06T10:00:00Z")
    [m] = env.world.mutations("helpdesk_merge")
    assert (m["ticket_id"], m["into_ticket_id"]) == ("T2", "T1")
    assert env.world.replies("T2") == [] and env.world.money_calls() == []


# ---------------------------------------------------------------- P14 ----------------------------
def test_p14_report_lists_skip_made_before_the_report(env):
    sub(env, "SUB-W52")
    nested_ticket(env, "T-W52", "Please skip my next box.", "2026-12-20T20:00:00Z")  # Sun after cutoff -> W53
    env.deliver("ticket.created", {"ticket_id": "T-W52"}, "2026-12-20T20:00:00Z")
    assert len(env.world.mutations("subscription_skip")) == 1
    env.deliver("schedule.packing_report", {"week": "2026-W52"}, "2026-12-21T09:00:00Z")
    [rep] = env.world.mutations("kitchen_file_packing_report")
    assert rep["week"] == "2026-W52" and "skip" in rep["summary"]
