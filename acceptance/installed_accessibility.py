"""Focused keyboard and semantic accessibility checks for first-use flows.

These checks cover the fresh desktop setup, operator navigation, and Vimeo
migration error path. They are WCAG-aligned smoke checks, not a full audit.
"""

import time
import json
from pathlib import Path

from playwright.sync_api import expect

from axe_accessibility import scan as axe_scan, summary as axe_summary


def _scan_scope(page, selector):
    return page.locator(selector).evaluate(
        """root => {
          const visible = element => {
            const style = getComputedStyle(element);
            return element.getClientRects().length > 0 && style.display !== "none" &&
              style.visibility !== "hidden" && !element.closest('[hidden], [aria-hidden="true"]');
          };
          const text = element => (element.innerText || element.textContent || "").trim();
          const name = element => {
            const labelledBy = element.getAttribute("aria-labelledby");
            const refs = labelledBy ? labelledBy.split(/\\s+/).map(id => document.getElementById(id)) : [];
            const labels = element.labels ? Array.from(element.labels) : [];
            const imageAlt = Array.from(element.querySelectorAll("img[alt]")).map(image => image.alt).join(" ");
            return element.getAttribute("aria-label") || refs.filter(Boolean).map(text).join(" ").trim() ||
              labels.map(text).join(" ").trim() || text(element) || imageAlt || element.getAttribute("title") || "";
          };
          const controls = Array.from(root.querySelectorAll(
            'input:not([type="hidden"]), select, textarea, button, a[href], summary'
          )).filter(visible);
          const unnamed = controls.filter(element => !name(element)).map(element => ({
            tag: element.tagName.toLowerCase(), id: element.id, type: element.type || ""
          }));
          const unlabeledFields = controls.filter(element =>
            element.matches('input:not([type="hidden"]), select, textarea') &&
            !(element.labels && Array.from(element.labels).some(label => text(label)) &&
              Array.from(element.labels).every(label => label.control === element)) &&
            !element.getAttribute("aria-label") && !element.getAttribute("aria-labelledby")
          ).map(element => ({ tag: element.tagName.toLowerCase(), id: element.id, name: element.name }));
          const ids = Array.from(root.querySelectorAll("[id]"), element => element.id);
          const duplicateIds = [...new Set(ids.filter((id, index) => ids.indexOf(id) !== index))];
          return {
            title: document.title,
            lang: document.documentElement.lang,
            mainCount: Array.from(document.querySelectorAll("main")).filter(visible).length,
            h1Count: Array.from(document.querySelectorAll("h1")).filter(visible).length,
            controls: controls.length,
            unnamed,
            unlabeledFields,
            duplicateIds
          };
        }"""
    )


def _assert_semantic_scope(page, selector, label):
    result = _scan_scope(page, selector)
    assert result["title"].strip(), f"{label}: document title is empty"
    assert result["lang"].strip(), f"{label}: document language is unset"
    assert result["mainCount"] == 1, f"{label}: expected one main landmark, got {result['mainCount']}"
    assert result["h1Count"] == 1, f"{label}: expected one visible page heading, got {result['h1Count']}"
    assert not result["unnamed"], f"{label}: unnamed visible controls: {result['unnamed']}"
    assert not result["unlabeledFields"], f"{label}: fields without associated labels: {result['unlabeledFields']}"
    assert not result["duplicateIds"], f"{label}: duplicate IDs: {result['duplicateIds']}"
    return result


def _tab_until(page, predicate, *, description, limit=80):
    for _ in range(limit):
        page.keyboard.press("Tab")
        if page.evaluate(predicate):
            return
    raise AssertionError(f"Keyboard Tab did not reach {description} within {limit} stops")


def _assert_visible_focus(page, description):
    focus = page.evaluate(
        """() => {
          const element = document.activeElement;
          if (!element || element === document.body) return null;
          const style = getComputedStyle(element);
          return {
            tag: element.tagName.toLowerCase(),
            id: element.id,
            outlineStyle: style.outlineStyle,
            outlineWidth: style.outlineWidth,
            visible: element.getClientRects().length > 0
          };
        }"""
    )
    assert focus and focus["visible"], f"Keyboard focus is not visible on {description}: {focus}"
    assert focus["outlineStyle"] != "none" and float(focus["outlineWidth"].removesuffix("px")) > 0, (
        f"Keyboard focus indicator is missing on {description}: {focus}"
    )
    return focus


