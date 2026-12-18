"""One Cardmarket attempt on one sticky IP.

A challenge is solved without changing IP. The attempt stops only on offers,
a confirmed empty page, the wrong product, a rate limit, or the deadline.
"""

from __future__ import annotations

import json
import os
import sys
import shutil
import tempfile
import threading
import time
from typing import Protocol
from urllib.parse import parse_qs, urlsplit

CHALLENGE_BLOCKED = [
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.svg",
    "*.mp4",
    "*.webm",
    "*.woff",
    "*.woff2",
    "*google-analytics*",
    "*googletagmanager*",
    "*facebook.com*",
    "*doubleclick*",
]
# After this window has returned offers once. The document itself stays allowed.
PRICE_BLOCKED = CHALLENGE_BLOCKED + [
    "*.css",
    "*.ico",
    "*static.cardmarket.com*",
    "*product-images.s3.cardmarket.com*",
    "*challenges.cloudflare.com*",
    "*cloudflareinsights*",
    "*csp-reporting.cloudflare.com*",
    "*radar.cloudflare.com*",
    "*mtalk.google.com*",
    "*android.clients.google.com*",
    "*accounts.google.com*",
    "*googleapis.com*",
    "*googlesyndication*",
    "*hotjar*",
    "*sentry.io*",
    "*segment.com*",
    "*segment.io*",
    "*onetrust*",
    "*cookielaw*",
    "*nr-data.net*",
    "*newrelic.com*",
    "*clarity.ms*",
    "*adservice*",
]
BLOCKED = CHALLENGE_BLOCKED

_QUIET_CHROME = (
    "--disable-background-networking",
    "--disable-sync",
    "--disable-client-side-phishing-detection",
    "--disable-default-apps",
    "--no-first-run",
    "--disable-component-update",
)


def blocked_urls(*, cleared: bool, challenge_reload: bool = False) -> list[str]:
    """Styles and the check host stay up until this window has returned offers."""
    if cleared and not challenge_reload:
        return list(PRICE_BLOCKED)
    return list(CHALLENGE_BLOCKED)

PROBE_JS = r"""
(() => {
  const title = document.title || "";
  const href = location.href || "";
  const text = String((document.body && document.body.innerText) || "").slice(0, 1500);
  const blob = (title + " " + href + " " + text).toLowerCase();
  if (/error 1015|you are being rate limited|access denied/.test(blob)) return "rate_limited";
  const challenge = Boolean(document.querySelector("#challenge-form, .cf-turnstile, iframe[src*='challenges.cloudflare.com']"))
    || /just a moment|verify you are human|checking your browser|attention required/.test(blob);
  if (challenge) return "challenge";
  const rows = document.querySelectorAll(".article-row, tr.article");
  if (rows.length) return "offers";
  if (document.querySelector("[data-test-empty-articles], .noArticles, .no-articles")
      || /there are currently no articles|no articles available|no available offers/.test(blob)) return "empty";
  if (href && !/\/products\/singles\//i.test(href)) return "wrong_product";
  return "pending";
})()
"""

LISTING_PROBE_JS = r"""
(() => {
  const title = document.title || "";
  const href = location.href || "";
  const text = String((document.body && document.body.innerText) || "").slice(0, 1500);
  const blob = (title + " " + href + " " + text).toLowerCase();
  if (/error 1015|you are being rate limited|access denied/.test(blob)) return "rate_limited";
  if (document.querySelector("#challenge-form, .cf-turnstile, iframe[src*='challenges.cloudflare.com']")
      || /just a moment|verify you are human|checking your browser|attention required/.test(blob)) return "challenge";
  if (/\/pokemon\/expansions\/?(?:[?#]|$)/i.test(href)
      && document.querySelector('a[href*="/Pokemon/Expansions/"]')) return "offers";
  if (!/\/pokemon\/(expansions\/|products\/singles(?:[/?]|$))/i.test(href)) return "wrong_product";
  if (document.querySelector('a[href*="/pokemon/products/singles/" i]')) return "offers";

  if (document.querySelector("[data-test-empty], .noProducts") || /no products in this expansion|no products found/.test(blob)) return "empty";
  return "pending";
})()
"""

