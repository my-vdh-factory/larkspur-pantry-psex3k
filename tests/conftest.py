"""Test harness: the real kernel Engine against an in-memory fake of the client's world."""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
from pathlib import Path

import pytest

from app.domain import handlers
from app.kernel.engine import Engine
from app.kernel.state import State
from app.kernel.world import World

ROOT = Path(__file__).resolve().parent.parent
TOOLS = json.loads((ROOT / "mold" / "tools.json").read_text())
PARAMS = json.loads((ROOT / "app" / "domain" / "params.json").read_text())


class Outage(Exception):
    retryable = True


class FakeWorld:
    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}
        self.subs: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.approvals: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, int] = {}
        self.idem: dict[tuple[str, str], object] = {}
        self._ids = itertools.count(1)

    async def list_tools(self):
        return TOOLS

    # ------------------------------------------------------------ helpers for tests
    def mutations(self, tool: str | None = None) -> list[dict]:
        """Calls that changed something (first time per idempotency key)."""
        seen, out = set(), []
        for t, a in self.calls:
            k = a.get("idempotency_key")
            if not k or (t, k) in seen:
                continue
            seen.add((t, k))
            if tool is None or t == tool:
                out.append(a)
        return out

    def money_calls(self) -> list[dict]:
        return self.mutations("payments_refund") + self.mutations("payments_issue_credit")

    def replies(self, tid: str) -> list[str]:
        return [a["text"] for a in self.mutations("helpdesk_reply") if a["ticket_id"] == tid]

    def status(self, tid: str) -> str | None:
        return self.tickets.get(tid, {}).get("status")

    # ------------------------------------------------------------ the tools
    async def call(self, tool: str, args: dict | None = None):
        args = dict(args or {})
        self.calls.append((tool, args))
        if self.fail.get(tool):
            self.fail[tool] -= 1
            raise Outage(f"{tool}: 503 service unavailable")
        key = args.get("idempotency_key")
        if key and (tool, key) in self.idem:
            return copy.deepcopy(self.idem[(tool, key)])
        res = self._do(tool, args)
        if key:
            self.idem[(tool, key)] = copy.deepcopy(res)
        return copy.deepcopy(res)

    def _do(self, tool: str, a: dict):
        if tool == "helpdesk_get_ticket":
            return self.tickets.get(a["ticket_id"]) or {"error": "ticket_unknown"}
        if tool == "helpdesk_search":
            q = a["query"]
            def keys(t):
                inner = t.get("ticket") if isinstance(t.get("ticket"), dict) else {}
                return (t.get("order_id"), t.get("customer"), inner.get("order_id"), inner.get("customer"))
            return {"ticket_ids": [t["id"] for t in self.tickets.values() if q in keys(t)]}
        if tool == "orders_get":
            return self.orders.get(a["order_id"]) or {"error": "order_unknown"}
        if tool == "orders_get_subscription":
            return self.subs.get(a["subscription_id"]) or {"error": "subscription_unknown"}
        if tool == "payments_get":
            return self.payments.get(a["order_id"]) or {"error": "order_unknown"}
        if tool == "kitchen_get_cutoffs":
            return {"cutoffs": {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}, "tz": "Europe/Dublin"}
        if tool == "teamchat_request_approval":
            aid = f"A-{next(self._ids)}"
            self.approvals[aid] = {"approval_id": aid, "status": "pending", **{k: a[k] for k in ("channel", "subject", "amount")}}
            return {"approval_id": aid, "status": "pending"}
        if tool == "teamchat_get_approval":
            return self.approvals.get(a["approval_id"]) or {"error": "approval_unknown"}
        if tool == "helpdesk_reply":
            t = self.tickets[a["ticket_id"]]
            if t.get("merged_into"):
                return {"error": "ticket_merged"}
            t["reply_count"] = t.get("reply_count", 0) + 1
            return {"ok": True}
        if tool == "helpdesk_set_status":
            self.tickets[a["ticket_id"]]["status"] = a["status"]
            return {"ok": True}
        if tool == "helpdesk_merge":
            self.tickets[a["ticket_id"]]["merged_into"] = a["into_ticket_id"]
            self.tickets[a["ticket_id"]]["status"] = "closed"
            return {"ok": True}
        if tool in ("payments_refund", "payments_issue_credit"):
            p = self.payments[a["order_id"]]
            if a["amount"] > p["remaining"]:
                return {"error": "exceeds_remaining"}
            p["remaining"] -= a["amount"]
            p["refunded" if tool == "payments_refund" else "credited"] += a["amount"]
            return {"refund_id": f"R-{next(self._ids)}", "amount": a["amount"]}
        if tool in ("subscription_skip", "subscription_pause", "subscription_cancel", "subscription_swap",
                    "orders_update_address", "kitchen_file_packing_report", "teamchat_post"):
            return {"ok": True}
        return {"error": f"unknown tool {tool}"}

    # ------------------------------------------------------------ seed data
    def seed(self, customer="C-1", order="O-1", sub="S-1", day="tue", delivered_at="2026-03-03T10:00:00",
             remaining=4800, allergens=("peanut",)):
        self.orders[order] = {
            "id": order, "customer": customer, "total": 4800, "delivered_at": delivered_at, "tz": "Europe/Dublin",
            "final_sale": False, "gift_card": False, "address": "1 Old Road, Dublin", "subscription_id": sub,
            "items": [
                {"meal": "Chicken Curry", "price": 1200, "qty": 1},
                {"meal": "Veggie Lasagne", "price": 1200, "qty": 1},
                {"meal": "Salmon Teriyaki", "price": 1500, "qty": 1},
                {"meal": "Beef Stew", "price": 900, "qty": 1},
            ],
        }
        self.subs[sub] = {
            "id": sub, "customer": customer, "status": "active", "delivery_day": day, "allergens": list(allergens),
            "meals": ["Chicken Curry", "Veggie Lasagne", "Salmon Teriyaki", "Beef Stew"],
            "menu": [
                {"name": "Satay Noodles", "allergens": ["peanut", "soy"]},
                {"name": "Mushroom Risotto", "allergens": ["dairy"]},
                {"name": "Thai Green Curry", "allergens": ["fish"]},
            ],
        }
        self.payments[order] = {"order_id": order, "paid": 4800, "refunded": 0, "credited": 0, "remaining": remaining}

    def ticket(self, tid, text, created_at, order="O-1", customer="C-1", **extra):
        self.tickets[tid] = {"id": tid, "customer": customer, "order_id": order, "channel": "email", "text": text,
                             "status": "new", "reply_count": 0, "merged_into": None, "created_at": created_at, **extra}


