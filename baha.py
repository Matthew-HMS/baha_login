"""Automated daily sign-in for gamer.com.tw (Bahamut).

Logs in with credentials from the BAHA_ACCOUNT / BAHA_PASSWORD environment
variables, then claims the daily sign-in reward (每日簽到). Designed to run
headless in CI (e.g. GitHub Actions).
"""

import json
import logging
import os
import sys

import random
import time

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

LOGIN_URL = "https://user.gamer.com.tw/login.php"
WAIT_TIMEOUT = 20
LOGIN_TIMEOUT = 30
# Cookies do_login.php sets on a successful sign-in.
SESSION_COOKIES = ("BAHAID", "BAHARUNE")
SCREENSHOT_PATH = "failure.png"
SIGNIN_API = "https://api.gamer.com.tw/user/v1/signin.php"

# Runs on an api.gamer.com.tw page (so it carries the session cookies): check
# today's sign-in, sign in if needed, then re-check. Mirrors what signin.js
# does when you click 每日簽到 (urlencoded body), with Bahamut.Csrf from
# csrf.js inlined: a random 16-hex token sent both as a cookie and as a header.
# Returns every raw response so Python can decide, and log, what happened.
SIGNIN_SCRIPT = """
const done = arguments[arguments.length - 1];
const url = arguments[0];
const status = async () =>
  (await fetch(url + "?action=2", {credentials: "include"})).json();
(async () => {
  const before = await status();
  let post = null, after = before;
  if (!before.error && before.data.signin != 1) {
    const token = Array.from(crypto.getRandomValues(new Uint8Array(8)),
      b => b.toString(16).padStart(2, "0")).join("");
    document.cookie = `ckBahamutCsrfToken=${token}; domain=.gamer.com.tw; path=/; secure`;
    const body = new URLSearchParams();
    body.append("action", 1);
    post = await (await fetch(url, {
      method: "POST", body, headers: {"X-Bahamut-Csrf-Token": token}, credentials: "include",
    })).json();
    after = await status();
  }
  done({before, post, after});
})().catch(e => done({exception: String(e)}));
"""
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("baha")


def build_driver() -> webdriver.Chrome:
    """Create a Chrome driver tuned for CI runners.

    Headless by default; set HEADLESS=0 to run a visible browser (useful for
    local testing, where a real window scores better against reCAPTCHA).
    """
    options = webdriver.ChromeOptions()
    if os.getenv("HEADLESS", "1") != "0":
        options.add_argument("--headless=new")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(f"--user-agent={USER_AGENT}")
    return webdriver.Chrome(options=options)


def human_type(element, text: str) -> None:
    """Click a field and type into it with small random delays, like a person."""
    element.click()
    for char in text:
        element.send_keys(char)
        time.sleep(random.uniform(0.05, 0.18))


class LoginError(Exception):
    """The login did not produce a signed-in session."""


class SigninError(Exception):
    """The daily sign-in (每日簽到) did not go through."""


def login_error(driver: webdriver.Chrome) -> str:
    """Return the error text login.js shows on the login page, if any."""
    if "login.php" not in driver.current_url:
        return ""
    for alert in driver.find_elements(By.CSS_SELECTOR, ".msgdiv-alert"):
        if alert.is_displayed() and alert.text.strip():
            return alert.text.strip()
    return ""


def verify_logged_in(driver: webdriver.Chrome) -> None:
    """Fail unless the browser holds a signed-in Bahamut session.

    A redirect alone isn't proof: check for the session cookies that
    do_login.php sets on .gamer.com.tw.
    """
    cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
    missing = [name for name in SESSION_COOKIES if not cookies.get(name)]
    if missing:
        raise LoginError(
            f"Missing session cookies {missing}; not signed in"
            f" (cookies present: {sorted(cookies)})"
        )
    log.info("Login verified, signed in as %s", cookies["BAHAID"])


def login(driver: webdriver.Chrome, wait: WebDriverWait, account: str, password: str) -> None:
    """Fill in and submit the login form."""
    log.info("Opening login page")
    driver.get(LOGIN_URL)
    # Reloading the login page drops the reCAPTCHA challenge that appears on
    # the first (fresh) visit, letting the form submit without verification.
    driver.refresh()

    # reCAPTCHA Enterprise scores *how* we interact, not just the click. Filling
    # instantly and clicking with no cursor movement scores as a bot and the
    # submit gets silently dropped. So drive the real pointer: move to each
    # field, click it, type with small delays, then move to the button and click.
    email = wait.until(EC.presence_of_element_located((By.NAME, "userid")))
    password_field = driver.find_element(By.NAME, "password")
    human_type(email, account)
    human_type(password_field, password)

    # The 登入 button is an <a> whose click handler is bound by the deferred
    # login.js, which runs only after the page loads. Wait until it's bound so
    # the click can't be a silent no-op.
    wait.until(lambda d: d.execute_script("return document.readyState") == "complete")
    wait.until(lambda d: d.execute_script(
        "return typeof jQuery !== 'undefined'"
        " && jQuery('#btn-login').length > 0"
        " && !!(jQuery._data(jQuery('#btn-login')[0], 'events') || {}).click"
    ))
    log.info("Submitting login form")
    button = driver.find_element(By.ID, "btn-login")
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", button)
    ActionChains(driver).move_to_element(button).pause(0.4).click().perform()

    # On success login.js sets cookies and redirects away from the login page.
    # On failure it stays put and shows the reason in a .msgdiv-alert box.
    try:
        WebDriverWait(driver, LOGIN_TIMEOUT).until(
            lambda d: "login.php" not in d.current_url or login_error(d)
        )
    except TimeoutException:
        raise LoginError("Still on the login page; the submit was likely dropped by reCAPTCHA")
    error = login_error(driver)
    if error:
        raise LoginError(f"Login rejected: {error}")

    # Let the landing page finish loading so the session cookies are in place.
    wait.until(lambda d: d.execute_script("return document.readyState") == "complete")
    time.sleep(5)
    log.info("Redirected to %s", driver.current_url)
    verify_logged_in(driver)


