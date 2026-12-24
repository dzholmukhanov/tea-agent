"""Browser session abstraction, persistent-context path confinement, and pre-checkout guards."""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from cart_worker.models import (
    BrowserSessionError,
    PathTraversalError,
    PreCheckoutViolationError,
    normalize_store_slug,
)

# Hard architectural invariant: cart-worker MUST ALWAYS stop before checkout submission.
STOP_BEFORE_CHECKOUT: Final[bool] = True

ALLOWED_URL_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})

# URL path patterns that represent payment entry, billing submission, or order placement.
# Note: landing on `/cart` or returning a `/cart` / `/checkout` entry URL for human takeover
# is allowed; advancing into payment/confirmation endpoints is strictly blocked.
FORBIDDEN_URL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"/checkout/(confirm|submit|pay|payment|complete|place|finish)(?:/|$)", re.I),
    re.compile(r"/(payment|payments|pay-now|paynow|billing)(?:/|$)", re.I),
    re.compile(
        r"/(place-order|submit-order|confirm-order|complete-order|order-confirm)(?:/|$)",
        re.I,
    ),
    re.compile(r"/order/(confirm|submit|pay|complete)(?:/|$)", re.I),
)

# Selector / action patterns targeting checkout submission, order placement, or payment forms.
FORBIDDEN_SELECTOR_OR_ACTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"(place|submit|confirm|complete|finalize)[\s_\-]*(order|purchase|checkout|payment)",
        re.I,
    ),
    re.compile(r"checkout[\s_\-]*(submit|confirm|pay|complete|finish)", re.I),
    re.compile(r"\bpay[\s_\-]*now\b", re.I),
    re.compile(
        r"(credit[\s_\-]*card|debit[\s_\-]*card|card[\s_\-]*number|cvv|cvc|iban|billing[\s_\-]*card|payment[\s_\-]*form|payment[\s_\-]*method)",
        re.I,
    ),
)

DEFAULT_CHROMIUM_ARGS: Final[tuple[str, ...]] = (
    "--no-first-run",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-extensions",
)


def assert_pre_checkout_safe(
    *,
    url: str | None = None,
    action: str | None = None,
    selector: str | None = None,
) -> None:
    """Enforce the hard pre-checkout invariant on URLs, actions, and selectors."""
    if STOP_BEFORE_CHECKOUT is not True:
        raise PreCheckoutViolationError("STOP_BEFORE_CHECKOUT invariant has been violated")

    if url is not None:
        if not isinstance(url, str) or not url.strip():
            raise PreCheckoutViolationError("Navigation URL must be a non-empty http(s) URL")
        parsed = urllib.parse.urlsplit(url.strip())
        if parsed.scheme.lower() not in ALLOWED_URL_SCHEMES or not parsed.netloc:
            raise PreCheckoutViolationError(
                f"Blocked non-http(s) or malformed URL in cart-worker: {url!r}"
            )
        path_and_query = parsed.path or "/"
        if parsed.query:
            path_and_query = f"{path_and_query}?{parsed.query}"
        for pattern in FORBIDDEN_URL_PATTERNS:
            if pattern.search(parsed.path or "") or pattern.search(path_and_query):
                raise PreCheckoutViolationError(
                    f"Pre-checkout invariant blocked forbidden payment/confirmation URL: {url!r}"
                )

    for label, value in (("action", action), ("selector", selector)):
        if not value:
            continue
        for pattern in FORBIDDEN_SELECTOR_OR_ACTION_PATTERNS:
            if pattern.search(value):
                raise PreCheckoutViolationError(
                    f"Pre-checkout invariant blocked forbidden {label}: {value!r}"
                )


def _assert_no_symlinks_under(root: Path, target: Path) -> None:
    """Reject any symlink along the path from root down to target (inclusive)."""
    if root.is_symlink():
        raise PathTraversalError(f"Configured cookie root must not be a symlink: {root}")

    try:
        rel_parts = target.relative_to(root).parts
    except ValueError as exc:
        raise PathTraversalError(
            f"user_data_dir {str(target)!r} escapes configured cookie root {str(root)!r}"
        ) from exc

    current = root
    for part in rel_parts:
        current = current / part
        if current.is_symlink():
            raise PathTraversalError(
                f"Symlink component blocked inside user_data_dir path: {current}"
            )


