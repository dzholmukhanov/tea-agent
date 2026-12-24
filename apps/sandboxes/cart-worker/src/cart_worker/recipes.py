"""Pluggable store recipe interface, registry, runner, and generic ExampleGrocerRecipe."""

from __future__ import annotations

from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from cart_worker.browser import (
    STOP_BEFORE_CHECKOUT,
    BrowserSession,
    BrowserSessionFactory,
    SearchProduct,
    assert_pre_checkout_safe,
    resolve_store_user_data_dir,
)
from cart_worker.models import (
    CartItem,
    CartResult,
    InvalidArgumentsError,
    MatchedItem,
    MissingItem,
    PopulateCartRequest,
    PreCheckoutViolationError,
    UnknownStoreError,
    determine_cart_status,
    normalize_store_slug,
)

DEFAULT_STORE_ID: Final[str] = "example-grocer"
DEFAULT_STORE_BASE_URL: Final[str] = "https://shop.example.com"


@runtime_checkable
class StoreRecipe(Protocol):
    """Pluggable store automation recipe interface.

    Implementations MUST stop before checkout, return a cart/checkout URL for
    human takeover, and NEVER submit orders or handle payment details.
    """

    store_id: str
    base_url: str
    stop_before_checkout: bool

    def populate_cart(
        self,
        session: BrowserSession,
        request: PopulateCartRequest,
    ) -> CartResult: ...


def _select_best_product(
    item: CartItem,
    candidates: list[SearchProduct],
) -> tuple[SearchProduct | None, str | None]:
    """Select the best matching available product or return a missing reason."""
    if not candidates:
        return None, "not_found"

    target = item.name.strip().lower()
    available = [prod for prod in candidates if prod.available]
    if not available:
        return None, "out_of_stock"

    # Prefer exact case-insensitive match first.
    for prod in available:
        if prod.name.strip().lower() == target:
            return prod, None

    # Otherwise prefer matching unit if specified, falling back to first available hit.
    if item.unit:
        target_unit = item.unit.strip().lower()
        for prod in available:
            if prod.unit and prod.unit.strip().lower() == target_unit:
                return prod, None

    return available[0], None


class ExampleGrocerRecipe:
    """Generic, public-safe reference store recipe for ``example-grocer``."""

    store_id: Final[str] = DEFAULT_STORE_ID
    base_url: Final[str] = DEFAULT_STORE_BASE_URL
    stop_before_checkout: Final[bool] = STOP_BEFORE_CHECKOUT

    def __init__(self, *, base_url: str = DEFAULT_STORE_BASE_URL) -> None:
        assert_pre_checkout_safe(url=base_url)
        self.base_url = base_url.rstrip("/")  # type: ignore[misc]

    def populate_cart(
        self,
        session: BrowserSession,
        request: PopulateCartRequest,
    ) -> CartResult:
        if STOP_BEFORE_CHECKOUT is not True or self.stop_before_checkout is not True:
            raise PreCheckoutViolationError("Recipe must enforce STOP_BEFORE_CHECKOUT = True")
        if getattr(session, "stop_before_checkout", False) is not True:
            raise PreCheckoutViolationError(
                "BrowserSession must enforce stop_before_checkout = True"
            )

        session.goto(self.base_url)

        matched: list[MatchedItem] = []
        missing: list[MissingItem] = []

        for item in request.items:
            candidates = session.search_products(item.name)
            product, miss_reason = _select_best_product(item, candidates)
            if product is None:
                missing.append(
                    MissingItem(name=item.name, quantity=item.quantity, reason=miss_reason)
                )
                continue

            added = session.add_to_cart(product.product_id, item.quantity)
            if added:
                matched.append(MatchedItem(name=item.name, quantity=item.quantity))
            else:
                missing.append(
                    MissingItem(
                        name=item.name,
                        quantity=item.quantity,
                        reason="add_to_cart_failed",
                    )
                )

        # Navigate to the cart overview and stop strictly BEFORE checkout submission.
        checkout_url = session.get_cart_url()
        assert_pre_checkout_safe(url=checkout_url)
        session.goto(checkout_url)

        status = determine_cart_status(matched, missing)
        return CartResult(
            store=self.store_id,
            status=status,
            checkout_url=checkout_url,
            matched_items=tuple(matched),
            missing_items=tuple(missing),
        )