def load_session_cookies(driver: webdriver.Chrome, cookie_header: str) -> None:
    """Reuse a session from a browser where the login was already done.

    Logging in from CI looks like a new device every run (fresh VM, new IP),
    which makes Bahamut ask for a code sent by email. Injecting the cookies of
    an already-verified session skips the login page entirely. cookie_header
    is "name=value; name2=value2", e.g. "BAHAID=...; BAHARUNE=...".
    """
    # Selenium can only set cookies for the domain of the page that's open.
    driver.get(SIGNIN_API + "?action=2")
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if not sep or not name:
            continue
        driver.add_cookie({
            "name": name, "value": value, "domain": ".gamer.com.tw",
            "path": "/", "secure": True,
        })
    verify_logged_in(driver)


def daily_signin(driver: webdriver.Chrome) -> None:
    """Claim the daily sign-in reward and fail unless it is recorded."""
    # The www homepage now sits behind Cloudflare's "Verify you are human"
    # challenge on CI runners, but the API host does not, so work from there.
    log.info("Opening sign-in API")
    driver.get(SIGNIN_API + "?action=2")
    driver.set_script_timeout(WAIT_TIMEOUT)
    result = driver.execute_async_script(SIGNIN_SCRIPT, SIGNIN_API)
    if result.get("exception"):
        raise SigninError(f"Sign-in script failed: {result['exception']}")
    for step in ("before", "post", "after"):
        log.info("signin %s: %s", step, json.dumps(result.get(step), ensure_ascii=False))

    if result["before"].get("error", {}).get("status") == "NO_LOGIN":
        raise LoginError(
            "Bahamut rejected the saved session (401 NO_LOGIN): it expired or was"
            " replaced. Copy fresh BAHAID/BAHARUNE cookies into the secrets."
        )

    # The final status check is the source of truth: the POST can come back
    # with an "error" whose message is really a notice (e.g. "簽到 + 100 巴幣").
    after = result["after"]
    if after.get("error") or after.get("data", {}).get("signin") != 1:
        raise SigninError("Daily sign-in not recorded (see the responses above)")
    log.info(
        "Daily sign-in %s (%s consecutive days)",
        "completed" if result["post"] else "already done today",
        after["data"].get("days"),
    )


def save_refreshed_cookie(driver: webdriver.Chrome, old_value: str) -> None:
    """Write BAHARUNE to BAHA_COOKIE_OUT if Bahamut rotated it during the run.

    The workflow then stores it back in the BAHARUNE secret, so the next run
    starts from the current session instead of a replaced (rejected) one.
    """
    out = os.getenv("BAHA_COOKIE_OUT")
    if not out:
        return
    cookies = {c["name"]: c["value"] for c in driver.get_cookies()}
    new_value = cookies.get("BAHARUNE")
    if new_value and new_value != old_value:
        with open(out, "w") as f:
            f.write(new_value)
        log.info("BAHARUNE was refreshed; saved it for the secret update")


def save_screenshot(driver: webdriver.Chrome) -> None:
    """Save what the browser shows, for debugging a failed run."""
    try:
        driver.save_screenshot(SCREENSHOT_PATH)
        log.info("Saved screenshot to %s", SCREENSHOT_PATH)
    except WebDriverException:
        log.warning("Could not save screenshot")


def main() -> int:
    cookies = os.getenv("BAHA_COOKIES", "").strip()
    if not cookies and all(os.getenv(name) for name in SESSION_COOKIES):
        # Or one secret per cookie: BAHAID and BAHARUNE.
        cookies = "; ".join(f"{name}={os.getenv(name).strip()}" for name in SESSION_COOKIES)
    account = os.getenv("BAHA_ACCOUNT")
    password = os.getenv("BAHA_PASSWORD")
    if not cookies and not (account and password):
        log.error("Set BAHA_COOKIES, or BAHA_ACCOUNT and BAHA_PASSWORD")
        return 1

    driver = build_driver()
    try:
        if cookies:
            log.info("Using saved session cookies")
            load_session_cookies(driver, cookies)
        else:
            login(driver, WebDriverWait(driver, WAIT_TIMEOUT), account, password)
        daily_signin(driver)
        save_refreshed_cookie(driver, (os.getenv("BAHARUNE") or "").strip())
        return 0
    except (LoginError, SigninError) as e:
        log.error("%s (url: %s)", e, driver.current_url)
        save_screenshot(driver)
        return 1
    except (TimeoutException, WebDriverException):
        log.exception("Automation failed (url: %s)", driver.current_url)
        save_screenshot(driver)
        return 1
    finally:
        driver.quit()


if __name__ == "__main__":
    sys.exit(main())
