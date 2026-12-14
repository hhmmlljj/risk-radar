"""Regenerate docs/screenshots. Needs: pip install playwright, a Chrome/Chromium binary, and the demo running:
    python -m riskradar.cli demo --reset && python -m riskradar.cli serve --port 8011
    python scripts/screenshots.py docs/screenshots
Set CHROME_PATH if Chrome is not at /usr/bin/google-chrome."""
import os, sys
from playwright.sync_api import sync_playwright
BASE = "http://127.0.0.1:8011"
OUT = sys.argv[1]
def login(page, email):
    page.goto(BASE + "/login")
    page.fill("input[name=email]", email)
    page.click("button")
    link = page.locator("a", has_text="open the sign-in link").get_attribute("href")
    page.goto(link.replace("http://localhost:8000", BASE))
with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.environ.get("CHROME_PATH", "/usr/bin/google-chrome"), args=["--no-sandbox"])
    ctx = b.new_context(viewport={"width": 1360, "height": 560}, device_scale_factor=2)
    page = ctx.new_page()
    login(page, "cx@demo-acme.com")
    # rate two alerts so the feedback figures aren't empty
    page.goto(BASE + "/alerts")
    page.locator("button", has_text="Useful").first.click(); page.wait_for_load_state()
    page.locator("button", has_text="False alarm").last.click(); page.wait_for_load_state()
    page.goto(BASE + "/"); page.screenshot(path=f"{OUT}/overview.png", full_page=True)
    page.set_viewport_size({"width":1360,"height":1000}); page.goto(BASE + "/at-risk"); page.screenshot(path=f"{OUT}/at-risk.png", clip={"x":0,"y":0,"width":1360,"height":1000})
    page.set_viewport_size({"width":1360,"height":560}); page.goto(BASE + "/alerts"); page.screenshot(path=f"{OUT}/alerts.png", full_page=True)
    page.goto(BASE + "/settings"); page.screenshot(path=f"{OUT}/settings.png", full_page=True)
    ctx.clear_cookies()
    login(page, "ops@riskradar.dev")
    page.goto(BASE + "/admin?tenant=1"); page.screenshot(path=f"{OUT}/admin.png", full_page=True)
    page.set_viewport_size({"width":1360,"height":1000}); page.goto(BASE + "/admin/review"); page.screenshot(path=f"{OUT}/review.png", clip={"x":0,"y":0,"width":1360,"height":1000})
    page.set_viewport_size({"width":1360,"height":560}); page.goto(BASE + "/admin/onboard"); page.screenshot(path=f"{OUT}/onboard.png", full_page=True)
    page.set_viewport_size({"width": 760, "height": 900})
    page.goto(BASE + "/admin/report"); page.screenshot(path=f"{OUT}/weekly-report.png", full_page=True)
    b.close()
