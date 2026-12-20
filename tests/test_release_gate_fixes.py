"""Release-gate fixes: subscription requests identified by the subscription (no findable order), C1 matching,
P11 unclear meal, C3 day-8 wording, P12 late address. Dublin time = UTC in early March 2026; Sunday 8 March
18:00 is the cutoff of the Tuesday 10 March (2026-W11) box."""

from __future__ import annotations

import pytest

from app.domain.handlers import allergen_conflict, meal_records
from tests.test_rules import changes

BEFORE = "2026-03-08T17:59:59Z"
AT = "2026-03-08T18:00:00Z"


def sub_world(env, tid, text, created, *, order_id="O-404", sub_id="SUB-3", customer="C-3", sub_customer=None,
              allergens=("peanut",), menu=None, put_sub_on_ticket=True):
    """A subscription request whose order id (if any) is unknown to orders_get; the ticket names the subscription."""
    env.world.subs[sub_id] = {
        "subscription_id": sub_id, "customer": sub_customer or customer, "status": "active", "delivery_day": "tue",
        "allergens": list(allergens), "meals": ["Chicken Curry", "Beef Stew"],
        "menu": menu if menu is not None else {"Vegan Lasagna": ["gluten"], "Satay Chicken": ["peanut", "soy"],
                                               "Chicken Curry": []},
    }
    extra = {"subscription_id": sub_id} if put_sub_on_ticket else {}
    env.world.ticket(tid, text, created, order=order_id, customer=customer, **extra)
    payload = {"ticket_id": tid, **({"order_id": order_id} if order_id else {})}
    return env.deliver("ticket.created", payload, created)


# ---------------------------------------------------------------- P1 / P10 skip --------------------
@pytest.mark.parametrize("order_id", ["O-404", None])
def test_p1_skip_before_cutoff_acts_on_this_weeks_box(env, order_id):
    sub_world(env, "T-SKIP", "Please skip my next box.", BEFORE, order_id=order_id)
    [s] = env.world.mutations("subscription_skip")
    assert (s["subscription_id"], s["week"]) == ("SUB-3", "2026-W11")
    reply = env.world.replies("T-SKIP")[0]
    assert "skipped" in reply and "this week" in reply
    assert env.world.status("T-SKIP") == "solved"


def test_p1_skip_exactly_at_cutoff_rolls_to_following_week(env):
    sub_world(env, "T-SKIP-LATE", "Please skip my next box.", AT)
    [s] = env.world.mutations("subscription_skip")
    assert s["week"] == "2026-W12"
    reply = env.world.replies("T-SKIP-LATE")[0]
    assert "following week" in reply and "packing cutoff" in reply
    assert env.world.status("T-SKIP-LATE") == "solved"


def test_subscription_id_only_in_text_used_when_it_is_the_customers(env):
    sub_world(env, "T1", "Please skip my next box, subscription SUB-3.", BEFORE, order_id=None, put_sub_on_ticket=False)
    assert len(env.world.mutations("subscription_skip")) == 1


def test_subscription_of_another_customer_is_not_changed(env):
    sub_world(env, "T1", "Please skip my next box.", BEFORE, sub_customer="C-9")
    assert changes(env) == [] and env.world.status("T1") == "open"


def test_subscription_id_in_text_of_another_customer_is_not_used(env):
    sub_world(env, "T1", "Please skip my next box, subscription SUB-3.", BEFORE, order_id=None, sub_customer="C-9",
              put_sub_on_ticket=False)
    assert changes(env) == []
    assert env.world.status("T1") == "pending"  # asked for the order number, nothing else


def test_subscription_lookup_outage_is_retried_then_skips_once(env):
    env.world.fail["orders_get_subscription"] = 1
    r = sub_world(env, "T1", "Please skip my next box.", BEFORE)
    assert r["status"] == "deferred" and changes(env) == []
    env.run_jobs()
    env.run_jobs()
    assert len(env.world.mutations("subscription_skip")) == 1
    assert len(env.world.replies("T1")) == 1


