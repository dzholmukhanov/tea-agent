"""Comprehensive offline unit and HTTP/1.1 protocol tests for apps/sandboxes/cart-worker."""

from __future__ import annotations

import http.client
import io
import json
import math
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CART_WORKER_SRC = REPO_ROOT / "apps/sandboxes/cart-worker/src"
TESTS_DIR = REPO_ROOT / "tests"

for _path in (CART_WORKER_SRC, TESTS_DIR):
    _path_str = str(_path)
    if _path_str not in sys.path:
        sys.path.insert(0, _path_str)

from cart_worker.browser import (  # noqa: E402
    DEFAULT_EXAMPLE_CATALOG,
    STOP_BEFORE_CHECKOUT,
    FakeBrowserSession,
    FakeBrowserSessionFactory,
    PlaywrightBrowserSession,
    PlaywrightSessionFactory,
    SearchProduct,
    assert_pre_checkout_safe,
    resolve_store_user_data_dir,
    validate_user_data_dir,
)
from cart_worker.main import build_service_from_env  # noqa: E402
from cart_worker.models import (  # noqa: E402
    MAX_CART_ITEMS,
    BrowserSessionError,
    CartResult,
    InvalidArgumentsError,
    MatchedItem,
    MissingItem,
    PathTraversalError,
    PaymentCredentialError,
    PopulateCartRequest,
    PreCheckoutViolationError,
    UnknownStoreError,
    determine_cart_status,
    validate_populate_cart_args,
)
from cart_worker.recipes import (  # noqa: E402
    CartWorkerRunner,
    ExampleGrocerRecipe,
    RecipeRegistry,
    create_default_registry,
)
from cart_worker.server import (  # noqa: E402
    SERVICE_NAME,
    TOOL_NAME,
    CartWorkerMCPService,
    CartWorkerRequestHandler,
    create_http_server,
)
from test_invariants import validate_compose_document  # noqa: E402

PRIVATE_CONTEXT: dict[str, Any] = {
    "user_id": "alice",
    "telegram_user_id": 100000001,
    "chat_type": "private",
    "chat_id": 100000001,
    "role": "admin",
    "origin": "user_message",
}

GROUP_CONTEXT: dict[str, Any] = {
    "user_id": "bob",
    "telegram_user_id": 100000002,
    "chat_type": "group",
    "chat_id": -1001234567890,
    "role": "member",
    "origin": "user_message",
}

EMAIL_TRIAGE_CONTEXT: dict[str, Any] = {
    "user_id": "alice",
    "telegram_user_id": 100000001,
    "chat_type": "private",
    "chat_id": 100000001,
    "role": "admin",
    "origin": "email_triage",
}

VALID_CART_ARGS: dict[str, Any] = {
    "store": "example-grocer",
    "items": [
        {"name": "Whole milk", "quantity": 2, "unit": "L", "notes": "organic preferred"},
        {"name": "Sourdough bread", "quantity": 1},
    ],
}