def validate_user_data_dir(cookie_root: Path | str, candidate: Path | str) -> Path:
    """Ensure ``candidate`` is strictly confined beneath ``cookie_root`` with no symlink escapes."""
    raw_root = str(cookie_root)
    raw_candidate = str(candidate)
    if "\x00" in raw_root or "\x00" in raw_candidate:
        raise PathTraversalError("NUL byte rejected in user_data_dir path")

    root_path = Path(raw_root)
    if root_path.is_symlink():
        raise PathTraversalError(f"Cookie root must not be a symlink: {root_path}")
    resolved_root = root_path.resolve(strict=False)

    candidate_path = Path(raw_candidate)
    if ".." in candidate_path.parts:
        raise PathTraversalError(
            f"Path traversal '..' rejected in user_data_dir: {raw_candidate!r}"
        )

    if not candidate_path.is_absolute():
        candidate_path = root_path / candidate_path

    # Check lexical confinement and symlink components before resolution.
    # Normalize root prefix cleanly if root_path is relative or under a symlinked parent.
    try:
        rel = candidate_path.relative_to(root_path)
    except ValueError:
        try:
            rel = candidate_path.relative_to(resolved_root)
        except ValueError as exc:
            raise PathTraversalError(
                f"user_data_dir {raw_candidate!r} escapes configured cookie root {raw_root!r}"
            ) from exc

    if not rel.parts:
        raise PathTraversalError("user_data_dir must be a subdirectory under cookie root, not root")

    _assert_no_symlinks_under(resolved_root, resolved_root / rel)

    resolved_candidate = (resolved_root / rel).resolve(strict=False)
    if resolved_candidate == resolved_root or not resolved_candidate.is_relative_to(resolved_root):
        raise PathTraversalError(
            f"Resolved user_data_dir {str(resolved_candidate)!r} "
            f"escapes cookie root {str(resolved_root)!r}"
        )

    return resolved_candidate


def resolve_store_user_data_dir(cookie_root: Path | str, store: str) -> Path:
    """Resolve and validate the isolated per-store browser profile directory."""
    if not isinstance(store, str) or any(tok in store for tok in ("/", "\\", "..", "\x00")):
        raise PathTraversalError(f"Invalid store identifier for user_data_dir: {store!r}")
    slug = normalize_store_slug(store)
    return validate_user_data_dir(cookie_root, Path(cookie_root) / slug)


@dataclass(frozen=True)
class SearchProduct:
    """Normalized product search hit returned by a BrowserSession."""

    product_id: str
    name: str
    available: bool = True
    url: str = ""
    unit: str | None = None


@runtime_checkable
class BrowserSession(Protocol):
    """Minimal pre-checkout-only browser session interface used by store recipes."""

    stop_before_checkout: bool

    def goto(self, url: str) -> None: ...

    def fill(self, selector: str, value: str) -> None: ...

    def click(self, selector: str) -> None: ...

    def current_url(self) -> str: ...

    def search_products(self, query: str) -> list[SearchProduct]: ...

    def add_to_cart(self, product_id: str, quantity: int | float) -> bool: ...

    def get_cart_url(self) -> str: ...

    def close(self) -> None: ...

    def __enter__(self) -> BrowserSession: ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...


class BrowserSessionFactory(Protocol):
    """Factory that opens a confined BrowserSession for a specific store."""

    def open_session(
        self,
        *,
        store: str,
        base_url: str,
        user_data_dir: Path,
    ) -> BrowserSession: ...