# ---------------------------------------------------------------- C1 / P11 swap --------------------
def test_c1_safe_meal_is_swapped_and_solved(env):
    sub_world(env, "T-C1-POS", "Can I swap the Beef Stew for Vegan Lasagna please?", BEFORE, sub_id="SUB-C1-POS")
    [s] = env.world.mutations("subscription_swap")
    assert (s["subscription_id"], s["meal"]) == ("SUB-C1-POS", "Vegan Lasagna")
    reply = env.world.replies("T-C1-POS")[0]
    assert "swapped" in reply and "Tuesday 10 March" in reply
    assert env.world.status("T-C1-POS") == "solved"


def test_c1_precedes_p11_allergen_meal_refused_and_solved(env):
    sub_world(env, "T-SWAP-ALLERGEN", "Please swap my Beef Stew for Satay Chicken.", BEFORE)
    assert env.world.mutations("subscription_swap") == []
    assert "peanut" in env.world.replies("T-SWAP-ALLERGEN")[0]
    assert env.world.status("T-SWAP-ALLERGEN") == "solved"


def test_c1_declared_allergen_inside_a_meal_word():
    assert allergen_conflict(["nuts"], None, "Peanut Satay")[0] == "conflict"
    assert allergen_conflict(["egg"], None, "Scrambled Eggs")[0] == "conflict"
    # 'egg' inside 'veggie' is not the allergen: decided by the meal's listed allergens instead
    assert allergen_conflict(["egg"], {"has_allergens": True, "allergens": []}, "Veggie Curry")[0] == "safe"


def test_menu_as_meal_to_allergens_map():
    recs = meal_records({"menu": {"Vegan Lasagna": ["gluten"], "Fish Pie": {"allergens": ["fish"], "price": 1200}}})
    assert [(r["name"], r["allergens"], r["price"]) for r in recs] == [
        ("Vegan Lasagna", ["gluten"], None), ("Fish Pie", ["fish"], 1200)]


def test_p11_unclear_meal_asks_which_meal_pending_even_without_subscription(env):
    env.world.ticket("T-SWAP-UNCLEAR", "I'd like to swap one of my meals please.", BEFORE, order="O-404")
    env.ticket("T-SWAP-UNCLEAR", order="O-404", now=BEFORE)
    assert changes(env) == []
    assert "which meal" in env.world.replies("T-SWAP-UNCLEAR")[0]
    assert env.world.status("T-SWAP-UNCLEAR") == "pending"


# ---------------------------------------------------------------- C3 -------------------------------
@pytest.mark.parametrize("text", ["My Chicken Curry was missing.",
                                  "The Chicken Curry was spoiled, photo attached."])
def test_c3_day_8_outside_the_window_no_money_open(env, text):
    # delivered Tue 3 Mar; Wed 11 Mar is day 8
    env.world.ticket("T-C3-B8", text, "2026-03-11T10:00:00Z", has_photo=True)
    env.ticket("T-C3-B8", now="2026-03-11T10:00:00Z")
    assert env.world.money_calls() == []
    assert "outside that window" in env.world.replies("T-C3-B8")[0]
    assert env.world.status("T-C3-B8") == "open"


def test_r3_exactly_7x24h_in_window_refunds(env):
    env.world.ticket("T1", "My Chicken Curry was missing.", "2026-03-10T10:00:00Z")
    env.ticket("T1", now="2026-03-10T10:00:00Z")
    assert [m["amount"] for m in env.world.money_calls()] == [1200]


# ---------------------------------------------------------------- P12 late address ------------------
def test_p12_address_after_cutoff_monday_morning_hands_off_says_packed(env):
    env.world.orders["O-1"]["delivery_date"] = "2026-03-10"
    env.world.ticket("T-ADDR-LATE", "Please change my delivery address to 5 New Street, Galway.",
                     "2026-03-09T07:00:00Z")
    env.ticket("T-ADDR-LATE", now="2026-03-09T07:00:00Z")
    assert env.world.mutations("orders_update_address") == []
    assert "packing cutoff" in env.world.replies("T-ADDR-LATE")[0]
    assert env.world.status("T-ADDR-LATE") == "open"


def test_p12_late_address_hands_off_even_when_address_unclear(env):
    env.world.orders["O-1"]["delivery_date"] = "2026-03-10"
    env.world.ticket("T1", "I've moved, can you update my address?", "2026-03-09T07:00:00Z")
    env.ticket("T1", now="2026-03-09T07:00:00Z")
    assert env.world.mutations("orders_update_address") == [] and env.world.status("T1") == "open"
