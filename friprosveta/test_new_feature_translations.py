import ast
import inspect
from io import StringIO
from pathlib import Path
import tokenize

from django.test import SimpleTestCase
from django.utils.translation import gettext, override, pgettext
from django.utils.translation.template import templatize


class NewFeatureTranslationCoverageTests(SimpleTestCase):
    def test_trade_templates_have_slovene_translations(self):
        templates = Path(__file__).resolve().parent.parent / 'timetable' / 'templates' / 'timetable' / 'trade_requests'
        messages = set()
        for template in templates.glob('*.html'):
            converted = '\n'.join(line.lstrip() for line in templatize(template.read_text()).splitlines())
            tokens = list(tokenize.generate_tokens(StringIO(converted).readline))
            for index, token in enumerate(tokens):
                if token.type == tokenize.NAME and token.string == 'gettext' and index + 2 < len(tokens):
                    argument = tokens[index + 2]
                    if argument.type == tokenize.STRING:
                        messages.add(ast.literal_eval(argument.string))
        with override('sl'):
            for message in sorted(messages):
                with self.subTest(message=message):
                    self.assertNotEqual(gettext(message), message)

    def test_new_cycle_and_group_preparation_strings_have_slovene_translations(self):
        from friprosveta import cycle_forms, cycle_models, cycle_views
        from friprosveta.services import (
            cycle_constraints, cycle_reconciliation, cycle_source, late_group_preparation,
            late_exercise_groups, student_redistribution,
        )
        from friprosveta.management.commands import (
            prepare_late_exercise_groups, assign_late_exercise_groups, redistribute_students,
        )

        sources = [inspect.getsource(module) for module in (
            cycle_forms, cycle_models, cycle_views, cycle_constraints, cycle_reconciliation,
            cycle_source, late_group_preparation, prepare_late_exercise_groups,
            late_exercise_groups, student_redistribution, assign_late_exercise_groups, redistribute_students,
        )]
        templates = Path(__file__).parent / 'templates' / 'friprosveta'
        messages = set()
        for source in sources:
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                    continue
                if node.func.id in ('_', 'gettext', 'gettext_lazy') and node.args and isinstance(node.args[0], ast.Constant):
                    messages.add((None, node.args[0].value))
                if node.func.id in ('pgettext', 'pgettext_lazy') and len(node.args) >= 2 and all(
                        isinstance(arg, ast.Constant) for arg in node.args[:2]):
                    messages.add((node.args[0].value, node.args[1].value))
        # templatize is designed for xgettext, not ast.parse: its untranslated
        # markup is replaced by dummy tokens rather than valid Python statements.
        for name in ('cycle_dashboard.html', 'course_cycles.html', '_cycle_field.html', '_cycle_style.html'):
            converted = '\n'.join(line.lstrip() for line in templatize((templates / name).read_text()).splitlines())
            tokens = list(tokenize.generate_tokens(StringIO(converted).readline))
            for index, token in enumerate(tokens):
                if token.type != tokenize.NAME or token.string not in ('gettext', 'pgettext'):
                    continue
                arguments = []
                cursor = index + 2  # Skip the function name and opening parenthesis.
                while cursor < len(tokens) and tokens[cursor].string != ')':
                    if tokens[cursor].type == tokenize.STRING:
                        arguments.append(ast.literal_eval(tokens[cursor].string))
                    cursor += 1
                if token.string == 'gettext' and len(arguments) == 1:
                    messages.add((None, arguments[0]))
                elif token.string == 'pgettext' and len(arguments) == 2:
                    messages.add((arguments[0], arguments[1]))
        with override('sl'):
            for context, message in sorted(messages, key=lambda pair: (pair[0] or '', pair[1])):
                if message == 'Semester':  # The word is identical in both languages.
                    continue
                translated = pgettext(context, message) if context else gettext(message)
                with self.subTest(message=message, context=context):
                    self.assertNotEqual(translated, message)