class PlaywrightBrowserSession:
    """Optional Playwright persistent-context adapter with hard pre-checkout enforcement."""

    stop_before_checkout: Final[bool] = STOP_BEFORE_CHECKOUT

    def __init__(
        self,
        *,
        base_url: str,
        user_data_dir: Path,
        cookie_root: Path,
        headless: bool = True,
        timeout_ms: int = 15_000,
        playwright_launcher: Any | None = None,
    ) -> None:
        assert_pre_checkout_safe(url=base_url)
        self.base_url = base_url.rstrip("/")
        self.cookie_root = Path(cookie_root)
        self.user_data_dir = validate_user_data_dir(self.cookie_root, user_data_dir)
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._playwright_launcher = playwright_launcher
        self._playwright_cm: Any | None = None
        self._playwright: Any | None = None
        self._context: Any | None = None
        self._page: Any | None = None
        self._closed = False
        self._start()

    def _start(self) -> None:
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        launcher = self._playwright_launcher
        if launcher is None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise BrowserSessionError(
                    "Playwright is not installed; install cart-worker dependencies "
                    "to run browser automation"
                ) from exc
            launcher = sync_playwright

        try:
            self._playwright_cm = launcher()
            self._playwright = self._playwright_cm.__enter__()
            self._context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.user_data_dir),
                headless=self.headless,
                args=list(DEFAULT_CHROMIUM_ARGS),
            )
            pages = getattr(self._context, "pages", None) or []
            self._page = pages[0] if pages else self._context.new_page()
            if hasattr(self._page, "set_default_timeout"):
                self._page.set_default_timeout(self.timeout_ms)
            if hasattr(self._page, "route"):
                self._page.route("**/*", self._guard_route)
        except PreCheckoutViolationError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BrowserSessionError(
                f"Failed to launch persistent browser context: {exc}"
            ) from exc

    def _guard_route(self, route: Any) -> None:
        req = getattr(route, "request", None)
        url = getattr(req, "url", "") if req is not None else ""
        try:
            assert_pre_checkout_safe(url=url)
        except PreCheckoutViolationError:
            route.abort()
            return
        route.continue_()

    def _require_page(self) -> Any:
        if self._closed or self._page is None:
            raise BrowserSessionError("Browser session is closed")
        return self._page

    def goto(self, url: str) -> None:
        assert_pre_checkout_safe(url=url)
        page = self._require_page()
        page.goto(url, wait_until="domcontentloaded")

    def fill(self, selector: str, value: str) -> None:
        assert_pre_checkout_safe(action="fill", selector=selector)
        page = self._require_page()
        page.fill(selector, value)

    def click(self, selector: str) -> None:
        assert_pre_checkout_safe(action="click", selector=selector)
        page = self._require_page()
        page.click(selector)

    def current_url(self) -> str:
        page = self._require_page()
        return str(getattr(page, "url", self.base_url))

    def search_products(self, query: str) -> list[SearchProduct]:
        search_url = f"{self.base_url}/search?q={urllib.parse.quote_plus(query)}"
        self.goto(search_url)
        page = self._require_page()
        locator = page.locator("[data-product-id]")
        count = locator.count()
        results: list[SearchProduct] = []
        for idx in range(count):
            el = locator.nth(idx)
            product_id = str(el.get_attribute("data-product-id") or "").strip()
            name = str(el.get_attribute("data-product-name") or el.inner_text() or "").strip()
            available_attr = str(el.get_attribute("data-available") or "true").strip().lower()
            available = available_attr not in {"false", "0", "no", "out_of_stock"}
            href = str(el.get_attribute("data-product-url") or "").strip()
            if product_id and name:
                results.append(
                    SearchProduct(
                        product_id=product_id,
                        name=name,
                        available=available,
                        url=href,
                    )
                )
        return results

    def add_to_cart(self, product_id: str, quantity: int | float) -> bool:
        if not product_id or quantity <= 0:
            return False
        qty_selector = f"[data-product-id='{product_id}'] [data-role='quantity']"
        add_selector = f"[data-product-id='{product_id}'] [data-role='add-to-cart']"
        page = self._require_page()
        if page.locator(qty_selector).count() > 0:
            self.fill(qty_selector, str(quantity))
        if page.locator(add_selector).count() == 0:
            return False
        self.click(add_selector)
        return True

    def get_cart_url(self) -> str:
        cart_url = f"{self.base_url}/cart"
        assert_pre_checkout_safe(url=cart_url)
        return cart_url

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self._page = None
            if self._playwright_cm is not None:
                try:
                    self._playwright_cm.__exit__(None, None, None)
                finally:
                    self._playwright_cm = None
                    self._playwright = None

    def __enter__(self) -> PlaywrightBrowserSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class PlaywrightSessionFactory:
    """Creates PlaywrightBrowserSession instances confined to ``cookie_root``."""

    def __init__(
        self,
        cookie_root: Path | str,
        *,
        headless: bool = True,
        timeout_ms: int = 15_000,
        playwright_launcher: Any | None = None,
    ) -> None:
        self.cookie_root = Path(cookie_root)
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._playwright_launcher = playwright_launcher

    def open_session(
        self,
        *,
        store: str,
        base_url: str,
        user_data_dir: Path,
    ) -> PlaywrightBrowserSession:
        _ = normalize_store_slug(store)
        safe_dir = validate_user_data_dir(self.cookie_root, user_data_dir)
        return PlaywrightBrowserSession(
            base_url=base_url,
            user_data_dir=safe_dir,
            cookie_root=self.cookie_root,
            headless=self.headless,
            timeout_ms=self.timeout_ms,
            playwright_launcher=self._playwright_launcher,
        )


DEFAULT_EXAMPLE_CATALOG: Final[tuple[SearchProduct, ...]] = (
    SearchProduct(
        product_id="eg-milk-whole",
        name="Whole milk",
        available=True,
        url="https://shop.example.com/products/eg-milk-whole",
        unit="L",
    ),
    SearchProduct(
        product_id="eg-bread-sourdough",
        name="Sourdough bread",
        available=True,
        url="https://shop.example.com/products/eg-bread-sourdough",
        unit="loaf",
    ),
    SearchProduct(
        product_id="eg-eggs-free-range",
        name="Free-range eggs",
        available=True,
        url="https://shop.example.com/products/eg-eggs-free-range",
        unit="pack",
    ),
    SearchProduct(
        product_id="eg-apples-organic",
        name="Organic apples",
        available=True,
        url="https://shop.example.com/products/eg-apples-organic",
        unit="kg",
    ),
    SearchProduct(
        product_id="eg-butter-unsalted",
        name="Unsalted butter",
        available=False,
        url="https://shop.example.com/products/eg-butter-unsalted",
        unit="g",
    ),
)