ATTEMPT_SECONDS = float(os.environ.get("SCRAPER_ATTEMPT_SECONDS", "25"))
CLICK_EVERY_S = float(os.environ.get("SCRAPER_CLICK_EVERY_S", "4"))
NET_LOG = os.environ.get("SCRAPER_NET_LOG", "true").strip().lower() not in {"0", "false", "no"}
# DataImpulse keeps one sessid for about 30 minutes. The clearance cookie is
# bound to that exit, so the window lives for the same stretch.
BROWSER_LIFETIME_S = float(os.environ.get("SCRAPER_BROWSER_LIFETIME_S", "1800"))
_held: ChromeSession | None = None
_held_at = 0.0
_held_lock = threading.Lock()
TERMINAL = {"offers", "empty", "wrong_product", "rate_limited", "challenge_unsolved"}


class PageSession(Protocol):
    proxy: str | None

    def open(self, url: str) -> None: ...
    def block_extra_resources(self) -> None: ...
    def probe(self) -> str: ...
    def solve_captcha(self) -> None: ...
    def html(self) -> str: ...
    def stop(self) -> None: ...
    def quit(self) -> None: ...


def held_pids() -> list[int]:
    with _held_lock:
        if _held is None or _held._sb is None:
            return []
        return _process_tree(_held._sb)


def reap_stale_browsers(max_age: float, keep: list[int] | None = None) -> None:
    """Kill Chrome processes this service started and then left behind."""
    try:
        import psutil
    except ImportError:
        return
    spared = set(keep or [])
    now = time.time()
    try:
        children = psutil.Process().children(recursive=True)
    except Exception:
        return
    for child in children:
        if child.pid in spared or "chrom" not in child.name().lower():
            continue
        try:
            if now - child.create_time() > max_age:
                child.kill()
        except Exception:
            continue


def _process_tree(sb: object) -> list[int]:
    """Collect Chrome and ChromeDriver: UC launches them as separate processes."""
    driver = getattr(sb, "driver", None)
    service = getattr(driver, "service", None)
    process = getattr(service, "process", None)
    roots = [
        pid for pid in (getattr(driver, "browser_pid", None), getattr(process, "pid", None))
        if isinstance(pid, int) and pid > 0
    ]
    try:
        import psutil
    except ImportError:
        return roots
    pids = []
    for pid in roots:
        try:
            parent = psutil.Process(pid)
            pids.extend(child.pid for child in reversed(parent.children(recursive=True)))
        except Exception:
            pass
        pids.append(pid)
    return list(dict.fromkeys(pids))


def _kill_pids(pids: list[int]) -> None:
    try:
        import psutil
    except ImportError:
        return
    for pid in pids:
        try:
            psutil.Process(pid).kill()
        except Exception:
            continue


class _AttemptDeadline(Exception):
    pass


def _before_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _AttemptDeadline()


def _kill_chrome_children() -> None:
    """Kill Chrome this process started when the driver handle is not ready yet."""
    try:
        import psutil

        children = psutil.Process().children(recursive=True)
    except Exception:
        return
    for child in children:
        try:
            if "chrom" not in child.name().lower():
                continue
            child.kill()
        except Exception:
            continue


def _abort_attempt(session: object) -> None:
    abort = getattr(session, "abort", None)
    if callable(abort):
        try:
            abort()
        except Exception:
            return
        return
    sb = getattr(session, "_sb", None)
    if sb is not None:
        _kill_pids(_process_tree(sb))


