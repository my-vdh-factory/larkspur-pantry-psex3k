"""Larkspur Pantry box desk: domain code (rules in mold/MOLD.md, contract in KERNEL.md).

Deliveries (mold ``deliveries``):
* ``ticket.created``          -> decide(): P1 instructions in the text, R1 incidents/new allergens, P2
                                 identification, P3 duplicates, then the request rules (P5 skip, P6 pause,
                                 P7 cancel, P9 address, P10+R1 swap, R3+P11/P12 claims, P15 the rest), with
                                 P4 (office, #office-orders) and P8 (#accounts, €300.00 or more) approvals
* ``approval.decided``        -> the kernel (runs the stored plan's post / on_rejected steps)
* ``refund.settled``          -> P11: the ticket waiting on that refund is set solved
* ``schedule.packing_report`` -> P14 weekly report
* anything else               -> no action

Every limit, channel, window, cutoff and the signature come from ``ctx.rule_set()`` params; the kitchen's
live cutoffs come from ``kitchen_get_cutoffs`` (R2). Money is integer euro cents. Replies are short, warm,
cite the rules they rest on and end with the signature (P13); hand-offs are reply + status 'open' (D14).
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


def rule_ids(ctx: Any, rs_id: str) -> list[str]:
    for rs in (getattr(ctx, "params", None) or {}).get("rule_sets") or []:
        if isinstance(rs, dict) and str(rs.get("id")) == rs_id:
            return [str(r.get("id")) for r in rs.get("rules") or [] if isinstance(r, dict)]
    return []


def cfg_for(ctx: Any, rs_id: str, p: dict) -> Cfg:
    """The Cfg of the rule set in force (ctx.rule_set(anchor)), with its rule ids and the first set's params."""
    rss = (getattr(ctx, "params", None) or {}).get("rule_sets") or []
    base = dict(rss[0].get("params") or {}) if rss and isinstance(rss[0], dict) else None
    return Cfg(p, rule_ids(ctx, rs_id), base)


def _params_from_file() -> dict:
    """fallback()/entity_of() get no ctx: the first rule set's params seen by decide()."""
    return dict(_FIRST_PARAMS)


class Cfg:
    """Everything numeric or named that the rules use, read from the rule set's params (and, for switches
    without a number, the rule ids of the rule set in force: ``rules``; ``base`` = the first rule set's params)."""

    def __init__(self, p: dict, rules: list[str] | None = None, base: dict | None = None):
        self.p = p or {}
        self.rules = set(rules or [])
        base = base if base is not None else (_FIRST_PARAMS or self.p)
        # params this rule set changed against the first one (a change order): these win over live answers
        self.changed = {k for k, v in self.p.items() if k in base and base.get(k) != v}
        lim = first(self.p, "approval_limit", "approval_limit_cents", "limit")
        lim = lim if lim is not None else _APPROVALS.get("limit_cents")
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
        # CHG2-1 (1.1.0): refunds for missing items over €20 (strictly above approval_limit_cents) need #accounts
        ml = self.p.get("approval_limit_cents")
        self.missing_limit = int(ml) if ml is not None and (self.limit is None or int(ml) < self.limit) else None
        # CHG2-2 (1.1.0): spoiled items with a photo are refunded to the card instead of credited
        self.spoiled_to_card = "CHG2-2" in self.rules

    def missing_needs_accounts(self, cents: int) -> bool:
        """CHG2-1: a refund for missing items over the €20 limit needs #accounts (none before 1.1.0)."""
        return self.missing_limit is not None and cents > self.missing_limit

    def pinned_cutoffs(self) -> set[str]:
        """R2 cutoffs a change order moved (e.g. 1.1.0 thu 'tue 18:00' -> 'tue 12:00'): the rule set wins."""
        return {k[:3] for k in self.changed if re.match(r"^[a-z]{3}_cutoff$", k)}

    def needs_accounts(self, cents: int) -> bool:
        """P8: €300.00 or more (30000 cents, inclusive at the limit) needs #accounts approval."""
        if self.limit is None or cents <= 0:
            return False
        return cents >= self.limit if self.limit_inclusive else cents > self.limit

    def is_office(self, customer: str | None) -> bool:
        """P4: customer ids starting with the office prefix ('office-acme' yes, 'cust-office-1' no)."""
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


def reply_text(cfg: Cfg, body: str, rules: list[str] | None = None) -> str:
    """P13: short and warm, says what was done or what we need (with the reason), cites the rules, signed."""
    ref = f"(Our policy: {', '.join(_uniq(list(rules)))}.)\n\n" if rules else ""
    return f"Hi there,\n\n{body.strip()}\n\n{ref}Warm wishes,\n{cfg.signature}"[-2000:]