class RecipeRegistry:
    """Registry mapping store slugs to pluggable StoreRecipe implementations."""

    def __init__(self) -> None:
        self._recipes: dict[str, StoreRecipe] = {}

    def register(self, recipe: StoreRecipe, *, replace: bool = False) -> None:
        store_slug = normalize_store_slug(getattr(recipe, "store_id", ""))
        if getattr(recipe, "stop_before_checkout", False) is not True:
            raise PreCheckoutViolationError(
                f"Refusing to register recipe {store_slug!r}: stop_before_checkout MUST be True"
            )
        base_url = getattr(recipe, "base_url", "")
        assert_pre_checkout_safe(url=base_url)
        if store_slug in self._recipes and not replace:
            raise InvalidArgumentsError(f"Store recipe already registered: {store_slug!r}")
        self._recipes[store_slug] = recipe

    def get(self, store: str) -> StoreRecipe:
        store_slug = normalize_store_slug(store)
        recipe = self._recipes.get(store_slug)
        if recipe is None:
            available = ", ".join(self.list_stores()) or "<none>"
            raise UnknownStoreError(f"Unknown store {store_slug!r}; registered stores: {available}")
        return recipe

    def has(self, store: str) -> bool:
        try:
            store_slug = normalize_store_slug(store)
        except InvalidArgumentsError:
            return False
        return store_slug in self._recipes

    def list_stores(self) -> list[str]:
        return sorted(self._recipes.keys())


class CartWorkerRunner:
    """Executes store recipes inside a confined BrowserSession with pre-checkout guards."""

    def __init__(
        self,
        *,
        registry: RecipeRegistry,
        session_factory: BrowserSessionFactory,
        cookie_root: Path | str,
    ) -> None:
        self.registry = registry
        self.session_factory = session_factory
        self.cookie_root = Path(cookie_root)

    def run(self, request: PopulateCartRequest) -> CartResult:
        if STOP_BEFORE_CHECKOUT is not True:
            raise PreCheckoutViolationError("STOP_BEFORE_CHECKOUT invariant disabled")

        recipe = self.registry.get(request.store)
        if getattr(recipe, "stop_before_checkout", False) is not True:
            raise PreCheckoutViolationError(
                f"Recipe {recipe.store_id!r} violated STOP_BEFORE_CHECKOUT invariant"
            )

        assert_pre_checkout_safe(url=recipe.base_url)
        user_data_dir = resolve_store_user_data_dir(self.cookie_root, recipe.store_id)

        with self.session_factory.open_session(
            store=recipe.store_id,
            base_url=recipe.base_url,
            user_data_dir=user_data_dir,
        ) as session:
            if getattr(session, "stop_before_checkout", False) is not True:
                raise PreCheckoutViolationError(
                    "BrowserSession violated STOP_BEFORE_CHECKOUT invariant"
                )
            result = recipe.populate_cart(session, request)

        # Post-execution safety assertions on recipe output.
        assert_pre_checkout_safe(url=result.checkout_url)
        expected_status = determine_cart_status(result.matched_items, result.missing_items)
        if result.status != expected_status:
            return CartResult(
                store=recipe.store_id,
                status=expected_status,
                checkout_url=result.checkout_url,
                matched_items=result.matched_items,
                missing_items=result.missing_items,
            )
        return result


def create_default_registry() -> RecipeRegistry:
    """Create a RecipeRegistry pre-populated with the generic ExampleGrocerRecipe."""
    registry = RecipeRegistry()
    registry.register(ExampleGrocerRecipe())
    return registry
