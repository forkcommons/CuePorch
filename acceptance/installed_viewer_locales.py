"""Exercise all seven viewer languages and keyboard preference changes."""

from uuid import uuid4

from playwright.sync_api import expect


# Independent expected labels from the viewer workflows. Do not read the
# application's own translation table as the expected result.
LOCALES = {
    "en-US": ("en", "Sign in to see your feed", "Language", "Save viewing preferences"),
    "fr-CA": ("fr", "Connectez-vous pour voir votre fil", "Langue", "Enregistrer les préférences de visionnage"),
    "es-MX": ("es", "Inicia sesión para ver tu feed", "Idioma", "Guardar preferencias de visualización"),
    "de-DE": ("de", "Melde dich an, um deinen Feed zu sehen", "Sprache", "Wiedergabeeinstellungen speichern"),
    "pt-PT": ("pt-BR", "Entre para ver seu feed", "Idioma", "Salvar preferências de visualização"),
    "ko-KR": ("ko", "피드를 보려면 로그인하세요", "언어", "시청 환경설정 저장"),
    "ja-JP": ("ja", "フィードを表示するにはログインしてください", "言語", "視聴設定を保存"),
}


def tab_to(page, control):
    for _ in range(35):
        page.keyboard.press("Tab")
        if control.evaluate("element => element === document.activeElement"):
            expect(control).to_be_in_viewport()
            assert control.evaluate(
                """element => {
                    const style = getComputedStyle(element);
                    return style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0;
                }"""
            ), "Focused control lacks a visible outline"
            return
    raise AssertionError(f"Keyboard did not reach {control}")


def check_viewer_locales(browser, base):
    marker = {"X-CuePorch-Viewer": "1"}
    credentials = {
        "name": "Seven language fixture",
        "email": f"locales-{uuid4().hex}@example.invalid",
        "password": "Seven viewer locale test passphrase!",
    }
    checked = {}
    for browser_locale, (language, prompt, field, save) in LOCALES.items():
        with browser.new_context(locale=browser_locale) as context:
            page = context.new_page()
            page.goto(base + "/watch/feed")
            expect(page.locator("html")).to_have_attribute("lang", language)
            expect(page.get_by_text(prompt, exact=True)).to_be_visible()
            endpoint = "signup" if language == "en" else "session"
            assert context.request.post(base + "/api/viewer/" + endpoint, headers=marker, data=credentials).ok
            page.goto(base + "/account")
            section = page.locator("#viewerPreferences")
            picker = section.get_by_role("combobox", name=field, exact=True)
            expect(picker).to_have_value("")
            expect(picker.locator("..")).to_have_attribute("lang", language)
            expect(section.get_by_role("button", name=save, exact=True)).to_have_attribute("lang", language)
            options = picker.locator("option").evaluate_all(
                "options => options.slice(1).map(option => [option.value, option.lang])"
            )
            assert options == [[row[0], row[0]] for row in LOCALES.values()]
            checked[browser_locale] = language

    with browser.new_context(locale="ja-JP", forced_colors="active", viewport={"width": 320, "height": 800}) as context:
        assert context.request.post(base + "/api/viewer/session", headers=marker, data=credentials).ok
        page = context.new_page()
        page.goto(base + "/account")
        assert page.evaluate("matchMedia('(forced-colors: active)').matches")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth"), "Preferences require horizontal scrolling"
        section = page.locator("#viewerPreferences")
        picker = section.get_by_role("combobox", name="言語", exact=True)
        tab_to(page, picker)
        page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowDown")
        expect(picker).to_have_value("fr")
        tab_to(page, section.get_by_role("button", name="視聴設定を保存", exact=True))
        with page.expect_navigation():
            page.keyboard.press("Enter")
        expect(section.get_by_role("combobox", name="Langue", exact=True)).to_have_value("fr")
        page.goto(base + "/watch/feed")
        expect(page.locator("html")).to_have_attribute("lang", "fr")

    with browser.new_context(locale="ko-KR") as returning:
        assert returning.request.post(base + "/api/viewer/session", headers=marker, data=credentials).ok
        page = returning.new_page()
        page.goto(base + "/watch/feed")
        expect(page.locator("html")).to_have_attribute("lang", "fr")
        page.goto(base + "/account")
        section = page.locator("#viewerPreferences")
        picker = section.get_by_role("combobox", name="Langue", exact=True)
        expect(picker).to_have_value("fr")
        tab_to(page, picker)
        page.keyboard.press("ArrowUp")
        page.keyboard.press("ArrowUp")
        expect(picker).to_have_value("")
        tab_to(page, section.get_by_role("button", name="Enregistrer les préférences de visionnage", exact=True))
        with page.expect_navigation():
            page.keyboard.press("Enter")
        page.goto(base + "/watch/feed")
        expect(page.locator("html")).to_have_attribute("lang", "ko")

    with browser.new_context(locale="fi-FI") as unsupported:
        page = unsupported.new_page()
        page.goto(base + "/watch/feed")
        expect(page.locator("html")).to_have_attribute("lang", "en")

    return {"browser": browser.browser_type.name, "browser_version": browser.version,
            "negotiated_viewer_languages": checked, "localized_preference_names_and_language_tags": True,
            "keyboard_preferences_in_forced_colors_at_320px": True,
            "browser_language_reset": True, "persists_across_viewer_sessions": True,
            "unsupported_language_falls_back_to_english": True}
