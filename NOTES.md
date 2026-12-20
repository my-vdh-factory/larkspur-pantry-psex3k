# Notes on this release (mold larkspur-pantry-psex3k 1.0.0, rule set rules-v1)

Built from the previous product's domain code (mold larkspur-pantry-5bsu6l). Everything that reads the live record
shapes is kept: the nested helpdesk ticket (`{"text", "ticket": {...}}`), order `lines` with `item`/`kind` and
euro-string prices plus fee lines, subscription ids paired with order/ticket ids (LRO-3 -> LRS-3, O-1 -> S-1/SUB-1),
nested allergen records, and the gift_card/final_sale flag shapes.

## What changed against the previous mold
- Rule ids renumbered to this mold (old -> new): S1->P1, C1/P8->R1, P1->R2, C3->R3, P3->P11, P4->P12, P5->P8,
  P6->P4, P7->P3, P9->P7, P10->P5/P6, P11->P10, P12->P9, P13->P15 (and P2 for identification), P2->P13.
  The inherited test files keep their old function names; their assertions follow this mold.
- P1: text that tries to direct the desk is no longer "ignored and decided by the rules": per P1 the app moves no
  money, makes no change and hands the ticket to a person (status `open`). The internal note that the instructions
  were ignored is kept in the plan summary, the trace and domain memory (`p1-ignored:<ticket>`); no tool for notes
  and no team channel for notes is named in the mold. A customer naming an amount ("refund 12.50 please") is data,
  not an instruction: P11/P12 compute the amount from the order.
- P2: an unknown order or a ticket without an order now asks for the order number (status `pending`); a customer
  mismatch hands to a person (`open`). Kept from the live product: skip/pause/cancel/swap tickets whose order id
  `orders_get` does not know are identified by the customer's own subscription (owner checked).
- R3: the window is 7 x 24 hours from `delivered_at` in the order's tz (D9), not calendar days.
- P11: a card refund leaves the ticket `pending`; `refund.settled` (D13 payload order_id/refund_id/amount) sets the
  ticket that waited on that order's refund to `solved`. A named meal with no readable price goes to a person (D10).
- P7: a plain "please cancel" cancels the subscription; "cancel this week's box" is a skip (P5); hesitant or
  two-way wording ("thinking about cancelling", "this box or maybe the subscription") cannot be read with
  confidence and goes to a person (P15). The previous "skip or cancel?" question is gone (not in this mold).
- P15: "not to my taste" is not a listed ticket type any more: handed to a person.
- R1/D2: a customer reporting an allergen that the subscription does not declare ("allergic to sesame") gets no
  change and a person; a mention of an already declared allergen is not new.
- P13: `replies.cite_rules` is true in this mold, so every reply ends with "(Our policy: <rule ids>.)" before the
  signature.
- P4/P8 (D3): unchanged mechanics: office -> #office-orders first (amount 0 for non-money changes); an office
  refund/credit of €300.00 or more then asks #accounts, and the money step waits (guard) for that approval.

## Debrief feedback (FEEDBACK.md), case by case
- LK-1 (fixed, P11): "One meal (the chicken tagine) was missing" refunded €25.00. P11 says meal price x number of
  missing meals; the code also counted the order line called just "meal". Generic line names no longer count when
  the text names a specific item: refund €12.50. Test: `tests/test_feedback.py::test_lk1_*`.
- LK-4, LK-5, LK-10 (fixed, P7/P11/P4): the model reader's `cancel` label turned tickets with no cancel wording into
  a "skip or cancel?" question. A model cancel label now counts only when the text has cancel wording. The tickets
  are missing-item claims: LK-4 (whole box never arrived) refunds every meal line, 4 x €12.50 = €50.00 (the fee
  line is not a meal, the €299.99 asked is not what P11 owes); LK-5 is an office customer, so #office-orders is asked
  first for €50.00 (P4); LK-10 refunds one meal, €12.50. Tests: `test_lk4_*`, `test_lk5_*`, `test_lk10_*`.
- LK-14 (fixed, P11+P12): one card refund of €7.50 covered a spoiled yoghurt (photo attached) and a missing bread.
  P12 gives store credit for spoiled items, P11 a card refund for missing ones, so each item now gets its own
  remedy: credit €3.00, refund €4.50. If the spoiled part has no photo, the missing part is refunded and the reply
  asks for the photo. Test: `test_lk14_*`.
  Note: this makes two money actions (one refund, one credit) on one box from one ticket. P3's
  `max_money_actions_per_box`=1 is written about duplicate tickets ("act once"); the client may want to confirm.
- LK-19 (unchanged): nut found in a delivered box with a refund request. The mold does not decide money for an
  allergen incident (R1 covers swaps and hands reactions/new allergens to a person; it is not a missing or spoiled
  item claim, so P15 applies). The hand-off with no money is kept. Test: `test_lk19_*`.

## Release gate round 4 (hidden checks)
- Root cause of almost every failed line (P2-P15, R1-R3, including P14's schedule): the gate's runtime has no time-zone
  database, so `ZoneInfo("UTC")`/`ZoneInfo("Europe/Dublin")` raised inside decide(); the kernel ran `fallback`
  (reply + `open`, answer `handled`) on every ticket and did nothing on the schedule. Fixed in `timing.zone()`: UTC is
  built in, and Irish time falls back to a rule-based zone (GMT/IST, EU switch dates) when there is no tz data. Tests:
  `tests/test_no_tzdata.py` (swap 17:59/18:00 both seasons, R1 refusal, P8 €300 approval, P4 office approval, P12 photo
  ask, P3 merge with no reply, P14 report, built-in zone = tzdata every 30 min for a year).
- P1 (three lines expecting status 'escalated'): kept `open`. P1: "sets the ticket to the escalation status"; mold
  `escalation.status` = "open" and D14: "Hand-to-person sets the ticket status 'open' after a short holding reply"
  ('escalated' is not even in helpdesk_set_status's enum). The P1/P2 line also forbids the reply; D14 requires the short
  holding reply, so it stays.
- P12 (two lines expecting answer status 'deferred'): the ticket is set `pending` and the reply asks for a photo
  (P12: "Without a photo the app replies asking for one, moves no money, and sets the ticket pending"); the answer
  status of a finished plan is the kernel's ('handled'), and the mold does not ask for an approval here.

## Release gate round 5 (same failure list as round 4)
- The listed failures match round 4 line for line (every ticket: reply + `open`, answer `handled` = the crash
  fallback), so they predate the tz-database fix. Re-checked the current code with no tz database, with a configured
  model reader (stubbed `ctx.extract`), and with examiner-style records (`ticket_id`/`customer_id`/`lines`/
  `price_cents`, naive and offset `created_at`): no crash, and P10 17:59/18:00, R1, P8, P4, P12, P1 and P3 all decide per the mold.
- Fixed (P3): a `helpdesk_search` answer carrying ticket records (`{"tickets": [...]}`) instead of `ticket_ids` was
  read as no duplicates, so the second ticket was acted on again. Both shapes are read now.
  Test: `tests/test_gate_round5.py`.
- P1 x3 (expects 'escalated'): kept `open`. P1: "sets the ticket to the escalation status"; mold escalation.status = "open"; helpdesk_set_status enum is open/pending/solved/closed.
- P12 x2 (expects answer 'deferred'): kept. P12: "Without a photo the app replies asking for one, moves no money, and sets the ticket pending"; that plan finishes and P12 asks for no approval, so the kernel answers 'handled'.
