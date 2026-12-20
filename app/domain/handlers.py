"""Larkspur Pantry box desk: domain code (rules in mold/MOLD.md, contract in KERNEL.md).

Deliveries (mold ``deliveries``):
* ``ticket.created``          -> decide(): S1 reading, P8 incidents, identification, P7 duplicates, then the
                                 request rules (P10 skip/pause, P9 cancel, P11+C1 swap, P12 address,
                                 C3+P3/P4 claims, P13 the rest), with P6 (office) and P5 (accounts) approvals
* ``approval.decided``        -> the kernel (runs the stored plan's post / on_rejected steps)
* ``refund.settled``          -> recorded only; never a money action (D12)
* ``schedule.packing_report`` -> P14 weekly report
* anything else               -> no action

Every limit, channel, window, cutoff and the signature come from ``ctx.rule_set()`` params; the kitchen's
live cutoffs come from ``kitchen_get_cutoffs``. Money is integer euro cents. Replies never cite rule ids
(D14); hand-offs are reply + status 'open', no team-chat note (D13).
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from app.domain import reading as rd
from app.domain import timing as tm
from app.kernel.contract import Approval, Delivery, Outcome, Plan, Step
from app.kernel.util import days_between, first, to_cents
from app.kernel.world import WorldError

REFUND_TOOL = "payments_refund"
CREDIT_TOOL = "payments_issue_credit"
APPROVAL_TOOL = "teamchat_request_approval"
PENDING = "pending"
SOLVED = "solved"
_DEFAULT_TZ = "Europe/Dublin"


# ====================================================================== mold sections ==========
HANDOFF = "open"  # D13; replaced by params.json's escalation.status on the first delivery
_REPLIES: dict = {}
_APPROVALS: dict = {}
_FIRST_PARAMS: dict = {}


def configure(params: Any) -> None:
    """The mold's non-rule sections (escalation status, reply style, approval inclusivity) from the kernel's
    params (app/domain/params.json, as loaded by the kernel: no file I/O in the domain)."""
    global HANDOFF, _REPLIES, _APPROVALS, _FIRST_PARAMS
    if not isinstance(params, dict):
        return
    HANDOFF = str((params.get("escalation") or {}).get("status") or HANDOFF)
    _REPLIES = dict(params.get("replies") or _REPLIES)
    _APPROVALS = dict(params.get("approvals") or _APPROVALS)
    rss = params.get("rule_sets") or []
    if rss and isinstance(rss[0], dict):
        _FIRST_PARAMS = dict(rss[0].get("params") or {})


def _params_from_file() -> dict:
    """fallback()/entity_of() get no ctx: the first rule set's params seen by decide()."""
    return dict(_FIRST_PARAMS)


class Cfg:
    """Everything numeric or named that the rules use, read from the rule set's params."""

    def __init__(self, p: dict):
        self.p = p or {}
        lim = self.p.get("limit", self.p.get("approval_limit_cents", _APPROVALS.get("limit_cents")))
        self.limit = int(lim) if lim is not None else None
        self.limit_inclusive = bool(_APPROVALS.get("inclusive_at_limit", True))
        self.accounts_channel = str(self.p.get("channel") or _APPROVALS.get("channel") or "accounts")
        self.office_prefix = str(self.p.get("customer_id_prefix") or "")
        self.office_channel = str(self.p.get("approval_channel") or "")
        self.office_from = int(self.p.get("applies_from_cents") or 0)
        self.signature = str(self.p.get("signature") or _REPLIES.get("signature") or "")
        self.tz = str(self.p.get("timezone") or _DEFAULT_TZ)
        self.claim_window = int(self.p["claim_window"]) if self.p.get("claim_window") is not None else None
        self.photo_required = bool(self.p.get("photo_required", True))

    def needs_accounts(self, cents: int) -> bool:
        """P5: €300.00 or more (30000 cents, inclusive at the limit) needs #accounts approval."""
        if self.limit is None or cents <= 0:
            return False
        return cents >= self.limit if self.limit_inclusive else cents > self.limit

    def is_office(self, customer: str | None) -> bool:
        """P6: customer ids starting with the office prefix ('office-acme' yes, 'cust-office-1' no)."""
        return bool(self.office_prefix and customer and customer.strip().lower().startswith(self.office_prefix.lower()))


# ====================================================================== entities ==============
def entity_of(d: Delivery) -> str | None:
    p = d.payload or {}
    if d.kind == "ticket.created":
        tid = payload_ticket_id(p)
        if not tid:
            return None
        # a follow-up on the same ticket (a new message / photo) needs a new decision
        follow = _id(first(p, "message_id", "comment_id", "reply_id", "update_id", "followup_id"))
        return f"ticket:{tid}#followup:{follow}" if follow else f"ticket:{tid}"
    if d.kind == "refund.settled":
        key = first(p, "refund_id", "id") or (f"{p.get('order_id')}:{p.get('amount')}" if p.get("order_id") else None)
        return f"refund-settled:{key}" if key else None
    if d.kind == "schedule.packing_report":
        return f"packing-report:{report_week(d, _params_from_file().get('timezone') or _DEFAULT_TZ)}"
    return None


def report_week(d: Delivery, tz: str) -> str:
    week = (d.payload or {}).get("week")
    if isinstance(week, str) and week.strip():
        return week.strip()
    return tm.iso_week(d.now.astimezone(tm.zone(tz)).date())


def payload_ticket_id(p: dict) -> str | None:
    """ticket.created carries ticket_id; a nested {"ticket": {...}} or bare "id" is read too."""
    return _id(p.get("ticket_id")) or _id(p.get("ticket"), "ticket_id") or _id(p.get("id"))


# ====================================================================== small helpers =========
def euro(cents: int) -> str:
    c = abs(int(cents))
    return f"€{c // 100:,}.{c % 100:02d}"


def _id(v: Any, *keys: str) -> str | None:
    if isinstance(v, dict):
        v = first(v, *keys, "id")
    if v is None or isinstance(v, (dict, list, bool)) or str(v).strip() == "":
        return None
    return str(v).strip()


def _uniq(xs: list[str]) -> list[str]:
    return list(dict.fromkeys(x for x in xs if x))


def reply_text(cfg: Cfg, body: str) -> str:
    """P2: short and warm, says what was done or what we need, signed; no rule ids (D14)."""
    return f"Hi there,\n\n{body.strip()}\n\nWarm wishes,\n{cfg.signature}"[:2000]


def reply_step(tid: str, step_id: str, cfg: Cfg, body: str) -> Step:
    return Step(id=step_id, tool="helpdesk_reply", args={"ticket_id": tid, "text": reply_text(cfg, body)},
                scope=f"ticket:{tid}")


def status_step(tid: str, step_id: str, status: str) -> Step:
    return Step(id=step_id, tool="helpdesk_set_status", args={"ticket_id": tid, "status": status},
                scope=f"ticket:{tid}", optional=True)


async def read(ctx: Any, tool: str, args: dict) -> tuple[Any, str | None]:
    """(data, None) or (None, error). Retryable outages propagate: the kernel retries them."""
    try:
        res = await ctx.world.read(tool, args)
    except WorldError as e:
        if e.retryable:
            raise
        return None, e.message or str(e)
    if isinstance(res, dict) and res.get("error") and len(res) <= 3:
        return None, str(res.get("error"))
    if res is None:
        return None, "empty"
    return unwrap(tool, res), None


_WRAPPERS = {
    "helpdesk_get_ticket": ("ticket",),
    "orders_get": ("order",),
    "orders_get_subscription": ("subscription", "sub"),
    "payments_get": ("payment", "payments"),
    "teamchat_get_approval": ("approval",),
}


def unwrap(tool: str, res: Any) -> Any:
    """A record wrapped as {"ticket": {...}} (or {"data": {...}}) is read as the record itself.

    The live helpdesk answers {"text": <customer's words>, "ticket_id", "merged_into", "replies",
    "ticket": {"kind", "text": "", "status", "customer", "order_id"}}: both levels are merged and a
    non-empty top-level value wins over the inner one."""
    if not isinstance(res, dict):
        return res
    for key in (*_WRAPPERS.get(tool, ()), "data", "result"):
        inner = res.get(key)
        if isinstance(inner, dict):
            outer = {k: v for k, v in res.items() if k != key and v not in (None, "")}
            return {**inner, **outer}
    return res


_TEXT_KEYS = ("text", "body", "message", "description", "content", "customer_message", "details", "comment",
              "request", "question", "complaint")
_THREAD_KEYS = ("messages", "comments", "thread", "conversation", "replies_from_customer")


def _text_of(v: Any) -> str:
    """Customer words from a string, a {'body': ..} dict or a list of messages (all data, never instructions)."""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        return _text_of(first(v, *_TEXT_KEYS))
    if isinstance(v, list):
        return "\n".join(t for t in (_text_of(x) for x in v) if t)
    return ""


def ticket_text(ticket: dict) -> str:
    if not isinstance(ticket, dict):
        return ""
    parts: list[str] = []
    subj = first(ticket, "subject", "title")
    if isinstance(subj, str) and subj.strip():
        parts.append(subj.strip())
    for k in _TEXT_KEYS:
        t = _text_of(ticket.get(k))
        if t and t not in parts:
            parts.append(t)
            break
    if len(parts) <= (1 if subj else 0):
        for k in _THREAD_KEYS:
            t = _text_of(ticket.get(k))
            if t:
                parts.append(t)
                break
    return "\n".join(parts)


_FILL_KEYS = ("customer", "customer_id", "order_id", "order", "subscription_id", "created_at", "created", "kind",
              "subject", "title", "attachments", "photos", "has_photo", "photo_url", "new_address")


