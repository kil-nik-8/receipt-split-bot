"""Exact integer-kopeck splitting, proportional tips/discounts, and debt simplification."""
from __future__ import annotations

from collections import defaultdict


def split_weighted(amount: int, weights: dict[int, int]) -> dict[int, int]:
    """Distribute an integer kopeck amount (positive or negative) by positive integer weights.

    Uses the Largest Remainder Method with deterministic tie-breaking by member ID so
    sum(result.values()) == amount always holds without losing a single kopeck.
    """
    if type(amount) is not int:
        raise ValueError("Сумма должна быть целым числом копеек.")
    positive = {m: w for m, w in weights.items() if type(w) is int and w > 0}
    if not positive:
        raise ValueError("Нужен хотя бы один участник с положительной долей.")
    if amount == 0:
        return {m: 0 for m in sorted(positive)}

    sign = 1 if amount > 0 else -1
    abs_amount = abs(amount)
    total_weight = sum(positive.values())

    floors: dict[int, int] = {}
    remainders: list[tuple[int, int]] = []
    for member_id in sorted(positive):
        num = abs_amount * positive[member_id]
        base, rem = divmod(num, total_weight)
        floors[member_id] = base
        remainders.append((-rem, member_id))

    leftover = abs_amount - sum(floors.values())
    remainders.sort()
    for _, member_id in remainders[:leftover]:
        floors[member_id] += 1

    return {member_id: sign * val for member_id, val in floors.items()}


def split_equal(amount: int, members: list[int] | set[int]) -> dict[int, int]:
    return split_weighted(amount, {m: 1 for m in members})


def apply_adjustment(base_shares: dict[int, int], adjustment: int) -> dict[int, int]:
    """Apply a tip (>0) or discount (<0) proportionally to non-zero base shares."""
    if adjustment == 0:
        return dict(base_shares)
    positive = {m: v for m, v in base_shares.items() if v > 0}
    if not positive:
        return dict(base_shares)
    if sum(positive.values()) + adjustment < 0:
        raise ValueError("Скидка не может превышать сумму позиций.")
    deltas = split_weighted(adjustment, positive)
    result = dict(base_shares)
    for m, delta in deltas.items():
        result[m] = max(0, result.get(m, 0) + delta)
    return result


def compute_items_shares(
    items: list[dict],
    claims: dict[int, dict[int, int]],
    adjustment: int = 0,
) -> tuple[dict[int, int], int, int]:
    """Compute per-member shares for item-based splitting with portion weights.

    Returns (shares_by_member, unclaimed_count, unclaimed_amount).
    """
    active_paid = [it for it in items if not it.get("dropped") and it["amount"] > 0]
    active_subtotal = sum(it["amount"] for it in active_paid)

    totals: dict[int, int] = defaultdict(int)
    unclaimed_count = 0
    unclaimed_amount = 0

    for item in active_paid:
        item_claims = {m: w for m, w in claims.get(item["id"], {}).items() if w > 0}
        if not item_claims:
            unclaimed_count += 1
            unclaimed_amount += item["amount"]
            continue
        parts = split_weighted(item["amount"], item_claims)
        for member_id, part in parts.items():
            totals[member_id] += part

    shares = dict(totals)
    if adjustment != 0 and shares and active_subtotal > 0:
        claimed_sum = sum(shares.values())
        if unclaimed_count == 0:
            adj_for_claimed = adjustment
        else:
            adj_for_claimed = round(adjustment * claimed_sum / active_subtotal)
        if claimed_sum + adj_for_claimed >= 0:
            shares = apply_adjustment(shares, adj_for_claimed)

    return shares, unclaimed_count, unclaimed_amount


def simplify_debts(net_balances: dict[int, int]) -> list[tuple[int, int, int]]:
    """Minimize the number of transfers given net balances (positive = creditor, negative = debtor).

    Returns list of (debtor_id, creditor_id, amount).
    """
    debtors = {m: -bal for m, bal in net_balances.items() if bal < 0}
    creditors = {m: bal for m, bal in net_balances.items() if bal > 0}
    transfers: list[tuple[int, int, int]] = []

    # Pass 1: exact opposite pairs settle in a single transfer.
    for d in sorted(list(debtors)):
        amt = debtors.get(d, 0)
        if amt <= 0:
            continue
        match = next((c for c in sorted(creditors) if creditors[c] == amt), None)
        if match is not None:
            transfers.append((d, match, amt))
            del debtors[d]
            del creditors[match]

    # Pass 2: greedily match largest debtor with largest creditor.
    while debtors and creditors:
        d = max(debtors, key=lambda m: (debtors[m], -m))
        c = max(creditors, key=lambda m: (creditors[m], -m))
        amt = min(debtors[d], creditors[c])
        transfers.append((d, c, amt))
        debtors[d] -= amt
        creditors[c] -= amt
        if debtors[d] == 0:
            del debtors[d]
        if creditors[c] == 0:
            del creditors[c]

    transfers.sort(key=lambda t: (-t[2], t[0], t[1]))
    return transfers


def pairwise_debts(edges: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """Net opposite transfers per pair of members without cross-member simplification."""
    pair_net: dict[tuple[int, int], int] = defaultdict(int)
    for debtor, creditor, amount in edges:
        if debtor == creditor or amount <= 0:
            continue
        if debtor < creditor:
            pair_net[(debtor, creditor)] += amount
        else:
            pair_net[(creditor, debtor)] -= amount

    result: list[tuple[int, int, int]] = []
    for (lo, hi), net in pair_net.items():
        if net > 0:
            result.append((lo, hi, net))
        elif net < 0:
            result.append((hi, lo, -net))
    result.sort(key=lambda t: (-t[2], t[0], t[1]))
    return result