def check_first_use_accessibility(page, desktop_url, operator_keys_path):
    """Use only Tab/Shift+Tab and Enter for the fresh setup/operator/migration path."""
    page.goto(desktop_url)
    expect(page.get_by_role("heading", name="CuePorch", exact=True)).to_be_visible()
    desktop = _assert_semantic_scope(page, "main", "first-use desktop setup")
    axe_scans = [axe_scan(page, "installed desktop first-use setup")]

    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "name", "Institution name is not the first keyboard stop"
    _assert_visible_focus(page, "institution name")
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.id") == "name", "Required-name error did not focus the invalid field"
    assert page.locator("#name").evaluate("element => element.validity.valueMissing"), (
        "Blank required institution name was not identified as invalid"
    )
    page.keyboard.type("New station")
    setup_started = time.monotonic()
    page.keyboard.press("Enter")
    expect(page.get_by_role("status")).to_contain_text("Setup saved.", timeout=30000)
    setup_seconds = round(time.monotonic() - setup_started, 3)
    expect(page.get_by_role("link", name="Open operator console")).to_be_visible()
    page.wait_for_function("document.querySelector('#ready')?.hidden === false")
    _tab_until(page, "() => document.activeElement.matches('a[href=\"/operator\"]')",
               description="Open operator console link")
    _assert_visible_focus(page, "Open operator console link")
    page.keyboard.press("Enter")
    page.wait_for_url("**/operator")
    page.wait_for_load_state("load")

    navigation = _assert_semantic_scope(page, ".operator-navigation", "operator navigation")
    axe_scans.append(axe_scan(page, "installed operator console"))
    _tab_until(page, "() => document.activeElement.matches('a[href=\"/operator/migration\"]')",
               description="Move from Vimeo navigation link")
    _assert_visible_focus(page, "Move from Vimeo navigation link")
    page.keyboard.press("Enter")
    page.wait_for_url("**/operator/migration")
    page.wait_for_load_state("load")

    axe_scans.append(axe_scan(page, "installed Vimeo migration screen"))
    migration = _assert_semantic_scope(page, "main", "Vimeo migration screen")
    assert page.get_by_label("Operator credential").count() == 1
    assert page.get_by_label("Vimeo account owner token").count() == 1
    _tab_until(page, "() => document.activeElement.id === 'key'", description="operator credential field")
    _assert_visible_focus(page, "operator credential field")
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.type("invalid-first-use-credential")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "source", "Migration source token was skipped"
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "inventory", "Preview transfer was not keyboard reachable"
    _assert_visible_focus(page, "Preview transfer button")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelector('#status')?.textContent.includes('(403)')", timeout=15000)
    status = page.locator("#status")
    expect(status).to_have_attribute("role", "status")
    expect(status).to_contain_text("Request failed (403)")
    active_after_error = page.evaluate("document.activeElement.id")
    assert active_after_error == "inventory", (
        f"Focus unexpectedly left the activated Preview transfer control after the error: {active_after_error!r}"
    )
    assert not page.locator("#inventory").is_disabled(), "Preview transfer stayed disabled after the error"
    _assert_visible_focus(page, "Preview transfer after error")

    # Restore the generated fixture credential through keyboard input so the
    # existing installed migration checks can continue on the same page.
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.activeElement.id") == "source"
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.activeElement.id") == "key"
    page.keyboard.press("ControlOrMeta+A")
    operator_key = json.loads(Path(operator_keys_path).read_text(encoding="utf8"))["operator"]
    page.keyboard.type(operator_key)
    assert page.locator("#key").evaluate("(field, fixture) => field.value === fixture", operator_key), (
        "The keyboard did not replace the invalid operator credential"
    )
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "inventory"

    return {
        "scope": "fresh desktop setup, operator navigation and migration screen only",
        "standard": "targeted checks aligned with WCAG 2.1 A/AA; not a full WCAG audit",
        "keyboard_only": True,
        "required_setup_error_kept_focus": True,
        "migration_error_role_status_and_focus_retained": True,
        "visible_keyboard_focus": True,
        "setup_seconds": setup_seconds,
        "semantic_checks": {
            "desktop_setup": desktop,
            "operator_navigation": navigation,
            "migration_screen": migration,
        },
        "axe_wcag_22_aa": axe_summary(axe_scans),
        "valid_fixture_credential_restored": True,
    }
