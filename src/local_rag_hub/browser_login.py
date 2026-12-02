"""Opens a visible Chromium window on a persistent profile so the USER can log in manually.

    python -m local_rag_hub.browser_login <profile_dir> <login_url>

The window stays open until it is closed. Credentials are typed by the user into the site; nothing is recorded here.
"""
import sys


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print(__doc__)
        return 2
    profile_dir, url = argv
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(profile_dir, headless=False)
        page = ctx.new_page()
        page.goto(url)
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
