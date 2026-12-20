"""Domain code for this product: written by the builder from mold/ (see KERNEL.md)."""

from app.kernel.contract import Delivery, Outcome


def entity_of(d: Delivery) -> str | None:
    return None


async def decide(d: Delivery, ctx) -> Outcome:
    return Outcome("rejected", f"not implemented yet: {d.kind}")
