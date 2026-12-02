"""Browser check of the admin UI with Playwright (run with a Python that has playwright + chromium).

    python tools/ui_check.py <base_url> <outdir>      # API key is read from the environment variable LRH_UI_KEY

Prints one JSON object. The key is never printed. Verifies: login, every tab renders, no JS console/page errors, no failed
requests, search works, untrusted names are rendered as text (no XSS), secret inputs are cleared, mobile layout does not overflow.
"""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

TABS = ["dashboard", "sources", "collections", "jobs", "search", "schedules", "notifications", "credentials", "settings"]
LABELS = {"dashboard": "대시보드", "sources": "Sources", "collections": "Collections", "jobs": "Jobs", "search": "Search Lab",
          "schedules": "Schedules", "notifications": "Notifications", "credentials": "Credentials", "settings": "Settings"}


def main():
    base, outdir = sys.argv[1].rstrip("/"), Path(sys.argv[2])
    outdir.mkdir(parents=True, exist_ok=True)
    key = os.environ.get("LRH_UI_KEY", "")
    res = {"ok": False, "console_errors": [], "page_errors": [], "failed_requests": [], "tabs": {}, "screenshots": [],
           "xss_triggered": None, "secret_input_cleared": None, "secret_in_page": None, "mobile_overflow": None,
           "search_results": None, "browser": None}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        res["browser"] = "chromium %s" % browser.version
        ctx = browser.new_context(viewport={"width": 1366, "height": 850}, locale="ko-KR")
        page = ctx.new_page()
        page.on("console", lambda m: res["console_errors"].append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: res["page_errors"].append(str(e)))
        page.on("requestfailed", lambda r: res["failed_requests"].append("%s %s" % (r.method, r.url)))
        page.on("response", lambda r: res["failed_requests"].append("%d %s" % (r.status, r.url))
                if r.status >= 500 else None)

        page.goto(base + "/ui/")
        page.wait_for_selector("#login:not(.hidden)", timeout=10000)
        res["login_visible"] = True
        page.fill("#login-key", key)
        page.click("#login-form button[type=submit]")
        page.wait_for_selector("#app:not(.hidden)", timeout=10000)
        res["login_input_cleared"] = page.input_value("#login-key") == ""

        for tab in TABS:
            page.click('#nav button[data-tab="%s"]' % tab)
            page.wait_for_timeout(700)
            h2 = page.inner_text("#main h2") if page.query_selector("#main h2") else ""
            body_len = len(page.inner_text("#main"))
            res["tabs"][tab] = {"heading": h2, "text_length": body_len, "nav_active": page.eval_on_selector(
                '#nav button[data-tab="%s"]' % tab, "e => e.classList.contains('active')")}
            shot = outdir / ("ui_%s.png" % tab)
            page.screenshot(path=str(shot))
            res["screenshots"].append(shot.name)

        # untrusted source name must be shown as text, never executed
        page.click('#nav button[data-tab="sources"]')
        page.wait_for_timeout(500)
        res["xss_triggered"] = bool(page.evaluate("window.__xss === 1"))
        res["xss_name_rendered_as_text"] = "<img src=x" in page.inner_text("#main")

        # search lab
        page.click('#nav button[data-tab="search"]')
        page.wait_for_selector("#main input")
        page.fill("#main input", "winding factor")
        page.click("#main button.primary")
        page.wait_for_selector("#main .result", timeout=10000)
        res["search_results"] = page.locator("#main .result").count()
        res["search_has_citation_meta"] = "출처:" in page.inner_text("#main .result")

        # credentials: secret input is write-only
        page.click('#nav button[data-tab="credentials"]')
        page.wait_for_timeout(500)
        secret = "UI-SENTINEL-SECRET-9f3a"
        inputs = page.locator('#main input[type="password"]')
        res["password_inputs_present"] = inputs.count() >= 1
        page.locator("#main .panel input").first.fill("ui-test-credential")
        last_pw = page.locator('#main input[type="password"]').last
        res["secret_autocomplete"] = last_pw.get_attribute("autocomplete")
        last_pw.fill(secret)
        page.locator("#main button.primary", has_text="저장").click()
        page.wait_for_timeout(1200)
        res["secret_input_cleared"] = all(page.locator('#main input[type="password"]').nth(i).input_value() == ""
                                          for i in range(page.locator('#main input[type="password"]').count()))
        res["secret_in_page"] = secret in page.content() or secret in page.inner_text("body")
        res["credential_listed"] = "ui-test-credential" in page.inner_text("#main")
        res["secret_not_in_storage"] = secret not in json.dumps(page.evaluate(
            "({s: Object.assign({}, sessionStorage), l: Object.assign({}, localStorage)})"))

        # mobile layout
        mobile = ctx.new_page()
        mobile.set_viewport_size({"width": 390, "height": 800})
        mobile.goto(base + "/ui/")
        mobile.wait_for_selector("#app:not(.hidden)", timeout=10000)
        mobile.wait_for_timeout(800)
        res["mobile_overflow"] = mobile.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
        mshot = outdir / "ui_mobile.png"
        mobile.screenshot(path=str(mshot))
        res["screenshots"].append(mshot.name)

        # logout clears the session key
        page.click("#logout")
        page.wait_for_selector("#login:not(.hidden)")
        res["logout_clears_key"] = page.evaluate("sessionStorage.getItem('lrh_api_key') === null")
        browser.close()

    res["ok"] = (not res["console_errors"] and not res["page_errors"] and not res["failed_requests"]
                 and all(t["text_length"] > 20 and t["nav_active"] for t in res["tabs"].values())
                 and res["xss_triggered"] is False and res["secret_input_cleared"] is True and res["secret_in_page"] is False
                 and res["secret_not_in_storage"] is True and res["mobile_overflow"] is False and (res["search_results"] or 0) >= 1
                 and res["logout_clears_key"] is True)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
