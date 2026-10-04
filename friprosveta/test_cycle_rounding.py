from decimal import Decimal

from django.test import SimpleTestCase

from friprosveta.services.cycle_rounding import rounded_teaching_credits


class CycleRoundingTests(SimpleTestCase):
    def test_two_half_teachers_still_share_one_cycle(self):
        raw = {'A': Decimal('.5'), 'B': Decimal('.5')}
        self.assertEqual(rounded_teaching_credits(raw), raw)

    def test_total_not_each_teacher_is_rounded_up(self):
        self.assertEqual(rounded_teaching_credits({'A': Decimal('.2'), 'B': Decimal('.3')}),
                         {'A': Decimal('.4'), 'B': Decimal('.6')})

    def test_whole_credits_are_preserved_and_only_remainder_is_shared(self):
        self.assertEqual(rounded_teaching_credits({'A': Decimal('1.2'), 'B': Decimal('.3')}),
                         {'A': Decimal('1.4'), 'B': Decimal('.6')})

    def test_two_assistant_total_rounds_to_whole_sections(self):
        rounded = rounded_teaching_credits(
            {'A': Decimal('1.5'), 'B': Decimal('1')}, credits_per_cycle=2,
        )
        self.assertEqual(sum(rounded.values()), Decimal(4))
        self.assertEqual(rounded, {'A': Decimal(2), 'B': Decimal(2)})

    def test_decimal_remainder_is_exact_and_deterministic(self):
        raw = {'A': Decimal('.1'), 'B': Decimal('.1'), 'C': Decimal('.1')}
        rounded = rounded_teaching_credits(raw)
        self.assertEqual(sum(rounded.values()), Decimal(1))
        self.assertTrue(all(amount > 0 for amount in rounded.values()))
        self.assertEqual(rounded, rounded_teaching_credits(dict(reversed(list(raw.items())))))

    def test_zero_entitlement_does_not_create_sections(self):
        self.assertEqual(rounded_teaching_credits({'A': Decimal(0)}), {})