class _InMemorySocket:
    """In-memory socket adapter for testing BaseHTTPRequestHandler over HTTP/1.1."""

    def __init__(self, request_bytes: bytes) -> None:
        self._in = io.BytesIO(request_bytes)
        self._out = io.BytesIO()

    def makefile(self, mode: str, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        return self._in if "r" in mode else self._out

    def sendall(self, data: bytes) -> None:
        self._out.write(data)

    @property
    def response_bytes(self) -> bytes:
        return self._out.getvalue()


class _ResponseSocket:
    def __init__(self, raw_response: bytes) -> None:
        self._buf = io.BytesIO(raw_response)

    def makefile(self, _mode: str) -> io.BytesIO:
        return self._buf


def _dispatch_handler(
    service: CartWorkerMCPService,
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    body = raw_body
    headers = ["Host: localhost", "Accept: application/json"]
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers.append("Content-Type: application/json")
    elif raw_body is not None:
        headers.append("Content-Type: application/json")

    if body is not None:
        headers.append(f"Content-Length: {len(body)}")

    request_head = f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n"
    request_bytes = request_head.encode("utf-8") + (body or b"")

    sock = _InMemorySocket(request_bytes)
    fake_server = SimpleNamespace(service=service)
    CartWorkerRequestHandler(sock, ("127.0.0.1", 50000), fake_server)

    response = http.client.HTTPResponse(_ResponseSocket(sock.response_bytes))
    response.begin()
    assert response.getheader("Content-Type") == "application/json; charset=utf-8"
    parsed_body = json.loads(response.read().decode("utf-8"))
    return int(response.status), parsed_body


# ---------------------------------------------------------------------------
# 1. Input contract & payment/credential field rejection tests
# ---------------------------------------------------------------------------


class TestInputValidationAndCredentialBlocking:
    def test_accepts_valid_structured_item_list(self) -> None:
        req = validate_populate_cart_args(
            {
                "store": "  Example-Grocer ",
                "items": [
                    {
                        "name": " Whole milk ",
                        "quantity": 2,
                        "unit": " L ",
                        "notes": " organic preferred ",
                    },
                    {"name": "Organic apples", "quantity": 1.5, "unit": "kg"},
                    {"name": "Sourdough bread", "quantity": 1, "notes": "   "},
                ],
            }
        )
        assert req.store == "example-grocer"
        assert len(req.items) == 3
        assert req.items[0].name == "Whole milk"
        assert req.items[0].quantity == 2
        assert isinstance(req.items[0].quantity, int)
        assert req.items[0].unit == "L"
        assert req.items[0].notes == "organic preferred"
        assert req.items[1].quantity == 1.5
        assert req.items[2].notes is None

    @pytest.mark.parametrize(
        "bad_args",
        [
            None,
            [],
            "example-grocer",
            {},
            {"store": "", "items": [{"name": "Milk", "quantity": 1}]},
            {"store": "../escape", "items": [{"name": "Milk", "quantity": 1}]},
            {"store": "example/grocer", "items": [{"name": "Milk", "quantity": 1}]},
            {"store": "example-grocer", "items": []},
            {"store": "example-grocer", "items": "milk"},
            {"store": "example-grocer", "items": ["milk"]},
            {"store": "example-grocer", "items": [{"name": "", "quantity": 1}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": 0}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": -2}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": True}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": math.nan}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": math.inf}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": "2"}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": 1, "unit": ""}]},
            {"store": "example-grocer", "items": [{"name": "Milk", "quantity": 1, "notes": 123}]},
            {
                "store": "example-grocer",
                "items": [{"name": "Milk", "quantity": 1}],
                "extra_top_key": "nope",
            },
            {
                "store": "example-grocer",
                "items": [{"name": "Milk", "quantity": 1, "sku_override": "123"}],
            },
        ],
    )
    def test_rejects_malformed_or_unknown_fields(self, bad_args: Any) -> None:
        with pytest.raises(InvalidArgumentsError):
            validate_populate_cart_args(bad_args)

    def test_rejects_excessive_item_count(self) -> None:
        too_many = [{"name": f"Item {i}", "quantity": 1} for i in range(MAX_CART_ITEMS + 1)]
        with pytest.raises(InvalidArgumentsError, match="maximum length"):
            validate_populate_cart_args({"store": "example-grocer", "items": too_many})

    @pytest.mark.parametrize(
        "forbidden_key",
        [
            "card",
            "cvv",
            "credit_card",
            "creditCard",
            "iban",
            "billing",
            "billing_address",
            "payment",
            "payment_method",
            "password",
            "pin",
            "secret",
            "api_key",
            "auth_token",
            "cookies",
        ],
    )
    def test_blocks_payment_and_credential_fields_at_top_level(self, forbidden_key: str) -> None:
        payload = {
            "store": "example-grocer",
            "items": [{"name": "Whole milk", "quantity": 1}],
            forbidden_key: "redacted-value",
        }
        with pytest.raises(PaymentCredentialError, match="never accepts payment details"):
            validate_populate_cart_args(payload)

    @pytest.mark.parametrize(
        "forbidden_key",
        [
            "card",
            "cvv",
            "credit_card",
            "iban",
            "billing",
            "payment",
            "password",
            "pin",
            "secret",
            "cardNumber",
            "user_payment_info",
        ],
    )
    def test_blocks_payment_and_credential_fields_in_items(self, forbidden_key: str) -> None:
        payload = {
            "store": "example-grocer",
            "items": [{"name": "Whole milk", "quantity": 1, forbidden_key: "redacted"}],
        }
        with pytest.raises(PaymentCredentialError, match="Forbidden payment or credential"):
            validate_populate_cart_args(payload)

    def test_blocks_nested_payment_fields(self) -> None:
        payload = {
            "store": "example-grocer",
            "items": [{"name": "Whole milk", "quantity": 1}],
            "meta": {"nested": {"cvv": "999"}},
        }
        with pytest.raises(PaymentCredentialError):
            validate_populate_cart_args(payload)

    def test_determine_cart_status_semantics(self) -> None:
        matched = [MatchedItem("Whole milk", 2)]
        missing = [MissingItem("Truffles", 1, reason="not_found")]
        assert determine_cart_status(matched, []) == "cart_ready"
        assert determine_cart_status(matched, missing) == "partial"
        assert determine_cart_status([], missing) == "empty"
        assert determine_cart_status([], []) == "empty"


# ---------------------------------------------------------------------------
# 2. Pluggable store recipe registry, ExampleGrocerRecipe, & pre-checkout stop
# ---------------------------------------------------------------------------


class _CustomBakeryRecipe:
    store_id = "example-bakery"
    base_url = "https://bakery.example.com"
    stop_before_checkout = True

    def populate_cart(
        self,
        session: FakeBrowserSession,
        request: PopulateCartRequest,
    ) -> CartResult:
        session.goto(self.base_url)
        matched = []
        missing = []
        for item in request.items:
            hits = session.search_products(item.name)
            if (
                hits
                and hits[0].available
                and session.add_to_cart(hits[0].product_id, item.quantity)
            ):
                matched.append(MatchedItem(item.name, item.quantity))
            else:
                missing.append(MissingItem(item.name, item.quantity, reason="not_found"))
        url = session.get_cart_url()
        session.goto(url)
        return CartResult(
            store=self.store_id,
            status=determine_cart_status(matched, missing),
            checkout_url=url,
            matched_items=tuple(matched),
            missing_items=tuple(missing),
        )


class _UnsafeCheckoutRecipe:
    store_id = "unsafe-store"
    base_url = "https://unsafe.example.com"
    stop_before_checkout = False

    def populate_cart(self, session: Any, request: PopulateCartRequest) -> CartResult:
        raise AssertionError("Should never execute")


class _RogueCheckoutURLRecipe:
    store_id = "rogue-store"
    base_url = "https://rogue.example.com"
    stop_before_checkout = True

    def populate_cart(self, session: Any, request: PopulateCartRequest) -> CartResult:
        return CartResult(
            store=self.store_id,
            status="cart_ready",
            checkout_url="https://rogue.example.com/checkout/confirm",
            matched_items=(MatchedItem("Whole milk", 1),),
            missing_items=(),
        )


class TestRecipesAndPreCheckoutInvariant:
    def test_default_registry_contains_example_grocer(self) -> None:
        registry = create_default_registry()
        assert registry.list_stores() == ["example-grocer"]
        assert registry.has("example-grocer")
        assert isinstance(registry.get("example-grocer"), ExampleGrocerRecipe)
        with pytest.raises(UnknownStoreError):
            registry.get("unknown-store")

    def test_pluggable_recipe_registration_and_replacement(self) -> None:
        registry = create_default_registry()
        bakery = _CustomBakeryRecipe()
        registry.register(bakery)
        assert registry.list_stores() == ["example-bakery", "example-grocer"]

        with pytest.raises(InvalidArgumentsError, match="already registered"):
            registry.register(bakery)

        registry.register(bakery, replace=True)
        assert registry.get("example-bakery") is bakery

    def test_registry_refuses_recipe_violating_pre_checkout_invariant(self) -> None:
        registry = RecipeRegistry()
        with pytest.raises(PreCheckoutViolationError):
            registry.register(_UnsafeCheckoutRecipe())

    def test_example_grocer_all_matched_cart_ready(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        factory = FakeBrowserSessionFactory(cookie_root)
        runner = CartWorkerRunner(
            registry=create_default_registry(),
            session_factory=factory,
            cookie_root=cookie_root,
        )

        request = validate_populate_cart_args(VALID_CART_ARGS)
        result = runner.run(request)

        assert result.to_dict() == {
            "store": "example-grocer",
            "status": "cart_ready",
            "checkout_url": "https://shop.example.com/cart",
            "matched_items": [
                {"name": "Whole milk", "quantity": 2},
                {"name": "Sourdough bread", "quantity": 1},
            ],
            "missing_items": [],
        }
        assert len(factory.sessions) == 1
        session = factory.sessions[0]
        assert session.closed is True
        assert session.user_data_dir == (cookie_root / "example-grocer").resolve()
        assert session.visited_urls == [
            "https://shop.example.com",
            "https://shop.example.com/cart",
        ]
        assert session.cart_items == [
            ("eg-milk-whole", 2),
            ("eg-bread-sourdough", 1),
        ]

    def test_example_grocer_partial_matches_with_out_of_stock_and_not_found(
        self, tmp_path: Path
    ) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        factory = FakeBrowserSessionFactory(
            cookie_root,
            fail_add_ids=frozenset({"eg-apples-organic"}),
        )
        runner = CartWorkerRunner(
            registry=create_default_registry(),
            session_factory=factory,
            cookie_root=cookie_root,
        )

        request = validate_populate_cart_args(
            {
                "store": "example-grocer",
                "items": [
                    {"name": "Whole milk", "quantity": 1},
                    {"name": "Unsalted butter", "quantity": 2},
                    {"name": "Dragonfruit", "quantity": 3},
                    {"name": "Organic apples", "quantity": 1.5, "unit": "kg"},
                ],
            }
        )
        result = runner.run(request)
        payload = result.to_dict()

        assert payload["status"] == "partial"
        assert payload["checkout_url"] == "https://shop.example.com/cart"
        assert payload["matched_items"] == [{"name": "Whole milk", "quantity": 1}]
        assert payload["missing_items"] == [
            {"name": "Unsalted butter", "quantity": 2, "reason": "out_of_stock"},
            {"name": "Dragonfruit", "quantity": 3, "reason": "not_found"},
            {"name": "Organic apples", "quantity": 1.5, "reason": "add_to_cart_failed"},
        ]

    def test_example_grocer_empty_cart_when_no_items_found(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        factory = FakeBrowserSessionFactory(cookie_root)
        runner = CartWorkerRunner(
            registry=create_default_registry(),
            session_factory=factory,
            cookie_root=cookie_root,
        )

        request = validate_populate_cart_args(
            {
                "store": "example-grocer",
                "items": [{"name": "Unobtainium cereal", "quantity": 1}],
            }
        )
        result = runner.run(request)
        assert result.status == "empty"
        assert result.matched_items == ()
        assert len(result.missing_items) == 1
        assert result.missing_items[0].reason == "not_found"

    def test_custom_recipe_executes_via_runner(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        registry = create_default_registry()
        registry.register(_CustomBakeryRecipe())

        bakery_catalog = [
            SearchProduct(product_id="bk-croissant", name="Croissant", available=True),
        ]
        factory = FakeBrowserSessionFactory(
            cookie_root,
            catalogs={"example-bakery": bakery_catalog},
        )
        runner = CartWorkerRunner(
            registry=registry,
            session_factory=factory,
            cookie_root=cookie_root,
        )

        req = validate_populate_cart_args(
            {"store": "example-bakery", "items": [{"name": "Croissant", "quantity": 4}]}
        )
        result = runner.run(req)
        assert result.store == "example-bakery"
        assert result.status == "cart_ready"
        assert result.checkout_url == "https://bakery.example.com/cart"
        assert result.matched_items == (MatchedItem("Croissant", 4),)

    def test_pre_checkout_invariant_blocks_payment_urls_and_selectors(self, tmp_path: Path) -> None:
        assert STOP_BEFORE_CHECKOUT is True

        for forbidden_url in (
            "https://shop.example.com/checkout/confirm",
            "https://shop.example.com/checkout/pay",
            "https://shop.example.com/payment/card",
            "https://shop.example.com/billing",
            "https://shop.example.com/place-order",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ):
            with pytest.raises(PreCheckoutViolationError):
                assert_pre_checkout_safe(url=forbidden_url)

        for forbidden_selector in (
            "button#place-order",
            "[data-testid='submit_checkout']",
            "button.pay-now",
            "input[name='credit_card']",
            "input#cvv",
            "input[name='iban']",
        ):
            with pytest.raises(PreCheckoutViolationError):
                assert_pre_checkout_safe(action="click", selector=forbidden_selector)

        session = FakeBrowserSession(
            store="example-grocer",
            base_url="https://shop.example.com",
            user_data_dir=tmp_path / "example-grocer",
            catalog=DEFAULT_EXAMPLE_CATALOG,
        )
        with pytest.raises(PreCheckoutViolationError):
            session.goto("https://shop.example.com/checkout/submit")
        with pytest.raises(PreCheckoutViolationError):
            session.click("#confirm-order")
        with pytest.raises(PreCheckoutViolationError):
            session.fill("input[name='card-number']", "0000")

    def test_runner_blocks_rogue_recipe_returning_confirmation_url(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        registry = RecipeRegistry()
        registry.register(_RogueCheckoutURLRecipe())
        factory = FakeBrowserSessionFactory(cookie_root)
        runner = CartWorkerRunner(
            registry=registry,
            session_factory=factory,
            cookie_root=cookie_root,
        )

        req = validate_populate_cart_args(
            {"store": "rogue-store", "items": [{"name": "Whole milk", "quantity": 1}]}
        )
        with pytest.raises(PreCheckoutViolationError):
            runner.run(req)
        assert factory.sessions[0].closed is True


# ---------------------------------------------------------------------------
# 3. Browser session user_data_dir traversal/symlink guards & Playwright adapter
# ---------------------------------------------------------------------------


class TestBrowserPathConfinementAndPlaywrightAdapter:
    def test_validate_user_data_dir_allows_confined_store_dir(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        resolved = resolve_store_user_data_dir(cookie_root, "example-grocer")
        assert resolved == (cookie_root / "example-grocer").resolve()
        assert resolved.is_relative_to(cookie_root.resolve())

    def test_validate_user_data_dir_blocks_traversal_and_root_itself(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        for bad_candidate in (
            cookie_root,
            cookie_root / "..",
            cookie_root / "../outside",
            outside,
            "../outside",
            "store/../../outside",
            "example-grocer\x00evil",
        ):
            with pytest.raises(PathTraversalError):
                validate_user_data_dir(cookie_root, bad_candidate)

        for bad_store in ("../escape", "a/b", "a\\b", "store\x00x"):
            with pytest.raises(PathTraversalError):
                resolve_store_user_data_dir(cookie_root, bad_store)

    def test_validate_user_data_dir_blocks_symlinks(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        # Symlink escaping cookie_root
        escape_link = cookie_root / "example-grocer"
        escape_link.symlink_to(outside)
        with pytest.raises(PathTraversalError, match="Symlink"):
            resolve_store_user_data_dir(cookie_root, "example-grocer")

        # Symlinked intermediate directory
        inner_target = cookie_root / "real_dir"
        inner_target.mkdir()
        nested_link = cookie_root / "nested"
        nested_link.symlink_to(inner_target)
        with pytest.raises(PathTraversalError, match="Symlink"):
            validate_user_data_dir(cookie_root, nested_link / "profile")

        # Symlinked cookie_root itself
        root_link = tmp_path / "root_link"
        root_link.symlink_to(cookie_root)
        with pytest.raises(PathTraversalError, match="symlink"):
            resolve_store_user_data_dir(root_link, "example-grocer")

    def test_playwright_adapter_with_stub_launcher_enforces_guards(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()

        recorded: dict[str, Any] = {
            "launched_kwargs": None,
            "routes": [],
            "gotos": [],
            "closed_context": False,
            "exited_pw": False,
        }

        class _FakeRoute:
            def __init__(self, url: str) -> None:
                self.request = SimpleNamespace(url=url)
                self.aborted = False
                self.continued = False

            def abort(self) -> None:
                self.aborted = True

            def continue_(self) -> None:
                self.continued = True

        class _FakePage:
            url = "https://shop.example.com"

            def set_default_timeout(self, timeout_ms: int) -> None:
                recorded["timeout_ms"] = timeout_ms

            def route(self, pattern: str, handler: Any) -> None:
                recorded["routes"].append((pattern, handler))

            def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
                recorded["gotos"].append((url, wait_until))
                self.url = url

            def fill(self, selector: str, value: str) -> None:
                recorded["last_fill"] = (selector, value)

            def click(self, selector: str) -> None:
                recorded["last_click"] = selector

        class _FakeContext:
            def __init__(self) -> None:
                self.pages = [_FakePage()]

            def close(self) -> None:
                recorded["closed_context"] = True

        class _FakeChromium:
            def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
                recorded["launched_kwargs"] = kwargs
                return _FakeContext()

        class _FakePlaywrightCM:
            def __enter__(self) -> Any:
                return SimpleNamespace(chromium=_FakeChromium())

            def __exit__(self, *_args: Any) -> None:
                recorded["exited_pw"] = True

        factory = PlaywrightSessionFactory(
            cookie_root,
            headless=True,
            playwright_launcher=_FakePlaywrightCM,
        )

        # Traversal rejected before Playwright ever launches
        with pytest.raises(PathTraversalError):
            factory.open_session(
                store="example-grocer",
                base_url="https://shop.example.com",
                user_data_dir=tmp_path / "outside",
            )
        assert recorded["launched_kwargs"] is None

        # Valid confined launch
        with factory.open_session(
            store="example-grocer",
            base_url="https://shop.example.com",
            user_data_dir=cookie_root / "example-grocer",
        ) as session:
            assert isinstance(session, PlaywrightBrowserSession)
            assert recorded["launched_kwargs"]["headless"] is True
            assert recorded["launched_kwargs"]["user_data_dir"] == str(
                (cookie_root / "example-grocer").resolve()
            )
            session.goto("https://shop.example.com/cart")
            assert session.current_url() == "https://shop.example.com/cart"

            # Route guard aborts payment URLs and allows safe catalog URLs
            _pattern, route_handler = recorded["routes"][0]
            bad_route = _FakeRoute("https://shop.example.com/checkout/pay")
            route_handler(bad_route)
            assert bad_route.aborted is True
            assert bad_route.continued is False

            good_route = _FakeRoute("https://shop.example.com/search?q=milk")
            route_handler(good_route)
            assert good_route.aborted is False
            assert good_route.continued is True

            with pytest.raises(PreCheckoutViolationError):
                session.goto("https://shop.example.com/place-order")

        assert recorded["closed_context"] is True
        assert recorded["exited_pw"] is True


# ---------------------------------------------------------------------------
# 4. HTTP/1.1 MCP protocol server tests (in-memory & live TCP server)
# ---------------------------------------------------------------------------


class TestCartWorkerHTTPProtocol:
    def _make_service(self, tmp_path: Path) -> CartWorkerMCPService:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()
        return CartWorkerMCPService(
            registry=create_default_registry(),
            session_factory=FakeBrowserSessionFactory(cookie_root),
            cookie_root=cookie_root,
        )

    def test_health_and_tools_endpoints(self, tmp_path: Path) -> None:
        service = self._make_service(tmp_path)

        status, health = _dispatch_handler(service, "/health", method="GET")
        assert status == 200
        assert health == {"status": "ok", "service": SERVICE_NAME}

        status, tools_payload = _dispatch_handler(service, "/tools", method="GET")
        assert status == 200
        tools = tools_payload["tools"]
        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == TOOL_NAME
        assert tool["scope"] == "shared"
        assert tool["hitl_required"] is True
        assert tool["stores"] == ["example-grocer"]
        assert tool["input_schema"]["additionalProperties"] is False

    def test_enforces_428_hitl_required_unless_explicitly_approved(self, tmp_path: Path) -> None:
        service = self._make_service(tmp_path)

        # Missing hitl_approved (defaults to False)
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": VALID_CART_ARGS},
        )
        assert status == 428
        assert body["ok"] is False
        assert body["error"]["code"] == "HITL_REQUIRED"

        # Explicit hitl_approved=False (even in private DM or email_triage)
        for ctx in (PRIVATE_CONTEXT, GROUP_CONTEXT, EMAIL_TRIAGE_CONTEXT):
            status, body = _dispatch_handler(
                service,
                "/tools/cart.populate_cart",
                method="POST",
                payload={
                    "context": ctx,
                    "arguments": VALID_CART_ARGS,
                    "hitl_approved": False,
                },
            )
            assert status == 428
            assert body["error"]["code"] == "HITL_REQUIRED"

        # Truthy non-boolean hitl_approved rejected with 400 INVALID_ARGS
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": VALID_CART_ARGS,
                "hitl_approved": "true",
            },
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

    def test_approved_populate_cart_returns_200_contract_result(self, tmp_path: Path) -> None:
        service = self._make_service(tmp_path)

        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": GROUP_CONTEXT,
                "arguments": VALID_CART_ARGS,
                "hitl_approved": True,
            },
        )
        assert status == 200
        assert body["ok"] is True
        assert body["result"] == {
            "store": "example-grocer",
            "status": "cart_ready",
            "checkout_url": "https://shop.example.com/cart",
            "matched_items": [
                {"name": "Whole milk", "quantity": 2},
                {"name": "Sourdough bread", "quantity": 1},
            ],
            "missing_items": [],
        }

    def test_http_error_codes_for_forbidden_invalid_payment_and_unknown_routes(
        self, tmp_path: Path
    ) -> None:
        service = self._make_service(tmp_path)

        # Missing context -> 403 FORBIDDEN
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={"arguments": VALID_CART_ARGS, "hitl_approved": True},
        )
        assert status == 403
        assert body["error"]["code"] == "FORBIDDEN"

        # Invalid chat_type -> 403 FORBIDDEN
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": {**PRIVATE_CONTEXT, "chat_type": "public"},
                "arguments": VALID_CART_ARGS,
                "hitl_approved": True,
            },
        )
        assert status == 403
        assert body["error"]["code"] == "FORBIDDEN"

        # Payment credential field -> 400 INVALID_ARGS (even with hitl_approved=True)
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {**VALID_CART_ARGS, "credit_card": "4111-1111"},
                "hitl_approved": True,
            },
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"
        assert "payment" in body["error"]["message"].lower()

        # Unknown store -> 400 INVALID_ARGS
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": {
                    "store": "nonexistent-store",
                    "items": [{"name": "Whole milk", "quantity": 1}],
                },
                "hitl_approved": True,
            },
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        # Malformed JSON -> 400 INVALID_ARGS
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            raw_body=b"{not-valid-json",
        )
        assert status == 400
        assert body["error"]["code"] == "INVALID_ARGS"

        # Unknown tool -> 404 NOT_FOUND
        status, body = _dispatch_handler(
            service,
            "/tools/cart.submit_order",
            method="POST",
            payload={"context": PRIVATE_CONTEXT, "arguments": {}, "hitl_approved": True},
        )
        assert status == 404
        assert body["error"]["code"] == "NOT_FOUND"

        # Unknown GET endpoint -> 404 NOT_FOUND
        status, body = _dispatch_handler(service, "/unknown", method="GET")
        assert status == 404
        assert body["error"]["code"] == "NOT_FOUND"

    def test_http_502_on_browser_session_error(self, tmp_path: Path) -> None:
        cookie_root = tmp_path / "cookies"
        cookie_root.mkdir()

        class _FailingFactory:
            def open_session(self, **_kwargs: Any) -> Any:
                raise BrowserSessionError("Chromium failed to launch")

        service = CartWorkerMCPService(
            registry=create_default_registry(),
            session_factory=_FailingFactory(),
            cookie_root=cookie_root,
        )
        status, body = _dispatch_handler(
            service,
            "/tools/cart.populate_cart",
            method="POST",
            payload={
                "context": PRIVATE_CONTEXT,
                "arguments": VALID_CART_ARGS,
                "hitl_approved": True,
            },
        )
        assert status == 502
        assert body["error"]["code"] == "BROWSER_ERROR"

    def test_live_http_server_roundtrip(self, tmp_path: Path) -> None:
        service = self._make_service(tmp_path)
        server = create_http_server(host="127.0.0.1", port=0, service=service)
        assert server.RequestHandlerClass is CartWorkerRequestHandler
        assert server.service is service
        port = int(server.server_address[1])
        assert port > 0

        def _exchange_via_socketpair(
            method: str,
            path: str,
            payload: dict[str, Any] | None = None,
        ) -> tuple[int, dict[str, Any]]:
            client_sock, server_sock = socket.socketpair()
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            headers = [
                f"{method} {path} HTTP/1.1",
                "Host: localhost",
                "Accept: application/json",
            ]
            if payload is not None:
                headers.append("Content-Type: application/json")
                headers.append(f"Content-Length: {len(body)}")
            raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + body

            worker = threading.Thread(
                target=server.process_request_thread,
                args=(server_sock, ("127.0.0.1", 50000)),
                daemon=True,
            )
            worker.start()
            try:
                client_sock.sendall(raw_req)
                client_sock.shutdown(socket.SHUT_WR)
                resp = http.client.HTTPResponse(client_sock)
                resp.begin()
                data = json.loads(resp.read().decode("utf-8"))
                return int(resp.status), data
            finally:
                client_sock.close()
                worker.join(timeout=2)

        def _exchange(
            method: str,
            path: str,
            payload: dict[str, Any] | None = None,
        ) -> tuple[int, dict[str, Any]]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                body = json.dumps(payload).encode("utf-8") if payload is not None else None
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
            except PermissionError:
                return _exchange_via_socketpair(method, path, payload)
            finally:
                conn.close()

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, health = _exchange("GET", "/health")
            assert status == 200
            assert health == {"status": "ok", "service": "cart-worker"}

            status, unapproved = _exchange(
                "POST",
                "/tools/cart.populate_cart",
                {
                    "context": PRIVATE_CONTEXT,
                    "arguments": VALID_CART_ARGS,
                    "hitl_approved": False,
                },
            )
            assert status == 428
            assert unapproved["error"]["code"] == "HITL_REQUIRED"

            status, approved = _exchange(
                "POST",
                "/tools/cart.populate_cart",
                {
                    "context": PRIVATE_CONTEXT,
                    "arguments": VALID_CART_ARGS,
                    "hitl_approved": True,
                },
            )
            assert status == 200
            assert approved["ok"] is True
            assert approved["result"]["status"] == "cart_ready"
            assert approved["result"]["checkout_url"] == "https://shop.example.com/cart"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_build_service_from_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cookie_root = tmp_path / "env_cookies"
        monkeypatch.setenv("CART_COOKIE_ROOT", str(cookie_root))
        monkeypatch.setenv("CART_BROWSER_BACKEND", "fake")
        svc = build_service_from_env()
        assert svc.cookie_root == cookie_root
        assert isinstance(svc.session_factory, FakeBrowserSessionFactory)


