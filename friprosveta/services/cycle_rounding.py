"""Convert aggregated Studis billing credits into whole scheduling cycles."""

from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN

from django.utils.translation import gettext as _


SHARE_PRECISION = Decimal('0.000000001')


def rounded_teaching_credits(amounts, *, credits_per_cycle=1):
    """Round a course/type/style total, never each teacher's billing entry.

    Keep whole credits intact. Distribute the rounding remainder in proportion
    to the teachers' fractional credits (or total credits when all are whole).
    Two-assistant cycles require two teaching credits per physical section.
    """
    amounts = {key: Decimal(value) for key, value in amounts.items() if value > 0}
    total = sum(amounts.values(), Decimal(0))
    if not total:
        return {}
    divisor = Decimal(credits_per_cycle)
    target = (total / divisor).to_integral_value(rounding=ROUND_CEILING) * divisor
    extra = target - total
    if not extra:
        return dict(amounts)

    weights = {key: value % 1 for key, value in amounts.items() if value % 1}
    if not weights:
        weights = amounts
    weight_sum = sum(weights.values(), Decimal(0))
    rounded = dict(amounts)
    remaining = extra
    keys = sorted(weights)
    for index, key in enumerate(keys):
        addition = remaining if index == len(keys) - 1 else (
            extra * weights[key] / weight_sum
        ).quantize(SHARE_PRECISION, rounding=ROUND_DOWN)
        rounded[key] += addition
        remaining -= addition
    if credits_per_cycle == 2:
        sections = target / divisor
        # Each assistant can teach at most one credit on each section. When the
        # source itself fits that bound, redistribute rounding-only excess to
        # the other assistants rather than authorizing an impossible team.
        if len(amounts) >= 2 and all(value <= sections for value in amounts.values()):
            excess = Decimal(0)
            for key in sorted(rounded):
                if rounded[key] > sections:
                    excess += rounded[key] - sections
                    rounded[key] = sections
            for key in sorted(rounded):
                addition = min(excess, sections - rounded[key])
                rounded[key] += addition
                excess -= addition
    return rounded


def teaching_units(activity_type, quota):
    """Pack rounded (teacher ID, instruction style) credits into realizations.

    Used for both initial creation and later /cycles reconciliation. Shares in
    each unit sum to one credit, or two for the two-assistant teaching style.
    """
    from frinajave.models import ACTIVITY_TEACHERS_SIZE, INSTRUCTION_STYLE

    styles = dict(INSTRUCTION_STYLE)
    units = []
    for style in styles:
        slots = []
        fractions = []
        for (teacher_id, entry_style), amount in sorted(quota.items()):
            if entry_style != style or amount <= 0:
                continue
            slots.extend([{str(teacher_id): Decimal(1)} for _ in range(int(amount))])
            if amount % 1:
                fractions.append((str(teacher_id), amount % 1))
        while fractions:
            shares = {}
            remaining = Decimal(1)
            while remaining and fractions:
                tid, amount = fractions[0]
                credit = min(amount, remaining)
                shares[tid] = credit
                remaining -= credit
                if credit == amount:
                    fractions.pop(0)
                else:
                    fractions[0] = (tid, amount - credit)
            if remaining:
                raise ValueError(_("Rounded teaching shares do not form a complete scheduling cycle."))
            slots.append(shares)
        if style == 2:
            if len(slots) % 2:
                raise ValueError(_("Two-assistant teaching entitlement must cover both assistants on each cycle."))
            paired = []
            while slots:
                remaining_counts = Counter(tid for shares in slots for tid in shares)
                slots.sort(key=lambda shares: (-max(remaining_counts[tid] for tid in shares), tuple(shares)))
                first = slots.pop(0)
                partner = next((i for i, shares in enumerate(slots) if len(set(first) | set(shares)) >= 2), None)
                if partner is None:
                    raise ValueError(_("A two-assistant cycle needs at least two distinct teachers."))
                combined = Counter(first)
                combined.update(slots.pop(partner))
                paired.append(dict(combined))
            slots = paired
        if slots and (activity_type, styles[style]) not in ACTIVITY_TEACHERS_SIZE:
            raise ValueError(_("Instruction style is unsupported for this exercise type."))
        for shares in slots:
            units.append({"style": style, "shares": {tid: str(credit) for tid, credit in shares.items()}})
    return units
