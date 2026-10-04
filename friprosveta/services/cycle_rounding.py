"""Convert aggregated Studis billing credits into whole scheduling cycles."""

from decimal import Decimal, ROUND_CEILING, ROUND_DOWN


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