# ---------------------------------------------------------------------------
# 5. Container hardening, pyproject, and Compose invariant checks
# ---------------------------------------------------------------------------


class TestCartWorkerHardeningAndCompose:
    def test_dockerfile_enforces_non_root_assistant_uid_and_healthcheck(self) -> None:
        dockerfile = REPO_ROOT / "apps/sandboxes/cart-worker/Dockerfile"
        text = dockerfile.read_text(encoding="utf-8")
        assert "ARG ASSISTANT_UID=10001" in text
        assert "ARG ASSISTANT_GID=10001" in text
        assert "USER ${ASSISTANT_UID}:${ASSISTANT_GID}" in text
        assert "EXPOSE 8005" in text
        assert "HEALTHCHECK" in text
        assert "cart_worker.main" in text

    def test_pyproject_declares_playwright_dependency(self) -> None:
        pyproject = REPO_ROOT / "apps/sandboxes/cart-worker/pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        assert "playwright" in text.lower()
        assert 'name = "tea-agent-cart-worker"' in text

    def test_proposed_compose_snippet_satisfies_all_hard_invariants(self) -> None:
        compose_yaml = """
x-hardened-common: &hardened-common
  cap_drop:
    - ALL
  security_opt:
    - no-new-privileges:true
  restart: unless-stopped

x-untrusted-defaults: &untrusted-defaults
  <<: *hardened-common
  runtime: "${UNTRUSTED_RUNTIME:-runc}"
  user: "${ASSISTANT_UID:-10001}:${ASSISTANT_GID:-10001}"

networks:
  assistant_internal:
    internal: true
  assistant_egress:
    driver: bridge
  media_bridge:
    internal: true

services:
  cart-worker:
    <<: *untrusted-defaults
    profiles:
      - cart-worker
    build:
      context: ./apps/sandboxes/cart-worker
      dockerfile: Dockerfile
      args:
        ASSISTANT_UID: "${ASSISTANT_UID:-10001}"
        ASSISTANT_GID: "${ASSISTANT_GID:-10001}"
    read_only: true
    tmpfs:
      - /tmp:noexec,nosuid,size=128m
      - /run/cart-worker:nosuid,nodev,size=64m
    environment:
      TZ: "${TZ:-UTC}"
      LANGSMITH_TRACING: "${LANGSMITH_TRACING:-false}"
      LANGSMITH_GATEWAY: "${LANGSMITH_GATEWAY:-}"
      HOST: "0.0.0.0"
      PORT: "8005"
      CART_COOKIE_ROOT: "/run/cart-worker/user_data_dir"
    networks:
      - assistant_internal
      - assistant_egress
"""
        doc = yaml.safe_load(compose_yaml)
        assert validate_compose_document(doc, is_root=True) == []
        svc = doc["services"]["cart-worker"]
        assert svc["profiles"] == ["cart-worker"]
        assert svc["read_only"] is True
        assert set(svc["networks"]) == {"assistant_internal", "assistant_egress"}
        assert "UNTRUSTED_RUNTIME" in svc["runtime"]
