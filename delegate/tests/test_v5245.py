"""v5.24.5: info icons with a bubble, and the form's default call limit (V372, V373).

These read the page files only. The behaviour itself was checked by hand in a browser.
"""
import re
from pathlib import Path

import delegate

STATIC = Path(delegate.__file__).resolve().parent / "static"
HTML = (STATIC / "delegate.html").read_text(encoding="utf-8")
JS = (STATIC / "delegate.js").read_text(encoding="utf-8")
CSS = (STATIC / "delegate.css").read_text(encoding="utf-8")


# ---------------------------------------------------------------- M5245-001, M5245-002 (V372)
def test_v372_every_info_icon_is_drawn_by_css_and_names_a_hidden_hint():
    icons = re.findall(r'<button type="button" class="info"([^>]*)>([^<]*)</button>', HTML)
    assert icons and len(icons) == HTML.count('class="info"')
    for attrs, text in icons:
        assert text == "" and 'aria-expanded="false"' in attrs
        assert re.search(r'aria-label="[^"]+的说明"', attrs), attrs
        hint = re.search(r'aria-controls="([^"]+)"', attrs).group(1)
        assert re.search(r'<(?:p|ul)[^>]*\bid="%s"[^>]*\bhidden\b' % re.escape(hint), HTML), hint
    assert "ⓘ" not in HTML + JS + CSS


def test_v372_the_bubble_is_one_shared_tooltip_and_themed_twice():
    assert "tip.className = 'info-tip'; tip.setAttribute('role', 'tooltip');" in JS
    assert "setAttribute('style'" not in JS      # the page's CSP allows no inline style attribute
    dark, day = CSS.split(":root.day {", 1)
    day = day.split("}", 1)[0]
    for token in ("--info:", "--tip:", "--tip-edge:"):
        assert token in dark and token in day, token


# ---------------------------------------------------------------- M5245-003 (V373)
def test_v373_the_form_starts_at_eight_calls_and_still_accepts_three():
    field = re.search(r'<input id="f-limit"[^>]*>', HTML).group(0)
    assert 'value="8"' in field and 'min="3"' in field
