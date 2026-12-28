"""Delegate's new task composer. Browser cases use the same temporary fake CLI as the REST tests.

Run with pytest after installing the optional playwright package and its Chromium browser.
The asset check runs without a browser.
"""
import re
from pathlib import Path
from xml.etree import ElementTree

import pytest

from delegate.delegate_server import STATIC_FILES, control_call
from delegate.tests.helpers import make


def test_composer_assets():
    folder = Path(__file__).resolve().parents[1] / "static"
    for name in ("composer.js", "composer.css", "composer.svg"):
        assert name in STATIC_FILES and (folder / name).is_file()
    sprite = ElementTree.parse(folder / "composer.svg")
    ids = [node.attrib["id"] for node in sprite.iter() if "id" in node.attrib]
    assert len(ids) == len(set(ids))
    assert all(f"art-{i}" in ids for i in range(6))


@pytest.fixture()
def composer(request):
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        p2 = getattr(request, "param", True)
        env = make(review=p2, coordination=p2)
        try:
            page.goto(f"http://127.0.0.1:{env.app.port}/")
            api.expect(page.locator("#login-code")).to_have_text(re.compile(r"^[0-9]{6}$"))
            code = page.inner_text("#login-code")
            assert control_call(env.app.root.path, {"op": "approve", "id": code})["ok"]
            page.click("#btn-new")
            page.fill("#f-cwd", str(env.work))
            yield page, env
            assert not errors
        finally:
            browser.close()
            env.close()


def test_library_and_modes(composer):
    page, env = composer
    assert page.locator("#favorites button").count() == 6
    assert page.locator("#favorites .object use").first.evaluate("node => node.getBBox().width > 0")
    for i in range(18):
        page.click("#browse")
        items = page.locator("#matches button")
        assert items.count() == 18
        items.nth(i).click()
        assert page.input_value("#f-goal")
        assert page.locator("#quick-modes button").count() == 6
        assert page.locator('#quick-modes [aria-pressed=true]').count() == 1
        assert page.input_value("#f-cwd") == str(env.work)
    page.click("#browse")
    page.fill("#query", "翻译")
    page.click("#matches button")
    assert page.input_value("#f-pattern") == "handoff"
    page.fill("#f-goal", "Edited draft")
    page.click("#quick-modes button:has-text('自动')")
    page.click("#favorites button")
    page.click("#browse")
    page.fill("#query", "翻译")
    page.click("#matches button")
    assert page.input_value("#f-goal") == "Edited draft"
    assert page.input_value("#f-pattern") == "auto"
    page.click("#suggestion button")
    assert page.input_value("#f-pattern") == "handoff"
    page.click("#all-modes")
    for i in range(9):
        page.locator("#choices button").nth(i).click()
        assert page.locator("#large-net .vertex").count() >= 3
        page.locator("#large-net .vertex").first.focus()
        assert page.is_visible("#nodeTip")
    page.click("#use-mode")
    assert page.input_value("#f-pattern") == "magentic"
    for width in (1440, 1280, 1024, 780, 390, 360):
        page.set_viewport_size({"width": width, "height": 840})
        assert page.evaluate("document.body.scrollWidth <= window.innerWidth")
    page.emulate_media(color_scheme="dark")
    page.wait_for_selector("html:not(.day)", state="attached")
    page.click('[data-skin="light"]')
    assert page.evaluate("document.documentElement.classList.contains('day')")
    assert not env.starts()


@pytest.mark.parametrize("composer", [False], indirect=True)
def test_template_respects_server_capabilities(composer):
    page, env = composer
    page.click("#browse")
    page.fill("#query", "故障排查")
    page.click("#matches button")
    assert page.input_value("#f-pattern") == "auto"
    assert "不可用" in page.inner_text("#suggestion")
    page.click("#all-modes")
    page.locator("#choices button").last.click()
    assert page.is_disabled("#use-mode")
    assert not env.starts()


def test_preflight_edits_and_approval(composer):
    page, env = composer
    page.click("#favorites button")
    # Both templates recommend parallel. A late result must be discarded even with the same mode.
    def edit_on_response(route):
        response = route.fetch()
        page.locator("#favorites button").nth(1).click()
        route.fulfill(response=response)

    page.route("**/api/delegate/preflight", edit_on_response, times=1)
    with page.expect_response("**/api/delegate/preflight"):
        page.click("#btn-preflight")
    page.wait_for_load_state("networkidle")
    assert page.is_hidden("#pre")
    page.press("#f-goal", "Control+Enter")
    page.wait_for_selector("#pre")
    assert not env.starts()
    page.click("[data-limit='1']")
    assert page.is_hidden("#pre")
    page.click("#btn-preflight")
    page.click("#btn-create")
    page.wait_for_selector("#d-approve:enabled", timeout=20000)
    assert page.locator("#d-deps-svg .draft").count() > 0
    page.click("#d-approve")
    page.wait_for_selector("#d-report:not([hidden])", timeout=30000)
    assert page.locator("#d-deps-svg .done").count() > 0