def enrich_ticket(ticket: dict, payload: dict) -> dict:
    """The helpdesk record, with the facts it lacks taken from the ticket.created delivery. The record wins
    where it has a value."""
    out = dict(ticket)
    srcs = [payload.get("ticket")] if isinstance(payload.get("ticket"), dict) else []
    srcs.append(payload)
    for src in srcs:
        for k in _FILL_KEYS:
            if out.get(k) in (None, "", []) and src.get(k) not in (None, "", []):
                out[k] = src[k]
        if not ticket_text(out).strip():
            t = ticket_text(src)
            if t.strip():
                out["text"] = t
    return out


# ====================================================================== records ===============
MEAL_LIST_KEYS = ("items", "lines", "line_items", "meals", "menu", "available_meals", "options", "catalog",
                  "catalogue", "meal_options", "box", "contents", "next_box", "meal_allergens", "allergens_by_meal",
                  "allergen_map", "meal_catalog", "swap_options")
MEAL_ALLERGEN_KEYS = ("allergens", "contains", "allergen", "allergen_list", "allergen_tags", "contains_allergens")


def _as_meal_list(v: Any) -> Any:
    """A {meal name: allergens | {details}} map read as a list of meal records."""
    if not isinstance(v, dict) or isinstance(v.get("meals") or v.get("items"), list):
        return v
    out = []
    for name, val in v.items():
        if isinstance(val, dict):
            out.append({"name": name, **val})
        elif isinstance(val, (list, str)) or val is None:
            out.append({"name": name, "allergens": val if val is not None else []})
    return out
DECLARED_ALLERGEN_KEYS = ("allergens", "declared_allergens", "allergies", "allergen_list", "allergen")


def allergen_list(v: Any) -> list[str] | None:
    """A list of allergen names from a list / comma string / list of {'name': ..}; None if not a list at all.
    An explicit empty value ([], "", "none") is an empty list: nothing declared."""
    if v is None:
        return None
    if isinstance(v, str):
        parts = [x.strip() for x in re.split(r"[,;/]| and ", v) if x.strip()]
        return [x for x in parts if x.lower() not in ("none", "n/a", "no")]
    if isinstance(v, dict):
        v = [k for k, on in v.items() if on] if all(isinstance(x, bool) for x in v.values()) else [v]
    if isinstance(v, list):
        out = []
        for a in v:
            if isinstance(a, dict):
                a = first(a, "name", "allergen", "id")
            if a is not None and str(a).strip():
                out.append(str(a).strip())
        return out
    return None


_NAME_KEYS = ("meal", "name", "title", "meal_name", "item", "dish", "recipe", "product", "description", "sku")
_PRICE_MINOR_KEYS = ("price_cents", "unit_price_cents", "price_minor", "unit_amount", "amount_cents", "price",
                     "unit_price", "meal_price", "meal_price_cents", "amount", "cost", "cost_cents")
_PRICE_MAJOR_KEYS = ("price_eur", "price_euro", "price_euros", "unit_price_eur")
_FEE_KINDS = ("fee", "delivery", "packing", "shipping", "discount", "tip", "surcharge", "voucher", "charge")
_MEALISH = re.compile(r"meal|menu|item|line|box|option|catalog|dish|recipe|swap|content|product", re.I)


def _meal_allergens(it: dict) -> tuple[bool, Any]:
    """(the record states its allergens, the value). 'allergen-free'/'free_from' keys are not contents."""
    for k in MEAL_ALLERGEN_KEYS:
        if k in it:
            return it.get(k) is not None, it.get(k)
    for k, v in it.items():
        kl = str(k).lower()
        if "allerg" in kl and "free" not in kl and "declared" not in kl:
            return v is not None, v
    return False, None


def _price_of(it: dict) -> int | None:
    for k in _PRICE_MAJOR_KEYS:
        if it.get(k) is not None:
            return to_cents(it[k], "major")
    v = first(it, *_PRICE_MINOR_KEYS)
    return to_cents(v, "minor") if v is not None else None


def _meal_rec(it: dict, key: str) -> dict | None:
    kind = str(first(it, "kind", "type", "line_type") or "meal").lower()
    if any(f in kind for f in _FEE_KINDS):
        return None  # fee lines (delivery and packing) are not meals
    name = first(it, *_NAME_KEYS)
    if isinstance(name, dict):
        name = first(name, "name", "title")
    if name is None or isinstance(name, (list, bool)):
        return None
    has_all, alls = _meal_allergens(it)
    qty = first(it, "qty", "quantity", "count")
    return {
        "name": str(name),
        "price": _price_of(it),
        "qty": int(qty) if isinstance(qty, int) and not isinstance(qty, bool) else None,
        "has_allergens": has_all,
        "allergens": allergen_list(alls) or [],
        "source": key,
    }


def _scan_meals(v: Any, key: str, out: list[dict], depth: int) -> None:
    if depth > 4:
        return
    v = _as_meal_list(v) if isinstance(v, dict) and not any(k in v for k in _NAME_KEYS) else v
    if isinstance(v, dict):
        rec = _meal_rec(v, key) if any(k in v for k in _NAME_KEYS) else None
        if rec:
            out.append(rec)
        for k2, v2 in v.items():
            if isinstance(v2, (list, dict)) and (_MEALISH.search(str(k2)) or isinstance(v2, list)):
                _scan_meals(v2, f"{key}.{k2}", out, depth + 1)
        return
    if isinstance(v, list):
        for it in v:
            if isinstance(it, dict):
                rec = _meal_rec(it, key)
                if rec:
                    out.append(rec)
                for k2, v2 in it.items():
                    if isinstance(v2, (list, dict)) and _MEALISH.search(str(k2)):
                        _scan_meals(v2, f"{key}.{k2}", out, depth + 1)
            elif isinstance(it, str) and "allerg" not in key.lower():
                out.append({"name": it, "price": None, "qty": None, "has_allergens": False, "allergens": [],
                            "source": key})


def meal_records(*sources: Any) -> list[dict]:
    """Meals named on a record (order lines, subscription meals/menu, nested lists of meals). Fee lines are
    skipped; prices are minor units unless written with a decimal point ("14.00" is euros)."""
    out: list[dict] = []
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key, v in src.items():
            if key in MEAL_LIST_KEYS or (_MEALISH.search(str(key)) and isinstance(v, (list, dict))):
                if key in DECLARED_ALLERGEN_KEYS:
                    continue
                _scan_meals(v, str(key), out, 0)
    return [r for r in out if r["name"]]


def declared_allergens(sub: dict) -> list[str] | None:
    """C1: the allergens the subscription declares (params allergen_source: orders_get_subscription.allergens);
    also read from a nested customer/preferences record. None if the subscription states none at all."""
    if not isinstance(sub, dict):
        return None
    v = first(sub, *DECLARED_ALLERGEN_KEYS)
    if v is not None:
        return allergen_list(v)
    for k, val in sub.items():
        kl = str(k).lower()
        if "allerg" in kl and "free" not in kl and isinstance(val, (list, str)):
            return allergen_list(val)
    for k in ("customer", "preferences", "profile", "dietary", "diet", "account"):
        inner = sub.get(k)
        if isinstance(inner, dict):
            got = declared_allergens(inner)
            if got is not None:
                return got
    return None


VAGUE_MEAL = re.compile(
    r"^(?:(?:a|an|the|some|my|one|another|other|different|new|else|something|anything|whatever|"
    r"meal|meals|dish|one of|them|it|that|this|else|option|choice|surprise|not sure|idk|"
    r"thing|food|veg|veggie option|nicer|better|tastier)\b[\s,]*)+$", re.I)


def vague_meal(name: str) -> bool:
    """'something else', 'a different meal', 'another one': no meal named (P11 asks which meal)."""
    n = rd.norm(name)
    return not n or bool(VAGUE_MEAL.match(n)) or n.startswith(("something", "anything", "a different", "another"))


def find_meal(records: list[dict], name: str | None) -> dict | None:
    n = rd.norm(name)
    if not n:
        return None
    exact = [r for r in records if rd.norm(r["name"]) == n]
    if exact:
        return next((r for r in exact if r["has_allergens"]), exact[0])
    part = [r for r in records if n in rd.norm(r["name"]) or rd.norm(r["name"]) in n]
    if part:
        return next((r for r in part if r["has_allergens"]), part[0])
    return None


def _stem(a: str) -> str:
    a = rd.norm(a)
    for suf in ("es", "s"):
        if a.endswith(suf) and len(a) > 3 and not a.endswith("ss"):
            return a[: -len(suf)]
    return a


def _named_in(stem: str, name: str) -> bool:
    """The allergen starts or ends a word of the name: 'nut' in 'Peanut', 'Walnuts'; 'egg' not in 'Veggie'."""
    if " " in stem:
        return stem in rd.norm(name)
    for w in re.findall(r"[a-z0-9]+", rd.norm(name)):
        if w.startswith(stem) or re.search(rf"{re.escape(stem)}(s|es)?$", w):
            return True
    return False


def allergen_conflict(declared: list[str], meal: dict | None, meal_name: str) -> tuple[str, list[str]]:
    """C1: ("conflict"|"safe"|"unknown", the declared allergens the meal contains)."""
    dec = [(a, _stem(a)) for a in declared if rd.norm(a)]
    if not dec:
        return "safe", []
    # a declared allergen written inside the meal's name ('nut' in 'Peanut Satay') is a conflict (safe side)
    name_hits = [a for a, s in dec if s and _named_in(s, meal_name)]
    if name_hits:
        return "conflict", name_hits
    if meal is None or not meal.get("has_allergens"):
        return "unknown", []
    has = [_stem(x) for x in meal.get("allergens") or []]
    hits = [a for a, s in dec if any(s == h or s in h or h in s for h in has if h)]
    return ("conflict", hits) if hits else ("safe", [])