class Env:
    def __init__(self, tmp_path):
        self.world = FakeWorld()
        self.loop = asyncio.new_event_loop()
        self.engine = Engine(World(self.world), State(tmp_path / "state.db"), PARAMS, handlers, product_id="larkspur")
        self._rid = itertools.count(1)

    def deliver(self, kind: str, payload: dict, now: str = "2026-03-09T12:00:00Z", rid: str | None = None) -> dict:
        raw = {"request_id": rid or f"req-{next(self._rid)}", "kind": kind, "virtual_now": now, "payload": payload}
        return self.loop.run_until_complete(self.engine.handle(raw))

    def ticket(self, tid: str, order: str = "O-1", now: str = "2026-03-09T12:00:00Z", rid: str | None = None) -> dict:
        return self.deliver("ticket.created", {"ticket_id": tid, "order_id": order}, now, rid)

    def decide(self, aid: str, decision: str, event_id: str | None = None, subject: str | None = None) -> dict:
        self.world.approvals[aid]["status"] = decision
        payload = {"approval_id": aid, "decision": decision}
        if event_id:
            payload["event_id"] = event_id
        if subject:
            payload["subject"] = subject
        return self.deliver("approval.decided", payload)

    def run_jobs(self) -> int:
        self.engine.s._exec("UPDATE jobs SET next_at=0")
        return self.loop.run_until_complete(self.engine.run_due_jobs())

    def approval_requests(self) -> list[dict]:
        return self.world.mutations("teamchat_request_approval")

    def close(self):
        self.loop.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.world.seed()
    yield e
    e.close()