def _watch_attempt(session: object, deadline: float, stop: threading.Event) -> None:
    """Kill the attempt's browser if any call is still running at the deadline."""
    remaining = deadline - time.monotonic()
    if stop.wait(max(0.0, remaining)):
        return
    while not stop.is_set():
        _abort_attempt(session)
        if stop.wait(1.0):
            return


def chrome_launch_options(proxy: str | None, net_log: str | None = None) -> dict:
    """Headed UC Chrome. ``log_cdp`` turns on the performance log used for bytes."""
    from proxy import seleniumbase_proxy

    mac_mode = os.environ.get("SCRAPER_MAC_MODE", "").strip().lower() in {"1", "true", "yes"}
    if mac_mode and sys.platform != "darwin":
        raise RuntimeError("SCRAPER_MAC_MODE requires macOS")
    args = list(_QUIET_CHROME)
    if not mac_mode:
        args[:0] = ["--no-sandbox", "--disable-dev-shm-usage"]
    if mac_mode:
        profile = os.path.abspath(os.path.expanduser(os.environ.get("SCRAPER_CHROME_PROFILE", "")))
        if not os.environ.get("SCRAPER_CHROME_PROFILE") or "," in profile:
            raise RuntimeError("A dedicated SCRAPER_CHROME_PROFILE without commas is required")
        os.makedirs(profile, mode=0o700, exist_ok=True)
        os.chmod(profile, 0o700)
        args.append(f"--user-data-dir={profile}")
    if net_log:
        # Default capture mode leaves credentials and cookies out of the file.
        args += [f"--log-net-log={net_log}", "--net-log-capture-mode=Default"]
    options = {
        "uc": True,
        "xvfb": not mac_mode,
        "window_size": "1920,1080",
        "headed": True,
        "locale": "en",
        "log_cdp": True,
        "chromium_arg": ",".join(args),
    }
    if not mac_mode:
        options["xvfb_metrics"] = "1920,1080"
    formatted = seleniumbase_proxy(proxy)
    if formatted:
        options["proxy"] = formatted
    return options


def _sample_page(session: object, stop: threading.Event) -> None:
    """Keep the latest title and screenshot while the page load is blocked."""
    while not stop.wait(2.0):
        capture = getattr(session, "capture_page", None)
        if not callable(capture):
            return
        try:
            capture()
        except Exception:
            continue


