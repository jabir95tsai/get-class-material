"""Open Google's Drive consent page in the Gemini Notebook browser profile.

That profile is already signed in to Google, so allowing Drive access is one click
instead of a second sign-in. Runs as its own process, like the Gemini login, and
exits once Google hands the answer back to the local sign-in listener.
"""
import re
import sys
import time
import webbrowser
from urllib.parse import urlsplit

from .gemini_notebook_login import DISABLE_BOUND_SESSIONS

# Google refuses to sign in inside a browser driven by Playwright ("this browser may not be secure").
_SIGN_IN = re.compile(r"identifier|rejected|challenge|ServiceLogin")


def needs_sign_in(url: str) -> bool:
    # Path only: the first consent URL carries code_challenge in its query.
    parts = urlsplit(url)
    return parts.netloc == "accounts.google.com" and bool(_SIGN_IN.search(parts.path))


def main(argv: list[str] | None = None) -> int:
    profile, url = (argv or sys.argv[1:])[:2]
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = None
        # The Gemini login prefers branded Chrome, then Edge; open its profile with the same browser.
        for channel in ("chrome", "msedge", None):
            try:
                context = playwright.chromium.launch_persistent_context(
                    profile, channel=channel, headless=False, no_viewport=True,
                    chromium_sandbox=True, args=[DISABLE_BOUND_SESSIONS])
                break
            except Exception:
                continue
        if context is None:
            return 1
        sign_in = False
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(url)
            deadline = time.monotonic() + 300
            # Google redirects to http://localhost:<port>/ once the user allows or denies access.
            while time.monotonic() < deadline and not page.url.startswith("http://localhost"):
                if needs_sign_in(page.url):
                    sign_in = True
                    break
                page.wait_for_timeout(500)
            if not sign_in:
                page.wait_for_load_state()
        except Exception:
            pass  # Window closed or timed out: the waiting sign-in reports it.
        finally:
            context.close()
    if sign_in:
        # The profile is signed out: let the user sign in where Google allows it.
        webbrowser.open(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