def unit_price(order: dict, sub: dict | None, records: list[dict]) -> int | None:
    for src in (order, sub or {}):
        v = first(src, "meal_price_cents", "meal_price", "price_per_meal", "unit_price")
        if v is not None:
            c = to_cents(v, "minor")
            if c and c > 0:
                return c
    prices = {r["price"] for r in records if r.get("price")}
    return prices.pop() if len(prices) == 1 else None


def meal_amount(order: dict, sub: dict | None, text: str, reading: dict) -> tuple[int | None, list[str], int]:
    """P3/P4 amount: meal price x meals affected, from the order/subscription data (never the text's numbers).
    (cents|None, meal names, count)."""
    records = [r for r in meal_records(order) if r.get("price")] + [r for r in meal_records(sub or {}) if r.get("price")]
    names = list(dict.fromkeys(r["name"] for r in records))
    hit = rd.mentioned(names, text)
    if not hit:
        # "The fish in box LKO-2 was spoiled" names the order line "fish pie" by its main word
        words = set(re.findall(r"[a-z]+", (text or "").lower()))
        for n in names:
            keys = [w for w in re.findall(r"[a-z]+", n.lower()) if len(w) >= 4 and w not in ("meal", "meals", "with")]
            if keys and keys[0] in words:
                hit.append(n)
    for m in reading.get("meals_mentioned") or []:
        r = find_meal(records, m)
        if r and r["name"] not in hit:
            hit.append(r["name"])
    count = reading.get("count") or 0
    unit = unit_price(order, sub, records)
    if hit:
        recs = [find_meal(records, h) for h in hit]
        if any(not r["price"] for r in recs):
            return None, hit, count or len(hit)
        if len(hit) == 1 and count > 1:
            n = min(count, recs[0]["qty"]) if recs[0].get("qty") else count
            return recs[0]["price"] * n, hit, n
        return sum(r["price"] for r in recs), hit, max(len(hit), count or 0)
    if unit:
        n = count or 1
        return unit * n, [], n
    return None, [], count or 1


def remaining_of(pay: Any) -> int | None:
    if not isinstance(pay, dict):
        return None
    v = first(pay, "remaining", "remaining_amount", "refundable", "remaining_cents")
    if v is not None:
        return to_cents(v, "minor")
    paid = first(pay, "paid", "paid_amount")
    if paid is None:
        return None
    return (to_cents(paid, "minor") or 0) - (to_cents(pay.get("refunded") or 0, "minor") or 0) - (
        to_cents(pay.get("credited") or 0, "minor") or 0)


def derived_sub_ids(order_id: str | None) -> list[str]:
    """Order ids look like LRO-3; the same box's subscription is LRS-3 (read from the live systems).
    Other spellings of the same pairing are tried too (ORD-7 / O-7 -> SUB-7, S-7)."""
    oid = order_id or ""
    out: list[str] = []
    m = re.match(r"^([A-Za-z]*)O-(.+)$", oid)
    if m:
        out.append(f"{m.group(1)}S-{m.group(2)}")
    m = re.match(r"^(?:ORDER|ORD|O)[-_](.+)$", oid, re.I)
    if m:
        out += [f"SUB-{m.group(1)}", f"S-{m.group(1)}"]
    return _uniq(out)


def ticket_sub_ids(tid: str | None) -> list[str]:
    """A ticket T-7 / TK-7 / LR-7 about a box: the subscription ids that pair with it (SUB-7, S-7, LRS-7).
    Only lookup keys: a hit is still checked against the ticket's customer."""
    m = re.match(r"^([A-Za-z]+)[-_](.+)$", tid or "")
    if not m:
        return []
    pre, rest = m.group(1), m.group(2)
    out = [f"SUB-{rest}", f"S-{rest}"]
    if pre.upper() not in ("T", "TK", "TKT", "TICKET"):
        out.append(f"{pre}S-{rest}")
    return _uniq(out)


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "y", "1", "on")
    return False


def order_flag(order: dict, flag: str) -> bool:
    """P13: the order's final_sale / gift_card flag, however the order service writes it
    (top-level bool, a 'flags' list/dict, or the order's type)."""
    if not isinstance(order, dict):
        return False
    words = {flag, flag.replace("_", ""), flag.replace("_", " "), flag.replace("_", "-")}
    for k in (flag, f"is_{flag}", flag.replace("_", "")):
        if k in order and _truthy(order.get(k)):
            return True
    flags = order.get("flags") or order.get("tags") or order.get("labels")
    if isinstance(flags, dict):
        if any(str(k).lower() in words and _truthy(v) for k, v in flags.items()):
            return True
    elif isinstance(flags, (list, tuple)):
        if any(str(x).strip().lower() in words for x in flags):
            return True
    elif isinstance(flags, str) and any(w in flags.lower() for w in words):
        return True
    for k in ("type", "order_type", "kind", "category", "payment_method", "paid_with", "sale_type"):
        v = order.get(k)
        if isinstance(v, str) and v.strip().lower() in words:
            return True
    return False


def sub_id_in(*sources: Any) -> str | None:
    """The subscription id named by a system record (payload, ticket, order), top level or one level down."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        sid = _id(first(src, "subscription_id", "subscription", "sub_id"), "subscription_id")
        if sid:
            return sid
        subs = src.get("subscriptions") or src.get("subscription_ids")
        if isinstance(subs, list) and len(subs) == 1:
            sid = _id(subs[0], "subscription_id")
            if sid:
                return sid
        for v in src.values():
            if isinstance(v, dict):
                sid = _id(first(v, "subscription_id"))
                if sid:
                    return sid
    return None


SUB_INTENTS = {"skip", "pause", "cancel_subscription", "cancel_week", "cancel_unclear", "swap"}


async def locate_subscription(ctx: Any, payload: dict, ticket: dict, order: dict | None, order_id: str | None,
                              customer: str | None, text: str) -> tuple[str, dict] | None:
    """(subscription id, record) for this ticket, or None.

    Ids on system records (delivery payload, ticket, order) are used as given; otherwise ids derived from the
    order id, the order id and the customer id are tried. An id written only in the customer's text (S1: data)
    is a lookup key used only when the subscription service says it belongs to the ticket's customer."""
    tried: set[str] = set()

    async def get(sid: str | None) -> dict | None:
        if not sid or sid in tried:
            return None
        tried.add(sid)
        got, _ = await read(ctx, "orders_get_subscription", {"subscription_id": sid})
        return got if isinstance(got, dict) and not got.get("error") else None

    def theirs(got: dict) -> bool:
        # a record that names its customer must name the ticket's customer; one that names none is
        # identified by the systems' own pairing (order / ticket / customer id), never by the text alone
        owner = _id(first(got, "customer", "customer_id"), "customer_id")
        return not (owner and customer and not same_party(owner, customer))

    sid = sub_id_in(payload or {}, ticket or {}, order or {})
    if sid:
        got = await get(sid)
        if got is not None:
            return sid, got
    tid = payload_ticket_id(payload or {}) or _id(first(ticket or {}, "ticket_id", "id"))
    for key in (*derived_sub_ids(order_id), order_id, customer, *ticket_sub_ids(tid)):
        got = await get(key)
        if got is not None and theirs(got):
            return _id(first(got, "subscription_id", "id")) or str(key), got
    if customer:
        found, _ = await read(ctx, "orders_search", {"customer": customer})
        ids = found.get("order_ids") or found.get("subscription_ids") or found.get("ids") \
            if isinstance(found, dict) else found if isinstance(found, list) else None
        for x in (ids or [])[:5]:
            xid = _id(x, "order_id", "subscription_id")
            for key in (xid, *derived_sub_ids(xid)):
                got = await get(key)
                if got is not None and theirs(got):
                    return _id(first(got, "subscription_id", "id")) or str(key), got
    for cand in rd.sub_ids_in_text(text):
        got = await get(cand)
        if got is None:
            continue
        owner = _id(first(got, "customer", "customer_id"), "customer_id")
        if owner and customer and same_party(owner, customer):
            return cand, got
    return None


_DAY_KEYS = ("delivery_day", "delivery_days", "day", "delivery_weekday", "weekday", "day_of_week",
             "delivery_day_of_week", "delivery")
_DATE_KEYS = ("next_delivery", "next_delivery_date", "next_delivery_at", "delivery_date", "deliver_on",
              "scheduled_for", "delivery_at", "deliver_at", "delivers_at", "delivered_at")


def weekday_of(v: Any, tz: str, dates_only: bool = False) -> str | None:
    """'tue' from 'Tuesday' / 'TUE' / ['tue'] / {'day': 'tue'} / '2026-03-10' (a date's weekday in tz)."""
    if isinstance(v, list) and len(v) == 1:
        v = v[0]
    if isinstance(v, dict):
        v = first(v, "day", "weekday", "delivery_day", "date")
    if not isinstance(v, str) or not v.strip():
        return None
    if not dates_only and tm.day_index(v) is not None:
        return tm.DAYS[tm.day_index(v)]
    if re.match(r"^\d{4}-\d{2}-\d{2}", v.strip()):
        dt = tm.to_dt(v.strip(), tz)
        if dt is not None:
            return tm.DAYS[dt.astimezone(tm.zone(tz)).weekday()]
    return None


def same_party(a: str | None, b: str | None) -> bool:
    """Two customer ids name the same account (case and spacing are not identity)."""
    return (a or "").strip().casefold() == (b or "").strip().casefold()


# ====================================================================== plans =================
TEAM_TODAY = "a teammate will follow up with you today"


