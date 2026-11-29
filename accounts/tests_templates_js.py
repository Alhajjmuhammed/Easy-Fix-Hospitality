"""A literal closing script tag inside inline JavaScript (even in a comment or string) ends the
<script> block early: the page's whole script dies with a SyntaxError. Every template must have
as many <script openings as </script closings."""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class TemplateScriptBalanceTests(SimpleTestCase):
    def test_script_tags_balanced(self):
        root = Path(settings.BASE_DIR) / 'templates'
        bad = []
        for path in root.rglob('*.html'):
            text = path.read_text(encoding='utf-8', errors='ignore')
            opened = len(re.findall(r'<script\b', text, re.I))
            closed = len(re.findall(r'</script', text, re.I))
            if opened != closed:
                bad.append(f'{path.relative_to(root)}: {opened} <script vs {closed} </script')
        self.assertEqual(bad, [])

    def test_no_multiline_short_comments(self):
        """A {# ... #} comment must fit on one line: Django prints a multi-line one as page text
        (it showed at the bottom of every page once). Use {% comment %} for longer notes."""
        bad = []
        for base in (Path(settings.BASE_DIR) / 'templates', Path(settings.BASE_DIR) / 'marketplace_link'):
            for path in base.rglob('*.html'):
                for n, line in enumerate(path.read_text(encoding='utf-8', errors='ignore').splitlines(), 1):
                    if '{#' in line and '#}' not in line[line.index('{#'):]:
                        bad.append(f'{path.name}:{n}')
        self.assertEqual(bad, [])
