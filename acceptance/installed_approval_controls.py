"""Exercise each registered approval control against the running desktop service."""
from uuid import uuid4

from playwright.sync_api import expect


def check_approval_controls(browser, base, operator):
    page = browser.new_page()
    auth = {"Authorization": "Bearer " + operator}
    try:
        page.goto(base + "/operator")
        page.get_by_label("Operator credential", exact=True).fill(operator)
        page.get_by_role("button", name="Load settings and review queue").click()
        policies = page.request.get(base + "/api/policy", headers=auth).json()
        assert policies and not any(policies.values())
        switches = page.locator("#settings input[type=checkbox]")
        expect(switches).to_have_count(len(policies))
        checked = []
        for switch in switches.all():
            with page.expect_response(lambda r: r.request.method == "PUT" and "/api/policy/" in r.url) as enabled:
                switch.check()
            assert enabled.value.ok
            step = enabled.value.url.rsplit("/", 1)[1]
            action = base + "/api/actions/" + str(uuid4())
            pending = page.request.put(action, headers=auth, data={"step": step, "payload": {}})
            assert pending.ok and pending.json()["status"] == "waiting", step
            with page.expect_response(lambda r: r.url == enabled.value.url and r.request.method == "PUT") as disabled:
                switch.uncheck()
            assert disabled.value.ok
            result = page.request.get(action, headers=auth).json()
            assert (result["status"], result["decision"]) == ("eligible", "automatic"), step
            checked.append(step)
        assert set(checked) == set(policies)
        assert page.request.get(base + "/api/policy", headers=auth).json() == policies
        return sorted(checked)
    finally:
        page.close()