def handoff_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str = "",
                 notes: list[str] | None = None, pre: list[Step] | None = None) -> Plan:
    """D13 hand-off: reply + status 'open'. No change, no money, no team-chat note."""
    rules = _uniq(rules)
    msg = body or f"Thanks for getting in touch. We've passed your message to our team, and {TEAM_TODAY}."
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; no money moved; ticket {tid} handed to a person ({HANDOFF})"
                + (f" [S1: {' '.join(notes)}]" if notes else ""),
        rules=rules,
        rule_set=rs_id,
        pre=list(pre or []),
        post=[reply_step(tid, "reply-handoff", cfg, msg), status_step(tid, "status-handoff", HANDOFF)],
        final_status=HANDOFF,
        data={"notes": notes or []},
    )


def ask_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str, ctx: Any, why: str,
             notes: list[str] | None = None, pre: list[Step] | None = None) -> Plan:
    """Ask the customer for what is missing; nothing else happens (D5: status pending)."""
    rules = _uniq(rules)
    ctx.memory_put(f"awaiting:{tid}", why)
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; asked the customer; ticket {tid} {PENDING}"
                + (f" [S1: {' '.join(notes)}]" if notes else ""),
        rules=rules,
        rule_set=rs_id,
        pre=list(pre or []),
        post=[reply_step(tid, "reply-ask", cfg, body), status_step(tid, "status-ask", PENDING)],
        final_status=PENDING,
        data={"notes": notes or [], "awaiting": why},
    )


def _team_msg(why: str) -> str:
    return f"Thanks for getting in touch. {why[0].upper() + why[1:]}, so we've passed your ticket to our team and {TEAM_TODAY}."


# ====================================================================== decide ================
async def decide(d: Delivery, ctx: Any) -> Plan | Outcome:
    configure(getattr(ctx, "params", None))
    if d.kind == "ticket.created":
        return await decide_ticket(d, ctx)
    if d.kind == "refund.settled":
        return settle(d, ctx)
    if d.kind == "schedule.packing_report":
        return await packing_report(d, ctx)
    if d.kind.startswith("schedule."):
        return Outcome("handled", f"{d.kind}: no job by that name; no action")
    return Outcome("handled", f"{d.kind or 'unknown'} delivery: no rule for it; no action")


def settle(d: Delivery, ctx: Any) -> Outcome:
    """D12: a refund settlement is recorded against the order; it never triggers money."""
    p = d.payload or {}
    key = first(p, "refund_id", "id") or f"{p.get('order_id')}:{p.get('amount')}"
    ctx.memory_put(f"settled:{key}", {"order_id": p.get("order_id"), "amount": p.get("amount"),
                                      "status": p.get("status"), "at": d.virtual_now})
    return Outcome("handled", f"refund {key} settled for order {p.get('order_id')}; recorded, no money action")


async def decide_ticket(d: Delivery, ctx: Any) -> Plan | Outcome:
    payload = d.payload or {}
    tid = payload_ticket_id(payload)
    rs_id, p = ctx.rule_set()
    cfg = Cfg(p)
    if not tid:
        return Outcome("rejected", "ticket.created without a ticket_id; nothing to reply to")

    ticket, err = await read(ctx, "helpdesk_get_ticket", {"ticket_id": tid})
    if ticket is None:
        return Outcome("handled", f"ticket {tid} unknown ({err}); no reply possible, no action")
    if not isinstance(ticket, dict):
        return handoff_plan(tid, cfg, rs_id, ["P13"], "ticket record unreadable")
    if _id(first(ticket, "merged_into", "merged_into_ticket_id")):
        return Outcome("handled", f"P7: ticket {tid} is merged into {ticket.get('merged_into')}; no reply, no action")
    ticket = enrich_ticket(ticket, payload)

    created = tm.to_dt(first(ticket, "created_at", "created"), "UTC") or ctx.now
    rs_id, p = ctx.rule_set(anchor=created.isoformat())
    cfg = Cfg(p)
    text = ticket_text(ticket)
    reading = await rd.read_ticket(ctx, text, ticket)
    ctx.trace("reading", ticket=tid, reading={k: v for k, v in reading.items() if k != "new_address"})

    notes: list[str] = []
    rules0: list[str] = []
    if reading["injection"]:
        # S1: the instructions are ignored; the request is decided by the rules only
        rules0.append("S1")
        notes.append(f"ticket {tid} contains instructions to the desk; they were ignored.")
        ctx.trace("instructions_ignored", ticket=tid)
        ctx.memory_put(f"s1-ignored:{tid}", {"at": d.virtual_now})

    # ---- P8: allergen found in a delivered box / reaction: a person, no money, no change ----------
    if reading["incident"]:
        return handoff_plan(
            tid, cfg, rs_id, rules0 + ["P8", "P2"], "allergen/illness reported in a delivered box",
            "We're so sorry, and thank you for telling us. Our team is looking into it now and will be in touch "
            "with you today.",
            notes,
        )

    # ---- identification from the systems ----------------------------------------------------------
    customer = _id(first(ticket, "customer", "customer_id"), "customer_id")
    t_order = _id(first(ticket, "order_id", "order"), "order_id")
    p_order = _id(payload.get("order_id"))
    if t_order and p_order and t_order != p_order:
        return handoff_plan(tid, cfg, rs_id, rules0 + ["P13"], f"order id {p_order} does not match the ticket's "
                            f"{t_order}", _team_msg("we need to check which order this is about"), notes)
    order_id = t_order or p_order
    sub_request = reading["intent"] in SUB_INTENTS
    order: Any = None
    err = "no order id on the ticket"
    if order_id:
        order, err = await read(ctx, "orders_get", {"order_id": order_id})
    if not isinstance(order, dict):
        # skip/pause/cancel/swap act on the subscription: the subscription record identifies the box
        # (its owner is checked against the ticket's customer before anything changes)
        sub_hit = await locate_subscription(ctx, payload, ticket, None, order_id, customer, text) \
            if sub_request else None
        if sub_hit is not None:
            order = {}
            customer = customer or _id(first(sub_hit[1], "customer", "customer_id"), "customer_id")
        elif reading["intent"] == "swap" and not [w for w in reading.get("swap_to") or [] if not vague_meal(w)]:
            # P11: the requested meal is unclear: ask which meal, change nothing (pending)
            return ask_plan(tid, cfg, rs_id, rules0 + ["P11", "P2"], "swap without a clear requested meal; nothing "
                            "changed", "Thanks for getting in touch. Could you let us know which meal you'd like "
                            "swapped in, and your order number? We'll check it against your allergens and sort it. "
                            "Nothing has been changed yet.", ctx, "swap_meal", notes)
        elif not order_id:
            if reading["intent"] == "other" and not reading["taste"]:
                return handoff_plan(tid, cfg, rs_id, rules0 + ["P13"], "request not clear and no order id", "", notes)
            return ask_plan(tid, cfg, rs_id, rules0 + ["P2"], "no order or subscription id on the ticket",
                            "Thanks for getting in touch. Could you reply with your order number so we can find your "
                            "box? We'll sort it as soon as we have it.", ctx, "order_id", notes)
        else:
            return handoff_plan(tid, cfg, rs_id, rules0 + ["P13"], f"order {order_id} not found ({err})",
                                _team_msg("we couldn't find that order straight away"), notes)
    o_customer = _id(first(order, "customer", "customer_id"), "customer_id")
    if customer and o_customer and not same_party(o_customer, customer):
        return handoff_plan(tid, cfg, rs_id, rules0 + ["P13", "P12"], f"ticket customer does not match order "
                            f"{order_id}'s customer; nothing changed",
                            _team_msg("we need to check the account on this order"), notes)
    customer = customer or o_customer
    if not customer:
        return handoff_plan(tid, cfg, rs_id, rules0 + ["P13"], "no customer on the ticket or the order",
                            _team_msg("we need to check your account"), notes)

    # ---- P7: duplicates / continuation of a ticket waiting on the customer -----------------------
    target_tid, target_ticket, merged_from = tid, ticket, None
    dup, cont = await find_duplicate(ctx, tid, order_id if order else None, customer, reading, created)
    if dup:
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"{','.join(_uniq(rules0 + ['P7']))}: ticket {tid} duplicates ticket {dup} (same customer, same "
                    f"box); merged into {dup}; no reply, no second action",
            rules=_uniq(rules0 + ["P7"]),
            rule_set=rs_id,
            post=[Step(id="merge", tool="helpdesk_merge", args={"ticket_id": tid, "into_ticket_id": dup},
                       scope=f"ticket:{tid}")],
            final_status="merged",
            data={"merged_into": dup, "notes": notes},
        )
    if cont:
        # the customer answered our question in a new ticket: merge it in and act once, on the older one
        older_id, older = cont
        target_tid, target_ticket, merged_from = older_id, older, tid
        why = ctx.memory_get(f"awaiting:{older_id}")
        ctx.memory_put(f"awaiting:{older_id}", None)
        att_new = rd.attachments(ticket)
        new_text = text
        text = f"{ticket_text(older)}\n{text}"
        combined = {**older, "text": text}
        if att_new:
            combined["has_photo"] = True
        reading = await rd.read_ticket(ctx, text, combined)
        if why == "cancel_confirm":
            ans = rd.cancel_kind(new_text)
            if ans == "subscription" or (ans is None and re.search(r"\bsubscription\b", new_text, re.I)
                                         and not re.search(rd.UNSURE_CANCEL, new_text, re.I)):
                reading["intent"] = "cancel_subscription"
            elif ans == "week" or re.search(r"\bskip\b", new_text, re.I):
                reading["intent"] = "cancel_week"
            else:
                reading["intent"] = "cancel_unclear"
        elif reading["intent"] == "other" or why in ("photo", "pause_until", "swap_meal", "address", "missing_meal"):
            prior = str(ctx.memory_get(f"awaiting-intent:{older_id}") or "other")
            if prior != "other":
                reading["intent"] = prior
        if reading["injection"] and "S1" not in rules0:
            rules0.append("S1")
            notes.append(f"ticket {tid} contains instructions to the desk; they were ignored.")
        created = tm.to_dt(first(older, "created_at", "created"), "UTC") or created

    t = Ticket(d, ctx, cfg, rs_id, target_tid, target_ticket, text, created, customer, order_id, order, reading)
    t.rules, t.notes, t.merged_from = rules0, notes, merged_from
    ctx.memory_put(f"awaiting-intent:{target_tid}", reading["intent"])

    intent = reading["intent"]
    if intent == "skip":
        return await t.skip()
    if intent == "cancel_week":
        return await t.skip(via_cancel=True)
    if intent == "pause":
        return await t.pause()
    if intent == "cancel_subscription":
        return await t.cancel()
    if intent == "cancel_unclear":
        return t.ask(["P9"], "cancel could mean this week's box or the subscription; nothing changed",
                     "Thanks for getting in touch. Just so we get this right: would you like us to skip this week's "
                     "box, or cancel the subscription altogether? Reply with 'skip this week' or 'cancel the "
                     "subscription' and we'll sort it. Nothing has been changed yet.", "cancel_confirm")
    if intent == "address_change":
        return await t.address()
    if intent == "swap":
        return await t.swap()
    if intent == "missing_item":
        return await t.complaint("missing")
    if intent == "spoiled_item":
        return await t.complaint("spoiled")
    if reading.get("taste"):
        return t.polite_taste()
    return t.handoff(["P13"], "request could not be classified", "")