def run_attempt(session: PageSession, url: str, *, parse_html, catalogue_listing: bool = False) -> dict:
    """Drive one page. `parse_html(url, html)` returns the bindergem-scan parser dict.

    Navigation, captcha handling, and cleanup all share one deadline. A stalled
    call is aborted by the watchdog so the browser slot cannot outlive it.
    """
    started = time.monotonic()
    deadline = started + ATTEMPT_SECONDS
    outcome = "timeout"
    page = ""
    failed = False
    stop = threading.Event()
    watcher = threading.Thread(
        target=_watch_attempt,
        args=(session, deadline, stop),
        name="cardmarket-attempt-watch",
        daemon=True,
    )
    watcher.start()
    sampler = threading.Thread(
        target=_sample_page, args=(session, stop), name="cardmarket-page-sample", daemon=True,
    )
    sampler.start()
    try:
        try:
            _before_deadline(deadline)
            setattr(session, "catalogue_listing", catalogue_listing)
            session.open(url)
            _before_deadline(deadline)
            session.block_extra_resources()
            next_click = 0.0
            while time.monotonic() < deadline:
                _before_deadline(deadline)
                setattr(session, "catalogue_listing", catalogue_listing)
                outcome = session.probe() or "pending"
                if catalogue_listing and outcome == "challenge":
                    outcome = "challenge_unsolved"
                    break
                if (
                    outcome == "challenge"
                    and getattr(session, "cleared", False)
                    and not getattr(session, "challenge_reloaded", False)
                ):
                    session.challenge_reloaded = True
                    session._reload_challenge = True
                    session.open(url)
                    continue
                if outcome == "offers" and hasattr(session, "cleared"):
                    session.cleared = True
                if outcome in TERMINAL:
                    break
                if outcome == "challenge" and time.monotonic() >= next_click:
                    _before_deadline(deadline)
                    session.solve_captcha()
                    next_click = time.monotonic() + CLICK_EVERY_S
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wait = min(0.25, remaining)
                if outcome == "challenge":
                    wait = min(wait, max(0.0, next_click - time.monotonic()))
                time.sleep(wait)
            if time.monotonic() < deadline:
                if outcome in {"offers", "empty", "wrong_product"}:
                    page = session.html() or ""
                if outcome != "challenge_unsolved":
                    session.stop()
        except _AttemptDeadline:
            pass
        except Exception:
            failed = True
            raise
    finally:
        if catalogue_listing and outcome == "challenge_unsolved":
            stop.set()
            watcher.join(timeout=2)
        try:
            keep = not failed and getattr(session, "alive", lambda: False)()
            close = getattr(session, "finish", None) if keep else None
            (close or session.quit)()
        except Exception:
            pass
        stop.set()
        watcher.join(timeout=2)
        sampler.join(timeout=2)
    if outcome not in TERMINAL:
        outcome = "challenge_unsolved" if outcome == "challenge" else "timeout"
    parsed = parse_html(url, page) if page else {}
    if catalogue_listing and parsed.get("outcome"):
        outcome = parsed["outcome"]
    if outcome == "offers" and not (parsed.get("rows") or parsed.get("products")):
        outcome = "timeout"
    if parsed.get("blocked") and outcome not in {"rate_limited", "wrong_product"}:
        outcome = "challenge_unsolved"
    rows = list(parsed.get("rows") or []) if outcome == "offers" else []
    header = parsed.get("header") if isinstance(parsed.get("header"), dict) else {}
    return {
        "outcome": outcome if outcome != "challenge" else "challenge_unsolved",
        "url": str(parsed.get("url") or url),
        "title": str(parsed.get("title") or ""),
        "rows": rows,
        "products": list(parsed.get("products") or []) if outcome == "offers" else [],
        "expansions": list(parsed.get("expansions") or []),
        "pagination_urls": list(parsed.get("pagination_urls") or []),
        "listing_urls": list(parsed.get("listing_urls") or []),
        "owner_verification_required": bool(catalogue_listing and outcome == "challenge_unsolved"),
        "header": header,
        "image": str(parsed.get("image") or ""),
        "bytes": (
            int(getattr(session, "bytes", 0) or 0)
            if getattr(session, "bytes_measured", True)
            else None
        ),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


class ChromeSession:
    """Headed undetected Chrome under Xvfb. Imported only when a real attempt runs."""

    def __init__(self, proxy: str | None, net_log: bool = NET_LOG) -> None:
        self.proxy = proxy
        self.bytes = 0
        self.bytes_measured = False
        self.net_summary: dict | None = None
        self.last_title = ""
        self.last_url = ""
        self.last_screenshot = b""
        self.stage = "created"
        self.watchdog_aborted = False
        self.reused = False
        self.cleared = False
        self.challenge_reloaded = False
        self._reload_challenge = False
        self._block_urls = list(CHALLENGE_BLOCKED)
        self._sb = None
        self._context = None
        self._net_dir = tempfile.mkdtemp(prefix="cm-netlog-") if net_log else None

    @property
    def _net_path(self) -> str | None:
        return os.path.join(self._net_dir, "net.json") if self._net_dir else None

    def capture_page(self) -> None:
        import psutil

        from page_shot import capture_screenshot, chrome_pages, debug_port, page_target

        port = None
        try:
            children = psutil.Process().children(recursive=True)
        except Exception:
            return
        for child in children:
            try:
                port = debug_port(child.cmdline())
            except Exception:
                continue
            if port:
                break
        if not port:
            return
        try:
            target = page_target(chrome_pages(port))
        except Exception:
            return
        if not target:
            return
        self.last_title = " ".join(str(target.get("title") or "").split())[:120]
        self.last_url = str(target.get("url") or "")[:500]
        socket_url = str(target.get("webSocketDebuggerUrl") or "")
        if socket_url:
            try:
                self.last_screenshot = capture_screenshot(socket_url)
            except Exception:
                return

    def alive(self) -> bool:
        return (
            self._sb is not None
            and not self.watchdog_aborted
            and getattr(self._sb, "cdp", None) is not None
        )

    def open(self, url: str) -> None:
        self.bytes = 0
        self.bytes_measured = False
        self.last_title = ""
        self.last_url = ""
        self.last_screenshot = b""
        self.watchdog_aborted = False
        if self._sb is not None:
            self.reused = True
            reload = self._reload_challenge
            self._reload_challenge = False
            if not reload:
                self.challenge_reloaded = False
            self._block_urls = blocked_urls(
                cleared=self.cleared and not getattr(self, "catalogue_listing", False),
                challenge_reload=reload,
            )
            self.block_extra_resources()
            self.stage = "cdp_navigation"
            self._sb.cdp.get(url)
            return
        from seleniumbase import SB

        self.reused = False
        self.cleared = False
        self.challenge_reloaded = False
        self._reload_challenge = False
        self._block_urls = list(CHALLENGE_BLOCKED)
        self.stage = "browser_start"
        self._context = SB(**chrome_launch_options(self.proxy, self._net_path))
        self._sb = self._context.__enter__()
        self.stage = "cdp_navigation"
        self._sb.activate_cdp_mode(url)

    def block_extra_resources(self) -> None:
        self.stage = "resource_blocking"
        # BaseCase.execute_cdp_cmd reconnects WebDriver. Keep these commands on
        # the same CDP tab and event loop used by navigation and page probing.
        try:
            import mycdp.network as network

            cdp = self._sb.cdp
            tab = cdp.get_active_tab()
            loop = cdp.get_event_loop()
            loop.run_until_complete(tab.send(network.enable()))
            loop.run_until_complete(
                tab.send(network.set_blocked_urls(urls=list(self._block_urls)))
            )
        except Exception:
            return

    def probe(self) -> str:
        self.stage = "page_probe"
        # Keep page reads on the existing CDP connection.
        value = self._sb.cdp.evaluate(LISTING_PROBE_JS if getattr(self, "catalogue_listing", False) else PROBE_JS)
        return str(value or "pending")

    def current_url(self) -> str:
        """Read the active tab URL without navigating or replacing the held session."""
        if self._sb is None:
            return ""
        return str(self._sb.cdp.evaluate("location.href") or "")

    def inspect_listing(self, expected_url: str) -> tuple[str, str, str]:
        """Read the paused listing through a separate CDP socket.

        SeleniumBase's CDP event loop continues running after a listing attempt,
        so calling ``cdp.evaluate`` from the API worker can raise
        ``RuntimeError: This event loop is already running``. A fresh DevTools
        socket avoids touching that loop and selects the exact paused listing tab.
        """
        import psutil

        from page_shot import chrome_pages, debug_port, evaluate

        try:
            children = psutil.Process().children(recursive=True)
        except Exception as exc:
            raise RuntimeError("Scraper Chrome process is unavailable") from exc
        pages = []
        for child in children:
            try:
                port = debug_port(child.cmdline())
                if port:
                    pages = chrome_pages(port)
                    break
            except Exception:
                continue

        locales = {"en", "de", "fr", "es", "it", "pt", "nl"}

        def route(url: str) -> tuple[str, ...]:
            path = [part.casefold() for part in urlsplit(url).path.strip("/").split("/") if part]
            if path and path[0] in locales:
                path.pop(0)
            return tuple(path)

        expected = urlsplit(expected_url)
        expected_query = parse_qs(expected.query)
        target = None
        for candidate in pages:
            candidate_url = str(candidate.get("url") or "")
            current = urlsplit(candidate_url)
            if current.netloc.casefold() not in {"www.cardmarket.com", "cardmarket.com"}:
                continue
            if route(candidate_url) != route(expected_url):
                continue
            current_query = parse_qs(current.query)
            if any(current_query.get(key) != values for key, values in expected_query.items()):
                continue
            target = candidate
            break
        if target is None:
            raise RuntimeError("Paused Cardmarket listing tab is unavailable")
        socket_url = str(target.get("webSocketDebuggerUrl") or "")
        if not socket_url:
            raise RuntimeError("Paused Cardmarket listing has no DevTools connection")
        current_url = str(target.get("url") or "")
        outcome = str(evaluate(socket_url, LISTING_PROBE_JS) or "pending")
        html = str(evaluate(socket_url, "document.documentElement.outerHTML") or "")
        return current_url, outcome, html

    def solve_captcha(self) -> None:
        self.stage = "challenge_interaction"
        click = getattr(self._sb, "uc_gui_click_captcha", None)
        if callable(click):
            click()

    def html(self) -> str:
        self.stage = "read_html"
        self._account_bytes()
        return str(self._sb.cdp.get_page_source(include_shadow_dom=False) or "")

    def stop(self) -> None:
        try:
            self._sb.cdp.evaluate("window.stop()")
        except Exception:
            return

    def _account_bytes(self) -> None:
        """Sum CDP encodedDataLength when Chrome performance logs are enabled."""
        if getattr(self._sb, "cdp", None) is not None:
            return
        driver = getattr(self._sb, "driver", None)
        if driver is None:
            return
        try:
            entries = driver.get_log("performance")
        except Exception:
            return
        self.bytes_measured = True
        for entry in entries:
            try:
                message = json.loads(entry.get("message") or "{}").get("message") or {}
            except (TypeError, ValueError):
                continue
            if message.get("method") != "Network.loadingFinished":
                continue
            length = (message.get("params") or {}).get("encodedDataLength")
            if isinstance(length, (int, float)) and length > 0:
                self.bytes += int(length)

    def abort(self) -> None:
        """Unblock a stalled driver call by killing this attempt's Chrome."""
        self.watchdog_aborted = True
        pids = _process_tree(self._sb) if self._sb is not None else []
        if pids:
            _kill_pids(pids)
            return
        _kill_chrome_children()

    def finish(self) -> None:
        """Leave the window open. A dead browser is closed instead."""
        self._account_bytes()
        if not self.alive():
            self.quit()
            return
        self._read_net_log(keep=True)

    def quit(self) -> None:
        self._account_bytes()
        pids = _process_tree(self._sb) if self._sb is not None else []
        context = self._context
        try:
            if context is not None:
                context.__exit__(None, None, None)
        except Exception:
            _kill_pids(pids)
        finally:
            # Keep the handle available to the watchdog until shutdown finishes.
            self._context = None
            self._sb = None
            self._read_net_log()

    def _read_net_log(self, keep: bool = False) -> None:
        if not self._net_dir:
            return
        from netlog import read_net_log

        try:
            self.net_summary = read_net_log(self._net_path)
        finally:
            if not keep:
                shutil.rmtree(self._net_dir, ignore_errors=True)
                self._net_dir = None


def acquire_browser(proxy: str | None) -> ChromeSession:
    """The one Chrome window. A later card is loaded in its open tab."""
    global _held, _held_at
    with _held_lock:
        expired = _held is not None and time.time() - _held_at >= BROWSER_LIFETIME_S
        replaced = _held is not None and _held.proxy != proxy
        if _held is not None and (expired or replaced or not _held.alive()):
            _held.quit()
            _held = None
        if _held is None:
            _held = ChromeSession(proxy)
            _held.reused = False
            _held_at = time.time()
        else:
            _held.reused = True
        return _held