class FakeBrowserSession:
    """In-memory BrowserSession for deterministic offline tests and local dry runs."""

    stop_before_checkout: Final[bool] = STOP_BEFORE_CHECKOUT

    def __init__(
        self,
        *,
        store: str,
        base_url: str,
        user_data_dir: Path,
        catalog: Sequence[SearchProduct] = DEFAULT_EXAMPLE_CATALOG,
        fail_add_ids: frozenset[str] = frozenset(),
        cart_path: str = "/cart",
    ) -> None:
        assert_pre_checkout_safe(url=base_url)
        self.store = store
        self.base_url = base_url.rstrip("/")
        self.user_data_dir = user_data_dir
        self._catalog: list[SearchProduct] = list(catalog)
        self._fail_add_ids = fail_add_ids
        self._cart_path = cart_path if cart_path.startswith("/") else f"/{cart_path}"
        self._current_url = self.base_url
        self.visited_urls: list[str] = []
        self.search_queries: list[str] = []
        self.filled_fields: list[tuple[str, str]] = []
        self.clicked_selectors: list[str] = []
        self.cart_items: list[tuple[str, int | float]] = []
        self.closed = False

    def _ensure_open(self) -> None:
        if self.closed:
            raise BrowserSessionError("FakeBrowserSession is already closed")

    def goto(self, url: str) -> None:
        self._ensure_open()
        assert_pre_checkout_safe(url=url)
        self._current_url = url
        self.visited_urls.append(url)

    def fill(self, selector: str, value: str) -> None:
        self._ensure_open()
        assert_pre_checkout_safe(action="fill", selector=selector)
        self.filled_fields.append((selector, value))

    def click(self, selector: str) -> None:
        self._ensure_open()
        assert_pre_checkout_safe(action="click", selector=selector)
        self.clicked_selectors.append(selector)

    def current_url(self) -> str:
        self._ensure_open()
        return self._current_url

    def search_products(self, query: str) -> list[SearchProduct]:
        self._ensure_open()
        cleaned = query.strip().lower()
        self.search_queries.append(query)
        if not cleaned:
            return []
        query_tokens = [tok for tok in re.split(r"\s+", cleaned) if tok]
        matches: list[SearchProduct] = []
        for product in self._catalog:
            prod_name = product.name.lower()
            if cleaned == prod_name or cleaned in prod_name or prod_name in cleaned:
                matches.append(product)
            elif query_tokens and all(tok in prod_name for tok in query_tokens):
                matches.append(product)
        return matches

    def add_to_cart(self, product_id: str, quantity: int | float) -> bool:
        self._ensure_open()
        if quantity <= 0 or product_id in self._fail_add_ids:
            return False
        for product in self._catalog:
            if product.product_id == product_id and product.available:
                self.cart_items.append((product_id, quantity))
                return True
        return False

    def get_cart_url(self) -> str:
        self._ensure_open()
        cart_url = f"{self.base_url}{self._cart_path}"
        assert_pre_checkout_safe(url=cart_url)
        return cart_url

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeBrowserSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class FakeBrowserSessionFactory:
    """Offline BrowserSessionFactory recording every created FakeBrowserSession."""

    def __init__(
        self,
        cookie_root: Path | str,
        *,
        catalogs: Mapping[str, Sequence[SearchProduct]] | None = None,
        fail_add_ids: frozenset[str] = frozenset(),
        cart_path: str = "/cart",
    ) -> None:
        self.cookie_root = Path(cookie_root)
        self._catalogs = dict(catalogs or {})
        self._fail_add_ids = fail_add_ids
        self._cart_path = cart_path
        self.sessions: list[FakeBrowserSession] = []

    def open_session(
        self,
        *,
        store: str,
        base_url: str,
        user_data_dir: Path,
    ) -> FakeBrowserSession:
        safe_dir = validate_user_data_dir(self.cookie_root, user_data_dir)
        catalog = self._catalogs.get(store, DEFAULT_EXAMPLE_CATALOG)
        session = FakeBrowserSession(
            store=store,
            base_url=base_url,
            user_data_dir=safe_dir,
            catalog=catalog,
            fail_add_ids=self._fail_add_ids,
            cart_path=self._cart_path,
        )
        self.sessions.append(session)
        return session