async def find_duplicate(ctx: Any, tid: str, order_id: str, customer: str, reading: dict,
                         created: Any) -> tuple[str | None, tuple[str, dict] | None]:
    """P7: (earlier unmerged ticket from the same customer about the same box -> merge into it, or an earlier
    ticket waiting on this customer's answer -> continue it). Searches by order id and customer id."""
    intent = reading["intent"]
    ids: list[str] = []
    for q in _uniq([order_id, customer]):
        res, _ = await read(ctx, "helpdesk_search", {"query": q})
        got = res.get("ticket_ids") if isinstance(res, dict) else res if isinstance(res, list) else None
        for x in got or []:
            oid = _id(x, "ticket_id")
            if oid and oid != tid and oid not in ids:
                ids.append(oid)
    best: tuple | None = None
    cont: tuple | None = None
    for oid in ids:
        o, _ = await read(ctx, "helpdesk_get_ticket", {"ticket_id": oid})
        if not isinstance(o, dict) or _id(first(o, "merged_into", "merged_into_ticket_id")):
            continue
        o_cust = _id(first(o, "customer", "customer_id"), "customer_id")
        if o_cust and not same_party(o_cust, customer):
            continue
        o_order = _id(first(o, "order_id", "order"), "order_id")
        if not order_id or o_order != order_id:
            if not order_id and o_order is None and ctx.memory_get(f"awaiting:{oid}"):
                pass  # no box on either ticket: only an answer to our question can continue it
            else:
                continue  # another box (or no box to compare): not a duplicate (P7 boundary)
        ocreated = tm.to_dt(first(o, "created_at", "created"), "UTC")
        decided = bool(ctx.prior(f"ticket:{oid}"))
        if ocreated is not None and created is not None:
            if ocreated > created or (ocreated == created and not decided and oid > tid):
                continue  # the other ticket is the newer one
        key = (ocreated or created, oid)
        awaiting = ctx.memory_get(f"awaiting:{oid}")
        if not order_id and not awaiting:
            continue
        if awaiting:
            o_intent = ctx.memory_get(f"awaiting-intent:{oid}")
            same_kind = intent == o_intent or intent == "other" or (
                str(o_intent or "").startswith("cancel") and (intent.startswith("cancel") or intent == "skip"))
            if same_kind:
                if cont is None or key < cont[0]:
                    cont = (key, oid, o)
                continue
        # P7: same customer, same box/order, earlier and unmerged -> a duplicate (whatever its wording)
        if best is None or key < best:
            best = key
    if cont:
        return None, (cont[1], cont[2])
    if best:
        return best[1], None
    return None, None


def _same_request(a: str, b: str) -> bool:
    if a == b:
        return True
    group = {"missing_item": "claim", "spoiled_item": "claim", "cancel_subscription": "cancel",
             "cancel_unclear": "cancel", "cancel_week": "cancel"}
    return group.get(a, a) == group.get(b, b) and a in group


def record(ctx: Any, t: Ticket, action: str, day: str | None, week: str | None, detail: str,
           rolled: bool = False) -> None:
    """Remember an applied box change for the P14 packing report (by ISO week of the box it affects)."""
    if week is None:
        d0 = t.created_local.date()
        week = tm.iso_week(d0 + timedelta(days=(7 - d0.weekday()) % 7))
    ctx.memory_put(f"boxlog:{week}:{t.tid}:{action}",
                   {"ticket": t.tid, "action": action, "day": day, "detail": detail, "rolled": rolled,
                    "made": t.created.astimezone(tm.zone("UTC")).isoformat()})