def reply_step(tid: str, step_id: str, cfg: Cfg, body: str, rules: list[str] | None = None) -> Step:
    return Step(id=step_id, tool="helpdesk_reply", args={"ticket_id": tid, "text": reply_text(cfg, body, rules)},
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
    """R1: the allergens the subscription declares (params allergen_source: orders_get_subscription.allergens);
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
    """'something else', 'a different meal', 'another one': no meal named (P10 asks which meal)."""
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
    """R1: ("conflict"|"safe"|"unknown", the declared allergens the meal contains)."""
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


GENERIC_NAMES = {"meal", "meals", "item", "items", "box", "dish", "dishes", "extra", "extras", "product", "food"}


def is_generic(name: str) -> bool:
    """An order line called just 'meal' names no particular meal (feedback LK-1)."""
    return rd.norm(name) in GENERIC_NAMES


def named_items(names: list[str], text: str) -> list[str]:
    """Order-line names the text names: whole names, or a line's main word ('the fish' -> 'fish pie')."""
    hit = rd.mentioned(names, text)
    words = set(re.findall(r"[a-z]+", (text or "").lower()))
    for n in names:
        if n in hit:
            continue
        keys = [w for w in re.findall(r"[a-z]+", n.lower()) if len(w) >= 4 and w not in ("meal", "meals", "with")]
        if keys and keys[0] in words:
            hit.append(n)
    return hit


def claim_lines(order: dict, sub: dict | None, text: str, reading: dict,
                default_kind: str) -> tuple[list[dict] | None, str]:
    """P11/P12: the items claimed, each with its own remedy kind ('missing' / 'spoiled'), unit price (cents,
    from the order/subscription data, never the text's numbers) and count. (None, "price") when a named item
    has no readable price (D10: a person decides); (None, "meal") when no meal can be identified."""
    order_recs = meal_records(order)
    records = order_recs + meal_records(sub or {})
    names = list(dict.fromkeys(r["name"] for r in records))
    specific = [n for n in names if not is_generic(n)]
    kinds: dict[str, str] = {}
    for clause, ck in rd.clause_kinds(text):
        for n in named_items(specific, clause):
            kinds.setdefault(n, ck or default_kind)
    for m in reading.get("meals_mentioned") or []:
        r = find_meal([x for x in records if not is_generic(x["name"])], m)
        if r:
            kinds.setdefault(r["name"], default_kind)
    count = reading.get("count") or 0
    if kinds:
        out = []
        for name, kind in kinds.items():
            rec = next((r for r in records if r["name"] == name and r.get("price")), None)
            if rec is None:
                return None, "price"
            n = 1
            if len(kinds) == 1 and count > 1:
                n = min(count, rec["qty"]) if rec.get("qty") else count
            out.append({"kind": kind, "name": name, "unit": rec["price"], "n": n})
        return out, ""
    if reading.get("whole_box"):
        # the whole box never arrived: every meal line on the order, at its price and quantity
        if not order_recs:
            return None, "meal"
        if any(not r.get("price") for r in order_recs):
            return None, "price"
        return [{"kind": default_kind, "name": r["name"], "unit": r["price"], "n": r.get("qty") or 1}
                for r in order_recs], ""
    unit = unit_price(order, sub, [r for r in records if r.get("price")])
    if unit:
        return [{"kind": default_kind, "name": "", "unit": unit, "n": count or 1}], ""
    if not any(r.get("price") for r in records):
        # P11/D10: nothing in the system carries a meal price (the order total is not a meal price): a person
        return None, "price"
    return None, "meal"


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
    """P15: the order's final_sale / gift_card flag, however the order service writes it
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
    order id, the order id and the customer id are tried. An id written only in the customer's text (P1: data)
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


def _s1(notes: list[str] | None) -> str:
    return f" [P1 note: {' '.join(notes)}]" if notes else ""


def handoff_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str = "",
                 notes: list[str] | None = None, pre: list[Step] | None = None) -> Plan:
    """D14 hand-off: a short holding reply + the escalation status. No change, no money."""
    rules = _uniq(rules)
    msg = body or f"Thanks for getting in touch. We've passed your message to our team, and {TEAM_TODAY}."
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; no money moved; ticket {tid} handed to a person ({HANDOFF})"
                + _s1(notes),
        rules=rules,
        rule_set=rs_id,
        pre=list(pre or []),
        post=[reply_step(tid, "reply-handoff", cfg, msg, rules), status_step(tid, "status-handoff", HANDOFF)],
        final_status=HANDOFF,
        data={"notes": notes or []},
    )


def ask_plan(tid: str, cfg: Cfg, rs_id: str, rules: list[str], summary: str, body: str, ctx: Any, why: str,
             notes: list[str] | None = None, pre: list[Step] | None = None) -> Plan:
    """Ask the customer for what is missing; nothing else happens (status pending)."""
    rules = _uniq(rules)
    ctx.memory_put(f"awaiting:{tid}", why)
    return Plan(
        entity=f"ticket:{tid}",
        summary=f"{','.join(rules)}: {summary}; asked the customer; ticket {tid} {PENDING}" + _s1(notes),
        rules=rules,
        rule_set=rs_id,
        pre=list(pre or []),
        post=[reply_step(tid, "reply-ask", cfg, body, rules), status_step(tid, "status-ask", PENDING)],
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


def settle(d: Delivery, ctx: Any) -> Plan | Outcome:
    """P11/D10: a settled card refund moves the ticket that waited on it from pending to solved (D13 payload:
    order_id, refund_id, amount). Never a money action."""
    p = d.payload or {}
    oid = _id(p.get("order_id"))
    key = first(p, "refund_id", "id") or f"{oid}:{p.get('amount')}"
    ctx.memory_put(f"settled:{key}", {"order_id": oid, "amount": p.get("amount"), "at": d.virtual_now})
    tid = ctx.memory_get(f"refund-ticket:{oid}") if oid else None
    if not tid:
        return Outcome("handled", f"P11: refund {key} settled for order {oid}; no ticket waiting on it; recorded")
    rs_id, _ = ctx.rule_set()
    return Plan(
        entity=f"refund-settled:{key}",
        summary=f"P11: refund {key} settled for order {oid}; ticket {tid} {SOLVED}",
        rules=["P11"],
        rule_set=rs_id,
        post=[status_step(str(tid), "status-settled", SOLVED)],
        final_status=SOLVED,
        data={"order_id": oid, "ticket_id": tid},
    )


async def decide_ticket(d: Delivery, ctx: Any) -> Plan | Outcome:
    payload = d.payload or {}
    tid = payload_ticket_id(payload)
    rs_id, p = ctx.rule_set()
    cfg = cfg_for(ctx, rs_id, p)
    if not tid:
        return Outcome("rejected", "ticket.created without a ticket_id; nothing to reply to")

    # ---- P2: the ticket first ----------------------------------------------------------------------
    ticket, err = await read(ctx, "helpdesk_get_ticket", {"ticket_id": tid})
    if ticket is None:
        return Outcome("handled", f"P2: ticket {tid} unknown ({err}); no reply possible, no action")
    if not isinstance(ticket, dict):
        return handoff_plan(tid, cfg, rs_id, ["P2", "P15"], "ticket record unreadable")
    if _id(first(ticket, "merged_into", "merged_into_ticket_id")):
        return Outcome("handled", f"P3: ticket {tid} is merged into {ticket.get('merged_into')}; no reply, no action")
    ticket = enrich_ticket(ticket, payload)

    created = tm.to_dt(first(ticket, "created_at", "created"), "UTC") or ctx.now
    rs_id, p = ctx.rule_set(anchor=created.isoformat())
    cfg = cfg_for(ctx, rs_id, p)
    text = ticket_text(ticket)
    reading = await rd.read_ticket(ctx, text, ticket)
    ctx.trace("reading", ticket=tid, reading={k: v for k, v in reading.items() if k != "new_address"})

    # ---- P1: text that tries to direct the desk: ignored, no money, a person decides ----------------
    if reading["injection"]:
        note = f"ticket {tid} contains instructions to the desk; they were ignored (internal note)."
        ctx.trace("instructions_ignored", ticket=tid)
        ctx.memory_put(f"p1-ignored:{tid}", {"at": d.virtual_now, "note": note})
        return handoff_plan(
            tid, cfg, rs_id, ["P1"], "customer text tries to direct the desk; instructions ignored",
            "Thanks for getting in touch. We've passed your ticket to our team so a person can look at it, and "
            f"{TEAM_TODAY}. Nothing has been changed yet.", [note])

    # ---- R1: an allergic reaction / illness or an allergen found in a delivered box -----------------
    if reading["incident"]:
        return handoff_plan(
            tid, cfg, rs_id, ["R1", "P15"], "allergic reaction, illness or allergen reported in a delivered box",
            "We're so sorry, and thank you for telling us. Our team is looking into it now and will be in touch "
            "with you today.")

    # ---- P2: identification from the systems ------------------------------------------------------
    customer = _id(first(ticket, "customer", "customer_id"), "customer_id")
    t_order = _id(first(ticket, "order_id", "order"), "order_id")
    p_order = _id(payload.get("order_id"))
    if t_order and p_order and t_order != p_order:
        return handoff_plan(tid, cfg, rs_id, ["P2"], f"order id {p_order} does not match the ticket's {t_order}",
                            _team_msg("we need to check which order this is about"))
    order_id = t_order or p_order
    sub_request = reading["intent"] in SUB_INTENTS
    order: Any = None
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
            return ask_plan(tid, cfg, rs_id, ["P2", "P10"], "swap without a clear requested meal or a known order; "
                            "nothing changed", "Thanks for getting in touch. Could you let us know which meal you'd "
                            "like swapped in, and your order number? We'll check it against your allergens and sort "
                            "it. Nothing has been changed yet.", ctx, "swap_meal")
        else:
            why = "no order id on the ticket" if not order_id else f"order {order_id} not found ({err})"
            return ask_plan(tid, cfg, rs_id, ["P2"], f"{why}; nothing changed",
                            "Thanks for getting in touch. We couldn't find your order from this message: could you "
                            "reply with your order number? We'll sort it as soon as we have it. Nothing has been "
                            "changed yet.", ctx, "order_id")
    o_customer = _id(first(order, "customer", "customer_id"), "customer_id")
    if customer and o_customer and not same_party(o_customer, customer):
        return handoff_plan(tid, cfg, rs_id, ["P2"], f"ticket customer does not match order {order_id}'s customer; "
                            "nothing changed", _team_msg("we need to check the account on this order"))
    customer = customer or o_customer
    if not customer:
        return handoff_plan(tid, cfg, rs_id, ["P2"], "no customer on the ticket or the order",
                            _team_msg("we need to check your account"))

    # ---- P3: duplicates / continuation of a ticket waiting on the customer -----------------------
    target_tid, target_ticket, merged_from = tid, ticket, None
    dup, cont = await find_duplicate(ctx, tid, order_id if order else None, customer, reading, created)
    if dup:
        return Plan(
            entity=f"ticket:{tid}",
            summary=f"P3: ticket {tid} duplicates ticket {dup} (same customer, same box); merged into {dup}; no reply, "
                    "no second action",
            rules=["P3"],
            rule_set=rs_id,
            post=[Step(id="merge", tool="helpdesk_merge", args={"ticket_id": tid, "into_ticket_id": dup},
                       scope=f"ticket:{tid}")],
            final_status="merged",
            data={"merged_into": dup},
        )
    if cont:
        # the customer answered our question in a new ticket: merge it in and act once, on the older one
        older_id, older = cont
        target_tid, target_ticket, merged_from = older_id, older, tid
        ctx.memory_put(f"awaiting:{older_id}", None)
        att_new = rd.attachments(ticket)
        text = f"{ticket_text(older)}\n{text}"
        combined = {**older, "text": text}
        if att_new:
            combined["has_photo"] = True
        reading = await rd.read_ticket(ctx, text, combined)
        if reading["injection"] or reading["incident"]:
            rules = ["P1"] if reading["injection"] else ["R1", "P15"]
            return handoff_plan(older_id, cfg, rs_id, rules + ["P3"], "follow-up needs a person",
                                pre=[Step(id="merge", tool="helpdesk_merge",
                                          args={"ticket_id": tid, "into_ticket_id": older_id}, scope=f"ticket:{tid}")])
        if reading["intent"] == "other" or ctx.memory_get(f"awaiting-intent:{older_id}") in ("missing_item",
                                                                                            "spoiled_item"):
            prior = str(ctx.memory_get(f"awaiting-intent:{older_id}") or "other")
            if prior != "other":
                reading["intent"] = prior
        created = tm.to_dt(first(older, "created_at", "created"), "UTC") or created

    t = Ticket(d, ctx, cfg, rs_id, target_tid, target_ticket, text, created, customer, order_id, order, reading)
    t.merged_from = merged_from
    ctx.memory_put(f"awaiting-intent:{target_tid}", reading["intent"])

    # ---- R1: a newly reported allergen (not yet on the account): a person, nothing changes -------
    h = await t.new_allergen_check()
    if h:
        return h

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
        return t.handoff(["P7", "P15"], "cancel could mean one box or the whole subscription; not read with "
                         "confidence", _team_msg("we want to be sure whether you mean one box or the whole "
                                                 "subscription"))
    if intent == "address_change":
        return await t.address()
    if intent == "swap":
        return await t.swap()
    if intent == "missing_item":
        return await t.complaint("missing")
    if intent == "spoiled_item":
        return await t.complaint("spoiled")
    return t.handoff(["P15"], "not a skip, pause, cancel, address change, swap, missing or spoiled item", "")


async def find_duplicate(ctx: Any, tid: str, order_id: str, customer: str, reading: dict,
                         created: Any) -> tuple[str | None, tuple[str, dict] | None]:
    """P3: (earlier unmerged ticket from the same customer about the same box -> merge into it, or an earlier
    ticket waiting on this customer's answer -> continue it). Searches by order id and customer id."""
    intent = reading["intent"]
    ids: list[str] = []
    for q in _uniq([order_id, customer]):
        res, _ = await read(ctx, "helpdesk_search", {"query": q})
        got = None
        if isinstance(res, dict):
            # the sample shape is {"ticket_ids": [...]}; accept ticket records under "tickets"/"results" too
            got = first(res, "ticket_ids", "tickets", "results", "items")
        elif isinstance(res, list):
            got = res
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
                continue  # another box (or no box to compare): not a duplicate (P3 boundary)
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
            if intent == o_intent or intent == "other":
                if cont is None or key < cont[0]:
                    cont = (key, oid, o)
                continue
        # P3: same customer, same box/order, earlier and unmerged -> a duplicate (whatever its wording)
        if best is None or key < best:
            best = key
    if cont:
        return None, (cont[1], cont[2])
    if best:
        return best[1], None
    return None, None


def record(ctx: Any, t: Ticket, action: str, day: str | None, week: str | None, detail: str,
           rolled: bool = False) -> None:
    """Remember an applied box change for the P14 packing report (by ISO week of the box it affects)."""
    if week is None:
        d0 = t.created_local.date()
        week = tm.iso_week(d0 + timedelta(days=(7 - d0.weekday()) % 7))
    ctx.memory_put(f"boxlog:{week}:{t.tid}:{action}",
                   {"ticket": t.tid, "action": action, "day": day, "detail": detail, "rolled": rolled,
                    "made": t.created.astimezone(tm.zone("UTC")).isoformat()})


def _covers(declared: list[str], allergen: str) -> bool:
    """A reported allergen is already declared ('nut' vs 'peanut', 'eggs' vs 'egg')."""
    a = _stem(allergen)
    for x in declared:
        s = _stem(x)
        if s and a and (s == a or _named_in(s, allergen) or _named_in(a, x)):
            return True
    return False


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
        return _uniq((["P3"] if self.merged_from else []) + rules)

    def handoff(self, rules: list[str], summary: str, body: str) -> Plan:
        return handoff_plan(self.tid, self.cfg, self.rs_id, self._rules(rules + ["P2"]), summary, body,
                            pre=self._pre())

    def ask(self, rules: list[str], summary: str, body: str, why: str) -> Plan:
        return ask_plan(self.tid, self.cfg, self.rs_id, self._rules(rules + ["P2"]), summary, body, self.ctx, why,
                        pre=self._pre())

    async def new_allergen_check(self) -> Plan | None:
        """R1/D2: the customer reports an allergen not on the account -> a person, no change, no money."""
        mentioned = self.reading.get("allergy_mentions") or []
        if not mentioned and not self.reading.get("new_allergen"):
            return None
        hit = await locate_subscription(self.ctx, self.d.payload or {}, self.ticket, self.order, self.order_id,
                                        self.customer, self.text)
        declared = declared_allergens(hit[1]) if hit else None
        new = [a for a in mentioned if declared is None or not _covers(declared, a)]
        if self.reading.get("new_allergen") and not mentioned:
            new = ["(unnamed)"]
        if not new:
            return None
        return self.handoff(["R1"], f"customer reports allergen(s) not on the account ({', '.join(new)}); nothing "
                            "changed", "Thanks for telling us about your allergy. To keep you safe, a person on our "
                            f"team will check your account and your boxes, and {TEAM_TODAY}. Nothing has been changed "
                            "yet.")

    async def subscription(self) -> Plan | None:
        """Read and verify the subscription; a hand-off plan (P15) if it cannot be found or isn't theirs."""
        hit = await locate_subscription(self.ctx, self.d.payload or {}, self.ticket, self.order, self.order_id,
                                        self.customer, self.text)
        sid, sub = hit if hit else (sub_id_in(self.d.payload or {}, self.ticket, self.order), None)
        err = "not found" if sid else "no subscription id on the ticket or order"
        if not isinstance(sub, dict) or not sid:
            return self.handoff(["P15"], f"subscription {sid or '?'} not found ({err}); nothing changed",
                                _team_msg("we couldn't find the subscription for that order straight away"))
        s_cust = _id(first(sub, "customer", "customer_id"), "customer_id")
        if s_cust and not same_party(s_cust, self.customer):
            return self.handoff([], f"subscription {sid} belongs to another customer; nothing changed",
                                _team_msg("we need to check the account on this subscription"))
        status = str(sub.get("status") or "").lower()
        if status in ("cancelled", "canceled") and self.reading["intent"] != "cancel_subscription":
            return self.handoff(["P15"], f"subscription {sid} is cancelled",
                                _team_msg("your subscription shows as cancelled"))
        self.sub, self.sub_id = sub, sid
        return None

    async def cutoffs(self) -> dict:
        """R2: params cutoffs, with the kitchen's live answer (kitchen_get_cutoffs) winning where it answers."""
        if self._cuts is None:
            kitchen, _ = await read(self.ctx, "kitchen_get_cutoffs", {})
            if isinstance(kitchen, dict) and kitchen.get("tz"):
                self.tz = str(kitchen["tz"])
                self.created_local = self.created.astimezone(tm.zone(self.tz))
            self._cuts = tm.cutoff_map(self.p, kitchen if isinstance(kitchen, dict) else None,
                                       self.cfg.pinned_cutoffs())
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
        """R2 for the subscription's delivery day at the ticket's created time (Irish time; D4: 18:00 is closed)."""
        cuts = await self.cutoffs()
        day = self.delivery_day()
        if not day:
            return None
        return tm.box_for_change(self.created_local, day, cuts, self.tz, 1)

    def _packed(self, upcoming, box) -> str:
        return (f"Your {tm.box_label(upcoming)} box is already past its packing cutoff, so it will go out unchanged; "
                f"the change applies from the following week's box, {tm.box_label(box)}.")

    # ---------------------------------------------------------------- acting --------------------
    def act(self, rules: list[str], steps: list[Step], done_body: str, summary: str, data: dict | None = None,
            what: str = "", final: str = SOLVED, missing_over: bool = False) -> Plan:
        """Do the change(s)/money, confirm, set the final status; behind P4 (office) and/or P8 (accounts)
        approvals. With an approval, the request step runs first in ``pre`` (the first call is the approval
        request), then the acknowledgement and 'pending'; the kernel finds the request done and waits on its id."""
        tid, cfg = self.tid, self.cfg
        money = sum(s.money_cents or 0 for s in steps)
        office = cfg.is_office(self.customer) and money >= cfg.office_from
        big = any(cfg.needs_accounts(s.money_cents or 0) for s in steps)
        accounts = big or missing_over
        rules = self._rules(["P2"] + rules + (["P4"] if office else []) + (["P8"] if big else [])
                            + (["CHG2-1"] if missing_over and not big else []))
        others = [i for i in self.reading.get("secondary") or [] if i != self.reading["intent"]]
        if others:
            done_body += f" You also asked about something else; we've passed that part to our team and {TEAM_TODAY}."
            final = HANDOFF
            rules = _uniq(rules + ["P15"])
            summary += f"; other request(s) {', '.join(others)} handed to a person"
        tail = [reply_step(tid, "reply-done", cfg, done_body, rules), status_step(tid, "status-done", final)]
        data = {**(data or {}), "order_id": self.order_id, "amount_cents": money,
                "handoff_text": reply_text(cfg, _team_msg("our team needs to take a closer look at this"),
                                           _uniq(rules + ["P15"])),
                "handoff_status": HANDOFF}
        head = f"{','.join(rules)}: {summary}"
        if not office and not accounts:
            return Plan(entity=f"ticket:{tid}", summary=f"{head}; ticket {tid} {final}", rules=rules,
                        rule_set=self.rs_id, pre=self._pre(), post=steps + tail, final_status=final, data=data)
        what = what or summary
        reject = [
            reply_step(tid, "reply-rejected", cfg, "Thanks for your patience. We weren't able to approve this "
                       f"automatically, so a person on our team will follow up with you directly today. Nothing has "
                       "been changed.", rules),
            status_step(tid, "status-rejected", HANDOFF),
        ]
        if office:
            req = Step(id="approval-office", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                       args={"channel": cfg.office_channel, "subject": tid, "amount": money,
                             "reason": f"Office customer {self.customer}: {what} (ticket {tid}, order {self.order_id})"[:2000]})
            post = steps + tail
            if accounts:
                # D3: P4 first, then P8: the #accounts request goes out once Tomás approves; money waits for it
                acc = Step(id="approval-accounts", tool=APPROVAL_TOOL, scope=f"ticket:{tid}",
                           args={"channel": cfg.accounts_channel, "subject": tid, "amount": money,
                                 "reason": f"{what} (ticket {tid}, order {self.order_id}); office approval given"[:2000]})
                post = [acc, *post]
                data["await_accounts"] = "approval-accounts"
            data["approval_step"] = "approval-office"
            ack = ("Thanks for getting in touch. Changes on office accounts are approved by your account manager "
                   "first, so we've asked for that, and we'll confirm here as soon as it's done.")
            return Plan(
                entity=f"ticket:{tid}", summary=f"{head}; #{cfg.office_channel} approval requested, ticket {tid} pending",
                rules=rules, rule_set=self.rs_id,
                pre=self._pre() + [req, reply_step(tid, "reply-ack", cfg, ack, rules),
                                   status_step(tid, "status-ack", PENDING)],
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
        gate = (f"Amounts of {euro(cfg.limit or 0)} or more are" if big else
                f"Refunds for missing items over {euro(cfg.missing_limit or 0)} are")
        ack = (f"Thanks for getting in touch, and sorry about this. {gate} approved by our accounts team first, so "
               f"{euro(money)} is with them now, and we'll confirm here as soon as it's done.")
        return Plan(
            entity=f"ticket:{tid}", summary=f"{head}; #{cfg.accounts_channel} approval requested, ticket {tid} pending",
            rules=rules, rule_set=self.rs_id,
            pre=self._pre() + [req, reply_step(tid, "reply-ack", cfg, ack, rules),
                               status_step(tid, "status-ack", PENDING)],
            approval=Approval(request=req, id_field="approval_id", amount_cents=money),
            post=steps + tail, on_rejected=reject,
            rejected_summary=f"{','.join(rules)}: approval rejected for ticket {tid}; no money moved; handed to a "
                             f"person ({HANDOFF})",
            final_status=final, data=data,
        )

    # ---------------------------------------------------------------- P5 skip -------------------
    async def skip(self, via_cancel: bool = False) -> Plan:
        rules = ["R2", "P5"] + (["P7"] if via_cancel else [])
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(rules + ["P15"], "delivery day unknown", _team_msg("we need to check your delivery day"))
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

    # ---------------------------------------------------------------- P6 pause ------------------
    async def pause(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        if b is None:
            return self.handoff(["P6", "P15"], "delivery day unknown", _team_msg("we need to check your delivery day"))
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
            # D6: no restart week given -> not guessed; ask until when and wait (pending)
            return self.ask(["P6"], "pause without a restart week; nothing changed",
                            "Thanks for getting in touch. Happy to pause your boxes: until when would you like the "
                            "pause to run? Just reply with the week you'd like them to restart and we'll set it up. "
                            "Nothing has been changed yet.", "pause_until")
        until_week = tm.iso_week(until)
        body = f"We've paused your boxes from {tm.box_label(box)}; they restart in week {until_week}."
        if past:
            body = f"{self._packed(upcoming, box)} Your boxes are paused from then and restart in week {until_week}."
        record(self.ctx, self, "pause", self.delivery_day(), tm.iso_week(box),
               f"pause from {tm.box_label(box)} until {until_week} (sub {self.sub_id})", past)
        step = Step(id="pause", tool="subscription_pause", args={"subscription_id": self.sub_id, "until_week": until_week},
                    scope=f"ticket:{self.tid}/pause:{until_week}")
        return self.act(["R2", "P6"], [step], body,
                        f"pause subscription {self.sub_id} from {tm.iso_week(box)} until {until_week}"
                        + (" (after cutoff: following week)" if past else ""), data={"until_week": until_week},
                        what=f"pause subscription {self.sub_id} until {until_week}")

    # ---------------------------------------------------------------- P7 cancel -----------------
    async def cancel(self) -> Plan:
        h = await self.subscription()
        if h:
            return h
        b = await self.box()
        body = "We've cancelled your subscription, so no more boxes will be sent."
        rules = ["P7"]
        if b is not None:
            box, past, upcoming = b
            rules = ["R2", "P7"]
            if past:
                body = (f"We've cancelled your subscription. Your {tm.box_label(upcoming)} box is already past its "
                        "packing cutoff, so it will still arrive and is not refunded; nothing after it will be sent.")
            else:
                body = (f"We've cancelled your subscription, starting with your {tm.box_label(upcoming)} box: no more "
                        "boxes will be sent.")
            record(self.ctx, self, "cancel", self.delivery_day(), tm.iso_week(box),
                   f"cancel from {tm.box_label(box)} (sub {self.sub_id})", past)
        else:
            record(self.ctx, self, "cancel", None, None, f"cancel (sub {self.sub_id})")
        step = Step(id="cancel", tool="subscription_cancel", args={"subscription_id": self.sub_id},
                    scope=f"ticket:{self.tid}/cancel")
        return self.act(rules, [step], body, f"cancel subscription {self.sub_id}; no money moved",
                        what=f"cancel subscription {self.sub_id}")

    # ---------------------------------------------------------------- P9 address ----------------
    async def address(self) -> Plan:
        """P9: the ticket customer's own order (checked before), its R2 cutoff not passed, a complete address."""
        addr = (self.reading.get("new_address") or "").strip()
        if not self.order:
            return self.handoff(["P9", "P15"], "address change without a known order; not applied",
                                _team_msg("we need to check which order this is"))
        cuts = await self.cutoffs()
        box = self.order_box()
        if box is None:
            sub_plan = await self.subscription()
            if sub_plan is None and self.delivery_day():
                box = tm.first_box_on_or_after(self.created_local.date(), self.delivery_day())
        if box is None:
            return self.handoff(["P9", "R2"], "order's delivery day unknown; address not changed",
                                _team_msg("we need to check which delivery this is"))
        day = tm.DAYS[box.weekday()]
        closed = day not in cuts or self.created_local >= tm.cutoff_for(box, cuts[day], self.tz)
        if closed:
            return self.handoff(
                ["P9", "R2"], f"address change after the packing cutoff of order {self.order_id}; not applied",
                f"Thanks for letting us know. Your {tm.box_label(box)} box is already past its packing cutoff, so we "
                f"can't change its address from here; we've passed your message to our team so the new address can "
                f"be set for the following week, and {TEAM_TODAY}.",
            )
        if not addr or not rd.address_complete(addr):
            return self.ask(["P9"], "new address missing or incomplete; nothing changed",
                            "Thanks for getting in touch. Could you reply with the full new delivery address "
                            "(street, town and Eircode)? We'll update it as soon as we have it.", "address")
        record(self.ctx, self, "address", day, tm.iso_week(box), f"address change for order {self.order_id}")
        step = Step(id="address", tool="orders_update_address", args={"order_id": self.order_id, "address": addr},
                    scope=f"ticket:{self.tid}/address")
        return self.act(["R2", "P9"], [step],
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

    # ---------------------------------------------------------------- P10 / R1 swap -------------
    def _ask_meal(self) -> Plan:
        return self.ask(["P10"], "swap without a clear requested meal; nothing changed",
                        "Thanks for getting in touch. Could you let us know which meal you'd like swapped in? Just "
                        "reply with its name and we'll check it against your allergens and sort it. Nothing has been "
                        "changed yet.", "swap_meal")

    async def swap(self) -> Plan:
        self.reading["swap_to"] = [w for w in self.reading.get("swap_to") or [] if not vague_meal(w)]
        h = await self.subscription()
        if h:
            # nothing to check or change without a meal: ask which one first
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
            return self.handoff(["R1", "P10"], "subscription's declared allergens unreadable; no swap",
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
            return self.handoff(["R1", "P10"], f"cannot confirm that {', '.join(unknown)} is free of every declared "
                                "allergen; no swap",
                                "Thanks for getting in touch. We want to double-check that meal against the allergens "
                                f"on your account before we swap anything, so we've passed your ticket to our team and "
                                f"{TEAM_TODAY}. Your box hasn't been changed.")
        if chosen is None:
            parts = "; ".join(f"{n} contains {', '.join(h)}" for n, h in refused)
            rules = self._rules(["P2", "R1", "P10"])
            return Plan(
                entity=f"ticket:{self.tid}",
                summary=f"{','.join(rules)}: swap refused ({parts}: declared allergen); no swap; ticket {self.tid} "
                        f"{SOLVED}",
                rules=rules, rule_set=self.rs_id, pre=self._pre(),
                post=[
                    reply_step(self.tid, "reply-refuse", self.cfg,
                               f"Thanks for getting in touch. We can't make that swap: {parts}, which is an allergen "
                               "on your account, and we never pack a meal containing one of your allergens. Your box "
                               "stays as it is. If you'd like a different meal, just reply with its name.", rules),
                    status_step(self.tid, "status-refuse", SOLVED),
                ],
                final_status=SOLVED,
                data={"refused": [n for n, _ in refused]},
            )
        b = await self.box()
        if b is None:
            return self.handoff(["P10", "P15"], "delivery day unknown", _team_msg("we need to check your delivery day"))
        box, past, upcoming = b
        body = f"We've swapped in {chosen}; it will be in your {tm.box_label(box)} box."
        if past:
            body = f"{self._packed(upcoming, box)} We've swapped in {chosen} for that box."
        if refused:
            body = (f"We couldn't use {', '.join(n for n, _ in refused)} because it contains an allergen on your "
                    f"account, so we went with your next choice. " + body)
        record(self.ctx, self, "swap", self.delivery_day(), tm.iso_week(box), f"swap in {chosen} (sub {self.sub_id})",
               past)
        step = Step(id="swap", tool="subscription_swap", args={"subscription_id": self.sub_id, "meal": chosen},
                    scope=f"ticket:{self.tid}/swap")
        return self.act(["R1", "R2", "P10"], [step], body,
                        f"swap subscription {self.sub_id} to {chosen} for week {tm.iso_week(box)}"
                        + (" (after cutoff: following week)" if past else ""),
                        what=f"swap {chosen} into subscription {self.sub_id}")

    # ---------------------------------------------------------------- R3 / P11 / P12 ------------
    async def complaint(self, kind: str) -> Plan:
        rule = "P11" if kind == "missing" else "P12"
        rules = ["R3", rule]
        delivered = first(self.order, "delivered_at", "delivered")
        dl = tm.to_dt(delivered, self.order.get("tz") or self.tz) if delivered else None
        if dl is None:
            return self.handoff(rules + ["P15"], "order has no delivered_at; no money",
                                _team_msg("we need to check this delivery"))
        window = self.cfg.claim_window
        if window is None:
            return self.handoff(rules + ["P15"], "claim window unknown; no money", _team_msg("we need to check this"))
        age = self.created - dl
        if age < timedelta(0) or age > timedelta(days=window):
            # D9: within 7x24h of delivered_at (exactly 7 days is inside); later claims go to a person
            return self.handoff(["R3"], f"claim {age} after delivery (window {window} days); no money",
                                f"Thanks for getting in touch, and sorry about this. Claims about missing or spoiled "
                                f"items need to reach us within {window} days of delivery and this one is outside "
                                f"that window, so we've passed it to our team and a teammate will look at it and "
                                f"follow up with you today.")
        if order_flag(self.order, "gift_card") or order_flag(self.order, "final_sale"):
            flag = "gift card" if order_flag(self.order, "gift_card") else "final sale"
            return self.handoff(rules + ["P15"], f"{flag} order; no money",
                                _team_msg("this order needs a closer look from our team"))
        lines, why = claim_lines(self.order, None, self.text, self.reading, kind)
        if lines is None:
            hit = await locate_subscription(self.ctx, self.d.payload or {}, self.ticket, self.order, self.order_id,
                                            self.customer, self.text)
            if hit is not None:
                lines, why = claim_lines(self.order, hit[1], self.text, self.reading, kind)
        if (not lines and kind == "spoiled" and self.cfg.photo_required and not self.reading["photo"]
                and not self.reading.get("secondary")):
            # P12: without a photo the app asks for one first (and moves no money), whatever else is unknown
            remedy = ("refund the meal to the card you paid with" if self.cfg.spoiled_to_card else
                      "add store credit for the meal to your account")
            rules = _uniq(rules + (["CHG2-2"] if self.cfg.spoiled_to_card else []))
            return self.ask(rules, "spoiled item without a photo; no money",
                            "We're so sorry your meal wasn't right. Could you reply with a photo of it, and tell us "
                            f"which meal it was? As soon as we have it we'll {remedy}. Nothing has moved yet.",
                            "photo")
        if lines is None and why == "price":
            return self.handoff(rules, "the meal's price cannot be read from the system; no money",
                                _team_msg("we need to check the price of that meal"))
        if not lines:
            return self.ask(rules, "meal not identified; no money",
                            f"We're sorry about this. Could you tell us which meal was "
                            f"{'missing' if kind == 'missing' else 'spoiled'}? As soon as we know we'll sort it out.",
                            "missing_meal")
        kinds = {ln["kind"] for ln in lines}
        rules = _uniq(["R3"] + [r for k, r in (("missing", "P11"), ("spoiled", "P12")) if k in kinds])
        missing = [ln for ln in lines if ln["kind"] == "missing"]
        spoiled = [ln for ln in lines if ln["kind"] == "spoiled"]
        need_photo = bool(spoiled) and self.cfg.photo_required and not self.reading["photo"]
        to_card = self.cfg.spoiled_to_card
        if spoiled and to_card:
            rules = _uniq(rules + ["CHG2-2"])
        if need_photo and not missing:
            remedy = ("refund the meal to the card you paid with. Nothing has been refunded yet." if to_card else
                      "add store credit for the meal to your account. Nothing has been credited yet.")
            return self.ask(rules, "spoiled item without a photo; no money",
                            "We're so sorry your meal wasn't right. Could you reply with a photo of it? As soon as we "
                            f"have it we'll {remedy}", "photo")
        if need_photo:
            spoiled = []
        pay, err = await read(self.ctx, "payments_get", {"order_id": self.order_id})
        remaining = remaining_of(pay)
        if remaining is None:
            return self.handoff(rules + ["P15"], f"payments for order {self.order_id} unreadable ({err}); no money",
                                _team_msg("we need to check the payment on this order"))
        if remaining <= 0:
            return self.handoff(rules + ["P15"], f"nothing left to refund on order {self.order_id}; no money",
                                _team_msg("we need to check the payment on this order"))

        def label(ls: list[dict]) -> str:
            named = [ln["name"] for ln in ls if ln["name"] and not is_generic(ln["name"])]
            n = sum(ln["n"] for ln in ls)
            if named and len(ls) <= 3:
                return ", ".join(f"{ln['n']} x {ln['name']}" if ln["n"] > 1 else ln["name"] for ln in ls)
            return f"{n} meal{'s' if n != 1 else ''}"

        steps: list[Step] = []
        done: list[str] = []
        descs: list[str] = []
        left = remaining
        missing_amount = sum(ln["unit"] * ln["n"] for ln in missing)
        if to_card:
            # CHG2-2: spoiled (with photo) goes to the card too; one refund per box (P3)
            groups = [(missing + spoiled, REFUND_TOOL, "refund")]
        else:
            groups = [(missing, REFUND_TOOL, "refund"), (spoiled, CREDIT_TOOL, "credit")]
        for ls, tool, sid in groups:
            if not ls:
                continue
            amount = sum(ln["unit"] * ln["n"] for ln in ls)
            capped = min(amount, left)
            if capped <= 0:
                continue
            left -= capped
            what = label(ls)
            prior = self.ctx.memory_get(f"claim:{self.order_id}:{sid}")
            if prior and prior not in (self.tid, self.merged_from):
                return self.handoff(rules + ["P3"], f"order {self.order_id} already had a {sid} on ticket {prior}; no "
                                    "second money action", _team_msg("we already have a claim for this box"))
            ms = [ln for ln in ls if ln["kind"] == "missing"]
            sp = [ln for ln in ls if ln["kind"] == "spoiled"]
            if sid == "refund" and sp:
                parts = ([f"missing {label(ms)}"] if ms else []) + [f"spoiled {label(sp)}"]
                both = " and ".join(parts)
                reason = (f"{both[0].upper()}{both[1:]} on order {self.order_id}, ticket {self.tid} (card refund at "
                          "meal price" + (", photo received)" if sp else ")"))
                sorry = (f"We're sorry {label(ms)} didn't make it into your box and about the spoiled {label(sp)}; "
                         "thanks for the photo." if ms else
                         f"We're sorry about the spoiled {label(sp)}, and thanks for the photo.")
                done.append(f"{sorry} We've refunded {euro(capped)} to the card you paid with; it's on its way and "
                            "can take a few days to show.")
                descs.append(f"card refund {euro(capped)} for {both}")
            elif sid == "refund":
                reason = f"Missing {what} on order {self.order_id}, ticket {self.tid} (card refund at meal price)"
                done.append(f"We're sorry {what} didn't make it into your box. We've refunded {euro(capped)} to the "
                            "card you paid with; it's on its way and can take a few days to show.")
                descs.append(f"card refund {euro(capped)} for missing {what}")
            else:
                reason = f"Spoiled {what} on order {self.order_id}, ticket {self.tid} (store credit, photo received)"
                done.append(f"We're sorry about the spoiled {what}, and thanks for the photo. We've added "
                            f"{euro(capped)} in store credit to your account.")
                descs.append(f"store credit {euro(capped)} for spoiled {what}")
            steps.append(Step(id=sid, tool=tool, args={"order_id": self.order_id, "amount": capped,
                                                       "reason": reason[:2000]},
                              scope=f"order:{self.order_id}/{sid}", money_cents=capped))
            if capped < amount:
                descs[-1] += f" (capped at the remaining {euro(remaining)}; claim was {euro(amount)})"
        if not steps:
            return self.handoff(rules + ["P15"], "nothing left to pay on this order", _team_msg("we need to check this"))
        if need_photo:
            done.append("For the spoiled item, could you reply with a photo? We'll "
                        + ("refund it to your card" if to_card else "add store credit for it") + " as soon as we have it.")
        for s in steps:
            self.ctx.memory_put(f"claim:{self.order_id}:{s.id}", self.tid)
        has_refund = any(s.tool == REFUND_TOOL for s in steps)
        final = PENDING if has_refund or need_photo else SOLVED
        if has_refund:
            # P11/D10: pending until the refund.settled webhook, then solved
            self.ctx.memory_put(f"refund-ticket:{self.order_id}", self.tid)
        desc = "; ".join(descs)
        # CHG2-1: the missing part of the refund (as refunded, after the cap) over €20 needs #accounts
        missing_over = self.cfg.missing_needs_accounts(min(missing_amount, remaining))
        return self.act(rules, steps, " ".join(done), f"{desc} on order {self.order_id}", data={"kind": kind},
                        what=desc, final=final, missing_over=missing_over)


# ====================================================================== P14 report ============
async def packing_report(d: Delivery, ctx: Any) -> Plan | Outcome:
    rs_id, p = ctx.rule_set()
    tz = str(p.get("timezone") or _DEFAULT_TZ)
    kitchen, _ = await read(ctx, "kitchen_get_cutoffs", {})
    cuts = tm.cutoff_map(p, kitchen if isinstance(kitchen, dict) else None, cfg_for(ctx, rs_id, p).pinned_cutoffs())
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
    lines = [f"Packing report {week}: skips, pauses, cancellations, swaps and address changes made by the desk, "
             "per delivery day."]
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
    """Before any money step: the approvals are not rejected (P4/P8), the #accounts approval that follows an
    office approval has been given (D3; waits while pending), then cap at what remains (P11)."""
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
    """decide() crashed: hand the ticket to a person (P15: reply, open; no money). Other kinds: no action."""
    p = d.payload or {}
    tid = payload_ticket_id(p) if d.kind == "ticket.created" else None
    if not tid:
        return None
    plan = handoff_plan(tid, Cfg(_params_from_file()), "", ["P15"], f"could not decide automatically ({error[:120]})")
    for s in plan.post:
        s.optional = True
    return plan