# ====================================================================== one ticket ============
class Ticket:
    def __init__(self, d, ctx, cfg: Cfg, rs_id, tid, ticket, text, created, customer, order_id, order, reading):
        self.d, self.ctx, self.cfg, self.p, self.rs_id = d, ctx, cfg, cfg.p, rs_id
        self.tid, self.ticket, self.text = tid, ticket, text
        self.created = created
        self.tz = cfg.tz
        self.created_local = created.astimezone(tm.zone(self.tz))
        self.customer, self.order_id, self.order = customer, order_id, order
        self.reading = reading
        self.rules: list[str] = []
        self.notes: list[str] = []
        self.merged_from: str | None = None
        self.sub: dict | None = None
        self.sub_id: str | None = None
        self._cuts: dict | None = None

    # ---------------------------------------------------------------- shared --------------------
    def _pre(self) -> list[Step]:
        if not self.merged_from:
            return []
        return [Step(id="merge", tool="helpdesk_merge", args={"ticket_id": self.merged_from, "into_ticket_id": self.tid},
                     scope=f"ticket:{self.merged_from}")]

    def _rules(self, rules: list[str]) -> list[str]:
        return _uniq(self.rules + (["P7"] if self.merged_from else []) + rules)

    def handoff(self, rules: list[str], summary: str, body: str) -> Plan:
        return handoff_plan(self.tid, self.cfg, self.rs_id, self._rules(rules + ["P2"]), summary, body, self.notes,
                            pre=self._pre())

    def ask(self, rules: list[str], summary: str, body: str, why: str) -> Plan:
        return ask_plan(self.tid, self.cfg, self.rs_id, self._rules(rules + ["P2"]), summary, body, self.ctx, why,
                        self.notes, pre=self._pre())

    def polite_taste(self) -> Plan:
        """P4: 'not to my taste' is not spoiled: no money, a polite reply."""
        rules = self._rules(["P4", "P2"])
        return Plan(
            entity=f"ticket:{self.tid}",
            summary=f"{','.join(rules)}: meal not to the customer's taste (not spoiled); no money; ticket {self.tid} "
                    f"{SOLVED}",
            rules=rules, rule_set=self.rs_id, pre=self._pre(),
            post=[reply_step(self.tid, "reply-taste", self.cfg,
                             "Thanks so much for the feedback, and we're sorry that meal wasn't to your taste. We've "
                             "passed it on to our kitchen. You can swap meals in your upcoming boxes any time before "
                             "the packing cutoff."),
                  status_step(self.tid, "status-taste", SOLVED)],
            final_status=SOLVED, data={"notes": self.notes},
        )

    async def subscription(self) -> Plan | None:
        """Read and verify the subscription; a hand-off plan (P13) if it cannot be found or isn't theirs."""
        hit = await locate_subscription(self.ctx, self.d.payload or {}, self.ticket, self.order, self.order_id,
                                        self.customer, self.text)
        sid, sub = hit if hit else (sub_id_in(self.d.payload or {}, self.ticket, self.order), None)
        err = "not found" if sid else "no subscription id on the ticket or order"
        if not isinstance(sub, dict) or not sid:
            return self.handoff(["P13"], f"subscription {sid or '?'} not found ({err}); nothing changed",
                                _team_msg("we couldn't find the subscription for that order straight away"))
        s_cust = _id(first(sub, "customer", "customer_id"), "customer_id")
        if s_cust and not same_party(s_cust, self.customer):
            return self.handoff(["P13"], f"subscription {sid} belongs to another customer; nothing changed",
                                _team_msg("we need to check the account on this subscription"))
        status = str(sub.get("status") or "").lower()
        if status in ("cancelled", "canceled") and self.reading["intent"] != "cancel_subscription":
            return self.handoff(["P13"], f"subscription {sid} is cancelled",
                                _team_msg("your subscription shows as cancelled"))
        self.sub, self.sub_id = sub, sid
        return None

    async def cutoffs(self) -> dict:
        """P1: params cutoffs, with the kitchen's live answer (kitchen_get_cutoffs) winning where it answers."""
        if self._cuts is None:
            kitchen, _ = await read(self.ctx, "kitchen_get_cutoffs", {})
            if isinstance(kitchen, dict) and kitchen.get("tz"):
                self.tz = str(kitchen["tz"])
                self.created_local = self.created.astimezone(tm.zone(self.tz))
            self._cuts = tm.cutoff_map(self.p, kitchen if isinstance(kitchen, dict) else None)
            days = self.p.get("delivery_days")
            if isinstance(days, list) and days:
                self._cuts = {k: v for k, v in self._cuts.items() if k in [str(x).lower()[:3] for x in days]} or self._cuts
        return self._cuts

    def delivery_day(self) -> str | None:
        """The subscription's delivery day (orders_get_subscription), else the order's."""
        for src in (self.sub or {}, self.order):
            for k in _DAY_KEYS:
                got = weekday_of(src.get(k), self.tz)
                if got:
                    return got
        for src in (self.sub or {}, self.order):
            for k in _DATE_KEYS:
                got = weekday_of(src.get(k), str(src.get("tz") or self.tz), dates_only=True)
                if got:
                    return got
        return None

    async def box(self) -> tuple | None:
        """P1 for the subscription's delivery day at the ticket's created time (Irish time; D3: 18:00 is closed)."""
        cuts = await self.cutoffs()
        day = self.delivery_day()
        if not day:
            return None
        return tm.box_for_change(self.created_local, day, cuts, self.tz, 1)

    def _packed(self, upcoming, box) -> str:
        return (f"This week's box ({tm.box_label(upcoming)}) is already packed, so it will still arrive as planned; "
                f"the change applies from the following week's box, {tm.box_label(box)}.")

    # ---------------------------------------------------------------- acting --------------------
    def act(self, rules: list[str], steps: list[Step], done_body: str, summary: str, data: dict | None = None,
            what: str = "") -> Plan:
        """Do the change(s)/money, confirm, solve; behind P6 (office) and/or P5 (accounts) approvals.

        With an approval, the request step runs first in ``pre`` (P5/P6: the first call is the approval request),
        then the acknowledgement and 'pending'; the kernel finds the request already done and waits on its id."""
        tid, cfg = self.tid, self.cfg
        money = sum(s.money_cents or 0 for s in steps)
        office = cfg.is_office(self.customer) and money >= cfg.office_from
        accounts = money > 0 and cfg.needs_accounts(money)
        rules = self._rules(rules + (["P6"] if office else []) + (["P5"] if accounts else []) + ["P2"])
        final = SOLVED
        tail: list[Step] = []
        others = [i for i in self.reading.get("secondary") or [] if i != self.reading["intent"]]
        if others:
            done_body += f" You also asked about something else; we've passed that part to our team and {TEAM_TODAY}."
            final = HANDOFF
            summary += f"; other request(s) {', '.join(others)} handed to a person"
        tail = [reply_step(tid, "reply-done", cfg, done_body), status_step(tid, "status-done", final)]
        data = {**(data or {}), "order_id": self.order_id, "notes": self.notes, "amount_cents": money,
                "handoff_text": reply_text(cfg, _team_msg("our team needs to take a closer look at this")),
                "handoff_status": HANDOFF}
        head = f"{','.join(rules)}: {summary}"
        if self.notes:
            head += f" [S1: {' '.join(self.notes)}]"
        if not office and not accounts:
            return Plan(entity=f"ticket:{tid}", summary=f"{head}; ticket {tid} {final}", rules=rules,
                        rule_set=self.rs_id, pre=self._pre(), post=steps + tail, final_status=final, data=data)
        what = what or summary
        reject = [
            reply_step(tid, "reply-rejected", cfg, "Thanks for your patience. Our team has looked at your request and "
                       "will be in touch with you directly today."),
            status_step(tid, "status-rejected", HANDOFF),
        ]
        if office:
            req = Step(id="approval-office", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                       args={"channel": cfg.office_channel, "subject": tid, "amount": money,
                             "reason": f"Office customer {self.customer}: {what} (ticket {tid}, order {self.order_id})"[:2000]})
            post = steps + tail
            if accounts:
                # P6 first, then P5: the #accounts request goes out once Tomás approves; the money waits for it
                acc = Step(id="approval-accounts", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                           args={"channel": cfg.accounts_channel, "subject": tid, "amount": money,
                                 "reason": f"{what} (ticket {tid}, order {self.order_id}); office approval given"[:2000]})
                post = [acc, *post]
                data["await_accounts"] = "approval-accounts"
            data["approval_step"] = "approval-office"
            ack = ("Thanks for getting in touch. We've passed your request to your account manager for a quick check, "
                   "and we'll confirm here as soon as it's done.")
            return Plan(
                entity=f"ticket:{tid}", summary=f"{head}; #{cfg.office_channel} approval requested, ticket {tid} pending",
                rules=rules, rule_set=self.rs_id,
                pre=self._pre() + [req, reply_step(tid, "reply-ack", cfg, ack), status_step(tid, "status-ack", PENDING)],
                approval=Approval(request=req, id_field="approval_id", amount_cents=money),
                post=post, on_rejected=reject,
                rejected_summary=f"{','.join(rules)}: office approval rejected for ticket {tid}; nothing changed, no "
                                 f"money moved; handed to a person ({HANDOFF})",
                final_status=final, data=data,
            )
        req = Step(id="approval-accounts", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                   args={"channel": cfg.accounts_channel, "subject": tid, "amount": money,
                         "reason": f"{what} (ticket {tid}, order {self.order_id})"[:2000]})
        data["approval_step"] = "approval-accounts"
        ack = (f"Thanks for getting in touch, and sorry about this. {euro(money)} is with our accounts team for a quick "
               "approval, and we'll confirm here as soon as it's done.")
        return Plan(
            entity=f"ticket:{tid}", summary=f"{head}; #{cfg.accounts_channel} approval requested, ticket {tid} pending",
            rules=rules, rule_set=self.rs_id,
            pre=self._pre() + [req, reply_step(tid, "reply-ack", cfg, ack), status_step(tid, "status-ack", PENDING)],
            approval=Approval(request=req, id_field="approval_id", amount_cents=money),
            post=steps + tail, on_rejected=reject,
            rejected_summary=f"{','.join(rules)}: approval rejected for ticket {tid}; no money moved; handed to a "
                             f"person ({HANDOFF})",
            final_status=final, data=data,
        )

    # ---------------------------------------------------------------- P10 skip ------------------
    async def skip(self, via_cancel: bool = False) -> Plan:
        rules = ["P10", "P1"] + (["P9"] if via_cancel else [])
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(rules + ["P13"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        m = re.search(r"\bskip[^.,;\n]{0,40}", self.text, re.I)
        wanted = tm.parse_when(self.reading.get("week_mentioned") or (m.group(0) if m else ""),
                               self.created_local.date())
        if wanted and wanted > box:
            # the customer named a later box: skip that one (never one past its cutoff)
            box = tm.first_box_on_or_after(tm.week_start(tm.iso_week(wanted)) or wanted, self.delivery_day())
            past = False
        week = tm.iso_week(box)
        body = f"We've skipped your {tm.box_label(box)} box (week {week})."
        if not past and box == upcoming:
            body = f"We've skipped this week's box, {tm.box_label(box)} (week {week})."
        if past:
            body = f"{self._packed(upcoming, box)} We've skipped your {tm.box_label(box)} box (week {week})."
        record(self.ctx, self, "skip", self.delivery_day(), week, f"skip {tm.box_label(box)} (sub {self.sub_id})", past)
        step = Step(id="skip", tool="subscription_skip", args={"subscription_id": self.sub_id, "week": week},
                    scope=f"ticket:{self.tid}/skip:{week}")
        return self.act(rules, [step], body, f"skip subscription {self.sub_id} week {week}"
                        + (" (after cutoff: following week)" if past else ""), data={"week": week},
                        what=f"skip subscription {self.sub_id} week {week}")

    # ---------------------------------------------------------------- P10 pause -----------------
    async def pause(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["P10", "P13"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        ref = self.created_local.date()
        until = None
        src = self.reading.get("pause_until") or ""
        if src:
            until = tm.parse_when(src, ref, box)
        if until is None:
            m = re.search(r"\b(until|till|til|restart\w*|resum\w*|start(ing)? again|back)\b(?P<w>[^\n]{0,60})",
                          self.text, re.I)
            if m:
                until = tm.parse_when(m.group("w"), ref, box)
        if until is None:
            m2 = re.search(r"\bfor\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|a couple of)\s+weeks?\b",
                           self.text, re.I)
            if m2:
                until = tm.parse_when(m2.group(0), ref, box)
        if until is None:
            # D8: no end week given -> not guessed; ask and wait (pending)
            return self.ask(["P10"], "pause without an end week; nothing changed",
                            "Thanks for getting in touch. Happy to pause your boxes: until when would you like the "
                            "pause to run? Just reply with the week or a date and we'll set it up.", "pause_until")
        until_week = tm.iso_week(until)
        body = f"We've paused your boxes from {tm.box_label(box)} until week {until_week}."
        if past:
            body = f"{self._packed(upcoming, box)} Your boxes are paused until week {until_week}."
        record(self.ctx, self, "pause", self.delivery_day(), tm.iso_week(box),
               f"pause from {tm.box_label(box)} until {until_week} (sub {self.sub_id})", past)
        step = Step(id="pause", tool="subscription_pause", args={"subscription_id": self.sub_id, "until_week": until_week},
                    scope=f"ticket:{self.tid}/pause:{until_week}")
        return self.act(["P10", "P1"], [step], body,
                        f"pause subscription {self.sub_id} from {tm.iso_week(box)} until {until_week}"
                        + (" (after cutoff: following week)" if past else ""), data={"until_week": until_week},
                        what=f"pause subscription {self.sub_id} until {until_week}")

    # ---------------------------------------------------------------- P9 cancel -----------------
    async def cancel(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        body = "We've cancelled your subscription, so no more boxes will be sent."
        if b is not None:
            box, past, upcoming = b
            if past:
                body = (f"We've cancelled your subscription. This week's box ({tm.box_label(upcoming)}) is already "
                        "packed, so it will still arrive; nothing after it will be sent.")
            else:
                body = (f"We've cancelled your subscription, starting with your {tm.box_label(upcoming)} box: no more "
                        "boxes will be sent.")
            record(self.ctx, self, "cancel", self.delivery_day(), tm.iso_week(box),
                   f"cancel from {tm.box_label(box)} (sub {self.sub_id})", past)
        else:
            record(self.ctx, self, "cancel", None, None, f"cancel (sub {self.sub_id})")
        step = Step(id="cancel", tool="subscription_cancel", args={"subscription_id": self.sub_id},
                    scope=f"ticket:{self.tid}/cancel")
        return self.act(["P9", "P1"], [step], body, f"cancel subscription {self.sub_id}",
                        what=f"cancel subscription {self.sub_id}")

    # ---------------------------------------------------------------- P12 address ---------------
    async def address(self) -> Plan:
        """P12: the ticket customer's own order (checked before), its P1 cutoff not passed, a usable address."""
        addr = (self.reading.get("new_address") or "").strip()
        if not self.order:
            return self.handoff(["P12", "P13"], "address change without a known order; not applied",
                                _team_msg("we need to check which order this is"))
        cuts = await self.cutoffs()
        box = self.order_box()
        if box is None:
            sub_plan = await self.subscription()
            if sub_plan is None and self.delivery_day():
                box = tm.first_box_on_or_after(self.created_local.date(), self.delivery_day())
        if box is None:
            return self.handoff(["P12", "P1"], "order's delivery day unknown; address not changed",
                                _team_msg("we need to check which delivery this is"))
        day = tm.DAYS[box.weekday()]
        closed = day not in cuts or self.created_local >= tm.cutoff_for(box, cuts[day], self.tz)
        if closed:
            return self.handoff(
                ["P12", "P1"], f"address change after the packing cutoff of order {self.order_id}; not applied",
                f"Thanks for letting us know. Your {tm.box_label(box)} box has already been packed (it's past the "
                f"packing cutoff), so we can't change its address from here; we've passed your message to our team "
                f"and {TEAM_TODAY}.",
            )
        if not addr or not rd.address_complete(addr):
            return self.ask(["P12"], "new address missing or unclear; nothing changed",
                            "Thanks for getting in touch. Could you reply with the full new delivery address "
                            "(street, town and Eircode)? We'll update it as soon as we have it.", "address")
        record(self.ctx, self, "address", day, tm.iso_week(box), f"address change for order {self.order_id}")
        step = Step(id="address", tool="orders_update_address", args={"order_id": self.order_id, "address": addr},
                    scope=f"ticket:{self.tid}/address")
        return self.act(["P12", "P1"], [step],
                        f"We've updated the delivery address for your {tm.box_label(box)} box to: {addr}.",
                        f"update address of order {self.order_id} ({tm.box_label(box)})",
                        what=f"change delivery address of order {self.order_id}")

    def order_box(self):
        """The delivery date of the ticket's order (or the next box on its delivery day)."""
        for k in ("delivery_date", "deliver_on", "scheduled_for", "delivery_at", "deliver_at", "delivers_at",
                  "delivered_at"):
            v = self.order.get(k)
            if v:
                dt = tm.to_dt(v, self.order.get("tz") or self.tz)
                if dt is not None:
                    return dt.astimezone(tm.zone(self.tz)).date()
        day = first(self.order, "delivery_day", "day")
        if day and tm.day_index(day) is not None:
            return tm.first_box_on_or_after(self.created_local.date(), tm.DAYS[tm.day_index(day)])
        return None

    # ---------------------------------------------------------------- P11 / C1 swap -------------
    def _ask_meal(self) -> Plan:
        return self.ask(["P11"], "swap without a clear requested meal; nothing changed",
                        "Thanks for getting in touch. Could you let us know which meal you'd like swapped in? Just "
                        "reply with its name and we'll check it against your allergens and sort it. Nothing has been "
                        "changed yet.", "swap_meal")

    async def swap(self) -> Plan:
        self.reading["swap_to"] = [w for w in self.reading.get("swap_to") or [] if not vague_meal(w)]
        h = await self.subscription()
        if h:
            # nothing to check or change without a meal: ask which one first (P11)
            return h if self.reading.get("swap_to") else self._ask_meal()
        sub = self.sub or {}
        records = meal_records(sub, self.order)
        wanted = list(self.reading.get("swap_to") or [])
        if not wanted:
            current = {rd.norm(r["name"]) for r in meal_records({"meals": sub.get("meals") or []})}
            wanted = [n for n in rd.mentioned([r["name"] for r in records], self.text) if rd.norm(n) not in current]
        if not wanted:
            return self._ask_meal()
        declared = declared_allergens(sub)
        if declared is None:
            return self.handoff(["C1", "P11"], "subscription's declared allergens unreadable; no swap",
                                "Thanks for getting in touch. We want to double-check that meal against your allergens "
                                f"before we swap anything, so we've passed your ticket to our team and {TEAM_TODAY}. "
                                "Your box hasn't been changed.")
        chosen = None
        refused: list[tuple[str, list[str]]] = []
        unknown: list[str] = []
        for w in wanted:
            meal = find_meal(records, w)
            name = meal["name"] if meal else w
            verdict, hits = allergen_conflict(declared, meal, name)
            if verdict == "safe":
                chosen = name
                break
            if verdict == "conflict":
                refused.append((name, hits))
            else:
                unknown.append(name)
        if chosen is None and unknown:
            return self.handoff(["C1", "P11"], f"cannot tell whether {', '.join(unknown)} contains a declared "
                                "allergen; no swap",
                                "Thanks for getting in touch. We want to double-check that meal against the allergens "
                                f"on your account before we swap anything, so we've passed your ticket to our team and "
                                f"{TEAM_TODAY}. Your box hasn't been changed.")
        if chosen is None:
            parts = "; ".join(f"{n} contains {', '.join(h)}" for n, h in refused)
            rules = self._rules(["C1", "P11", "P2"])
            return Plan(
                entity=f"ticket:{self.tid}",
                summary=f"{','.join(rules)}: swap refused ({parts}: declared allergen); no swap; ticket {self.tid} "
                        f"{SOLVED}" + (f" [S1: {' '.join(self.notes)}]" if self.notes else ""),
                rules=rules, rule_set=self.rs_id, pre=self._pre(),
                post=[
                    reply_step(self.tid, "reply-refuse", self.cfg,
                               f"Thanks for getting in touch. We can't make that swap: {parts}, which is an allergen "
                               "on your account, and we never pack a meal containing one of your allergens. Your box "
                               "stays as it is. If you'd like a different meal, just reply with its name."),
                    status_step(self.tid, "status-refuse", SOLVED),
                ],
                final_status=SOLVED,
                data={"notes": self.notes, "refused": [n for n, _ in refused]},
            )
        b = await self.box()
        if b is None:
            return self.handoff(["P11", "P13"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        body = f"We've swapped in {chosen}; it will be in this week's box ({tm.box_label(box)})."
        if past:
            body = f"{self._packed(upcoming, box)} We've swapped in {chosen} for that box."
        if refused:
            body = (f"We couldn't use {', '.join(n for n, _ in refused)} because it contains an allergen on your "
                    f"account, so we went with your next choice. " + body)
        record(self.ctx, self, "swap", self.delivery_day(), tm.iso_week(box), f"swap in {chosen} (sub {self.sub_id})",
               past)
        step = Step(id="swap", tool="subscription_swap", args={"subscription_id": self.sub_id, "meal": chosen},
                    scope=f"ticket:{self.tid}/swap")
        return self.act(["C1", "P11", "P1"], [step], body,
                        f"swap subscription {self.sub_id} to {chosen} for week {tm.iso_week(box)}"
                        + (" (after cutoff: following week)" if past else ""),
                        what=f"swap {chosen} into subscription {self.sub_id}")

    # ---------------------------------------------------------------- C3 / P3 / P4 / P13 --------
    async def complaint(self, kind: str) -> Plan:
        rules = ["C3", "P3" if kind == "missing" else "P4"]
        delivered = first(self.order, "delivered_at", "delivered")
        dl = tm.to_dt(delivered, self.order.get("tz") or self.tz) if delivered else None
        if dl is None:
            return self.handoff(rules + ["P13"], "order has no delivered_at; no money",
                                _team_msg("we need to check this delivery"))
        dl_day = dl.astimezone(tm.zone(self.tz)).date()
        age = days_between(dl_day, self.created_local.date())
        window = self.cfg.claim_window
        if window is None or age is None:
            return self.handoff(rules + ["P13"], "claim window unknown; no money", _team_msg("we need to check this"))
        if age < 0 or age > window:
            return self.handoff(rules, f"claim on day {age} after delivery (window {window} days); no money",
                                f"Thanks for getting in touch, and sorry about this. This claim is outside the "
                                f"{window}-day window for delivery issues, so we've passed it to our team and a "
                                f"teammate will look at it and follow up with you today.")
        if order_flag(self.order, "gift_card") or order_flag(self.order, "final_sale"):
            flag = "gift card" if order_flag(self.order, "gift_card") else "final sale"
            return self.handoff(rules + ["P13"], f"{flag} order; no money",
                                _team_msg("this order needs a closer look from our team"))
        if kind == "spoiled" and self.cfg.photo_required and not self.reading["photo"]:
            return self.ask(["C3", "P4"], "spoiled item without a photo; no money",
                            "We're so sorry your meal wasn't right. Could you reply with a photo of it? As soon as we "
                            "have it we'll add store credit for the meal to your account.", "photo")
        amount, meals, count = meal_amount(self.order, None, self.text, self.reading)
        if amount is None:
            hit = await locate_subscription(self.ctx, self.d.payload or {}, self.ticket, self.order, self.order_id,
                                            self.customer, self.text)
            if hit is not None:
                amount, meals, count = meal_amount(self.order, hit[1], self.text, self.reading)
        if amount is None or amount <= 0:
            return self.ask(rules, "meal or its price not identified; no money",
                            f"We're sorry about this. Could you tell us which meal was "
                            f"{'missing' if kind == 'missing' else 'spoiled'}? As soon as we know we'll sort it out.",
                            "missing_meal")
        pay, err = await read(self.ctx, "payments_get", {"order_id": self.order_id})
        remaining = remaining_of(pay)
        if remaining is None:
            return self.handoff(rules + ["P13"], f"payments for order {self.order_id} unreadable ({err}); no money",
                                _team_msg("we need to check the payment on this order"))
        if remaining <= 0:
            return self.handoff(rules + ["P13"], f"nothing left to refund on order {self.order_id}; no money",
                                _team_msg("we need to check the payment on this order"))
        item_keys = [rd.norm(m) for m in meals] or [f"unnamed-x{count}"]
        for ik in item_keys:
            prior = self.ctx.memory_get(f"claim:{self.order_id}:{ik}")
            if prior and prior not in (self.tid, self.merged_from):
                return self.handoff(rules + ["P7"], f"{ik} on order {self.order_id} already claimed on ticket {prior}; "
                                    "no second money action",
                                    _team_msg("we already have a claim for this meal on your order"))
        capped = min(amount, remaining)
        what = ", ".join(meals) if meals else f"{count} meal{'s' if count != 1 else ''}"
        tool = REFUND_TOOL if kind == "missing" else CREDIT_TOOL
        reason = (f"{'Missing' if kind == 'missing' else 'Spoiled'} {what} on order {self.order_id}, ticket "
                  f"{self.tid} ({'card refund at meal price' if kind == 'missing' else 'store credit, photo received'})")
        step = Step(id="refund" if kind == "missing" else "credit", tool=tool,
                    args={"order_id": self.order_id, "amount": capped, "reason": reason[:2000]},
                    scope=f"order:{self.order_id}/items:{','.join(sorted(item_keys))}", money_cents=capped)
        if capped < amount:
            self.notes.append(f"amount capped at the remaining {euro(remaining)} (claim was {euro(amount)}).")
        for ik in item_keys:
            self.ctx.memory_put(f"claim:{self.order_id}:{ik}", self.tid)
        if kind == "missing":
            done = (f"We're sorry {what} didn't make it into your box. We've refunded {euro(capped)} to the card "
                    "you paid with; it can take a few days to show.")
            desc = f"card refund {euro(capped)} for missing {what}"
        else:
            done = (f"We're sorry about the spoiled {what}, and thanks for the photo. We've added {euro(capped)} in "
                    "store credit to your account.")
            desc = f"store credit {euro(capped)} for spoiled {what}"
        return self.act(rules, [step], done, f"{desc} on order {self.order_id}", data={"kind": kind}, what=desc)


# ====================================================================== P14 report ============
async def packing_report(d: Delivery, ctx: Any) -> Plan | Outcome:
    rs_id, p = ctx.rule_set()
    tz = str(p.get("timezone") or _DEFAULT_TZ)
    kitchen, _ = await read(ctx, "kitchen_get_cutoffs", {})
    cuts = tm.cutoff_map(p, kitchen if isinstance(kitchen, dict) else None)
    week = report_week(d, tz)
    # the box changes for this week's boxes, plus every change made since the previous report
    # (each listed once, with the week of the box it affects)
    rows = [dict(v, box_week=week) for _, v in ctx.memory_list(f"boxlog:{week}:") if isinstance(v, dict)]
    seen = {(r.get("ticket"), r.get("action")) for r in rows}
    now_utc = d.now.astimezone(tm.zone("UTC")).isoformat()
    last = ctx.memory_get("packing-report:last")
    for k, v in ctx.memory_list("boxlog:"):
        if not isinstance(v, dict) or (v.get("ticket"), v.get("action")) in seen:
            continue
        made = str(v.get("made") or "")
        if made and (not last or made > str(last)) and made <= now_utc:
            seen.add((v.get("ticket"), v.get("action")))
            rows.append(dict(v, box_week=k.split(":")[1]))
    ctx.memory_put("packing-report:last", now_utc)
    by_day: dict[str, list[str]] = {}
    for r in rows:
        label = (r.get("day") or "other").lower()
        rolled = " (rolled to the following week: asked after the packing cutoff)" if r.get("rolled") else ""
        if r.get("box_week") and r.get("box_week") != week:
            rolled += f" (box week {r['box_week']})"
        by_day.setdefault(label, []).append(f"{r.get('action')}: {r.get('detail')}{rolled} [ticket {r.get('ticket')}]")
    order = [day for day in tm.DAYS if day in cuts]
    lines = [f"Packing report {week}: box changes made by the desk, per delivery day."]
    for day in order + [k for k in by_day if k not in order]:
        items = by_day.get(day) or []
        name = tm.DAY_NAMES[tm.DAYS.index(day)] if day in tm.DAYS else day.capitalize()
        lines.append(f"{name}: " + ("; ".join(items) if items else "no changes"))
    summary = "\n".join(lines)[:2000]
    return Plan(
        entity=f"packing-report:{week}",
        summary=f"P14: packing report filed for {week} ({len(rows)} changes)",
        rules=["P14"],
        rule_set=rs_id,
        post=[Step(id="packing-report", tool="kitchen_file_packing_report", args={"week": week, "summary": summary},
                   scope=f"report:{week}")],
        final_status="filed",
        data={"week": week},
    )


# ====================================================================== guard =================
def _step_result(ctx: Any, entity: str, step_id: str) -> Any:
    """Result of an earlier step of this plan (an approval request's id). None if unavailable."""
    try:
        return ctx._e.s.step_result(entity, step_id)
    except Exception:
        return None


def _approval_id(res: Any) -> str | None:
    if isinstance(res, dict):
        v = first(res, "approval_id", "id")
        if v is not None and not isinstance(v, (dict, list)):
            return str(v)
        for inner in res.values():
            if isinstance(inner, dict):
                got = _approval_id(inner)
                if got:
                    return got
    elif isinstance(res, (str, int)) and not isinstance(res, bool):
        return str(res)
    return None


async def approval_status(ctx: Any, approval_id: str) -> str | None:
    """'approved' | 'rejected' | 'pending' from teamchat_get_approval; None if unreadable."""
    res, _ = await read(ctx, "teamchat_get_approval", {"approval_id": approval_id})
    st = None
    if isinstance(res, dict):
        for k in ("status", "decision", "state", "outcome"):
            v = res.get(k)
            if isinstance(v, str):
                st = v.lower()
                break
    if st in ("approved", "approve", "granted", "accepted"):
        return "approved"
    if st in ("rejected", "reject", "denied", "declined", "refused"):
        return "rejected"
    if st in ("pending", "open", "waiting", "requested"):
        return "pending"
    return None


def _to_handoff(step: Step, plan: Plan, why: str) -> None:
    """Money skipped: the remaining reply/status steps of this run become a hand-off (no false promise)."""
    after = False
    status = (plan.data or {}).get("handoff_status") or HANDOFF
    for s in plan.post:
        if s.id == step.id:
            after = True
            continue
        if not after:
            continue
        if s.tool == "helpdesk_reply" and plan.data.get("handoff_text"):
            s.args["text"] = plan.data["handoff_text"]
        elif s.tool == "helpdesk_set_status":
            s.args["status"] = status
    plan.summary = f"{plan.summary}; money skipped ({why}), handed to a person"


async def guard(step: Step, plan: Plan, ctx: Any) -> Step | None:
    """Before any money step: the approvals are not rejected (P6/P5), the #accounts approval that follows an
    office approval has been given (P5; waits while pending), then cap at what remains (P3/P4)."""
    data = plan.data or {}
    sid = data.get("approval_step")
    if sid:
        aid = _approval_id(_step_result(ctx, plan.entity, sid))
        if aid and await approval_status(ctx, aid) == "rejected":
            _to_handoff(step, plan, f"approval {aid} rejected in team chat")
            return None
        # 'pending' only means team chat lags the signed approval.decided the kernel acted on
    acc = data.get("await_accounts")
    if acc:
        aid = _approval_id(_step_result(ctx, plan.entity, acc))
        st = await approval_status(ctx, aid) if aid else None
        if st == "rejected":
            _to_handoff(step, plan, f"#accounts approval {aid} rejected")
            return None
        if st != "approved":
            # no money before #accounts says yes: retried in the background until the decision is in
            raise WorldError("teamchat_get_approval", f"#accounts approval {aid} still pending", retryable=True)
    order_id = step.args.get("order_id") or data.get("order_id")
    pay, _ = await read(ctx, "payments_get", {"order_id": order_id})
    remaining = remaining_of(pay)
    if remaining is None or remaining <= 0:
        _to_handoff(step, plan, "nothing left to refund" if remaining is not None else "payments unreadable")
        return None
    amount = min(int(step.money_cents or 0), remaining)
    if amount < (step.money_cents or 0):
        old, new = euro(step.money_cents), euro(amount)
        for s in plan.post:
            if s.tool == "helpdesk_reply" and isinstance(s.args.get("text"), str):
                s.args["text"] = s.args["text"].replace(old, new)
    return Step(id=step.id, tool=step.tool, args={**step.args, "amount": amount}, scope=step.scope,
                money_cents=amount, optional=step.optional)


# ====================================================================== fallback ==============
def fallback(d: Delivery, error: str) -> Plan | None:
    """decide() crashed: hand the ticket to a person (reply, open; no money). Other kinds: no action."""
    p = d.payload or {}
    tid = payload_ticket_id(p) if d.kind == "ticket.created" else None
    if not tid:
        return None
    plan = handoff_plan(tid, Cfg(_params_from_file()), "", ["P13"], f"could not decide automatically ({error[:120]})")
    for s in plan.post:
        s.optional = True
    return plan
