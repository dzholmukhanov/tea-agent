"""Strict input/output models, validation, and payment-credential blocking for cart-worker."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

CartStatus = Literal["cart_ready", "partial", "empty"]

ALLOWED_REQUEST_KEYS: frozenset[str] = frozenset({"store", "items"})
ALLOWED_ITEM_KEYS: frozenset[str] = frozenset({"name", "quantity", "unit", "notes"})

MAX_CART_ITEMS = 100
MAX_ITEM_NAME_LENGTH = 200
MAX_UNIT_LENGTH = 32
MAX_NOTES_LENGTH = 300

STORE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
KEY_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# Payment, banking, and authentication fields are strictly forbidden anywhere in the payload.
FORBIDDEN_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "account_number",
        "api_key",
        "auth",
        "auth_token",
        "bank",
        "bank_account",
        "bic",
        "billing",
        "billing_address",
        "card",
        "card_number",
        "cardholder",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "credit_card",
        "csc",
        "cvc",
        "cvv",
        "debit_card",
        "expiration",
        "expiry",
        "iban",
        "pan",
        "passcode",
        "passwd",
        "password",
        "payment",
        "payment_details",
        "payment_info",
        "payment_method",
        "payment_token",
        "paypal",
        "pin",
        "routing_number",
        "secret",
        "secrets",
        "session_id",
        "ssn",
        "stripe",
        "swift",
        "tax_id",
        "token",
        "wallet",
    }
)

FORBIDDEN_CREDENTIAL_TOKENS: frozenset[str] = frozenset(
    {
        "bank",
        "bic",
        "billing",
        "card",
        "cardholder",
        "cardnumber",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "creditcard",
        "csc",
        "cvc",
        "cvv",
        "debitcard",
        "iban",
        "passcode",
        "passwd",
        "password",
        "payment",
        "paypal",
        "pin",
        "secret",
        "secrets",
        "stripe",
        "swift",
        "token",
        "wallet",
    }
)


class CartWorkerError(Exception):
    """Base error for cart-worker operations."""


class InvalidArgumentsError(CartWorkerError):
    """Raised when tool arguments violate the strict cart-worker schema."""


class PaymentCredentialError(InvalidArgumentsError):
    """Raised when a payload contains forbidden payment or credential fields."""


class UnknownStoreError(InvalidArgumentsError):
    """Raised when no recipe is registered for the requested store."""


class ForbiddenError(CartWorkerError):
    """Raised when the caller context or requested path is unauthorized."""


class PathTraversalError(ForbiddenError):
    """Raised when a user_data_dir escapes the configured cookie root or traverses a symlink."""


class HITLRequiredError(CartWorkerError):
    """Raised when cart.populate_cart is invoked without explicit human approval."""


class ToolNotFoundError(CartWorkerError):
    """Raised when an unknown MCP tool name is requested."""


class PreCheckoutViolationError(CartWorkerError):
    """Raised when any component attempts checkout submission, payment entry, or order placement."""


class BrowserSessionError(CartWorkerError):
    """Raised when the browser session fails to initialize or execute a safe action."""


@dataclass(frozen=True)
class CartItem:
    """Validated shopping list entry."""

    name: str
    quantity: int | float
    unit: str | None = None
    notes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "quantity": self.quantity,
        }
        if self.unit is not None:
            payload["unit"] = self.unit
        if self.notes is not None:
            payload["notes"] = self.notes
        return payload


@dataclass(frozen=True)
class PopulateCartRequest:
    """Validated request matching the cart-worker input contract."""

    store: str
    items: tuple[CartItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "items": [item.to_dict() for item in self.items],
        }


@dataclass(frozen=True)
class MatchedItem:
    """An item successfully added to the store shopping cart."""

    name: str
    quantity: int | float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "quantity": self.quantity,
        }


@dataclass(frozen=True)
class MissingItem:
    """An item that could not be added to the store shopping cart."""

    name: str
    quantity: int | float
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "quantity": self.quantity,
        }
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class CartResult:
    """Structured output matching docs/contracts/mcp-tools.md."""

    store: str
    status: CartStatus
    checkout_url: str
    matched_items: tuple[MatchedItem, ...]
    missing_items: tuple[MissingItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "status": self.status,
            "checkout_url": self.checkout_url,
            "matched_items": [item.to_dict() for item in self.matched_items],
            "missing_items": [item.to_dict() for item in self.missing_items],
        }


def determine_cart_status(
    matched_items: Sequence[MatchedItem],
    missing_items: Sequence[MissingItem],
) -> CartStatus:
    """Derive canonical cart status from matched and missing item lists."""
    if not matched_items:
        return "empty"
    if missing_items:
        return "partial"
    return "cart_ready"


def _is_forbidden_credential_key(key: str) -> bool:
    """Return True if a dictionary key looks like a payment or credential field."""
    split_camel = CAMEL_BOUNDARY_RE.sub("_", key.strip())
    normalized = re.sub(r"[\s\-]+", "_", split_camel.lower()).strip("_")
    if normalized in FORBIDDEN_CREDENTIAL_KEYS:
        return True
    tokens = [tok for tok in KEY_TOKEN_SPLIT_RE.split(normalized) if tok]
    if any(tok in FORBIDDEN_CREDENTIAL_TOKENS for tok in tokens):
        return True
    joined = "".join(tokens)
    return joined in FORBIDDEN_CREDENTIAL_TOKENS


def assert_no_payment_or_credential_fields(payload: Any, *, path: str = "arguments") -> None:
    """Recursively reject any payment, banking, or credential keys in the input payload."""
    if isinstance(payload, dict):
        for raw_key, value in payload.items():
            key = str(raw_key)
            if _is_forbidden_credential_key(key):
                raise PaymentCredentialError(
                    f"Forbidden payment or credential field '{key}' at {path}: "
                    "cart-worker never accepts payment details or credentials"
                )
            assert_no_payment_or_credential_fields(value, path=f"{path}.{key}")
    elif isinstance(payload, list):
        for idx, entry in enumerate(payload):
            assert_no_payment_or_credential_fields(entry, path=f"{path}[{idx}]")


def normalize_store_slug(store: Any) -> str:
    """Validate and normalize a store identifier slug."""
    if not isinstance(store, str):
        raise InvalidArgumentsError("Argument 'store' must be a non-empty string")
    normalized = store.strip().lower()
    if not normalized or not STORE_SLUG_RE.match(normalized):
        raise InvalidArgumentsError("Argument 'store' must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    return normalized


def _validate_item(raw_item: Any, index: int) -> CartItem:
    if not isinstance(raw_item, dict):
        raise InvalidArgumentsError(f"items[{index}] must be a JSON object")

    assert_no_payment_or_credential_fields(raw_item, path=f"arguments.items[{index}]")

    unknown_keys = sorted(set(raw_item.keys()) - ALLOWED_ITEM_KEYS)
    if unknown_keys:
        raise InvalidArgumentsError(
            f"items[{index}] contains unsupported field(s): {', '.join(unknown_keys)}"
        )

    raw_name = raw_item.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise InvalidArgumentsError(f"items[{index}].name must be a non-empty string")
    name = raw_name.strip()
    if len(name) > MAX_ITEM_NAME_LENGTH:
        raise InvalidArgumentsError(
            f"items[{index}].name exceeds maximum length of {MAX_ITEM_NAME_LENGTH} characters"
        )

    raw_qty = raw_item.get("quantity")
    if isinstance(raw_qty, bool) or not isinstance(raw_qty, int | float):
        raise InvalidArgumentsError(f"items[{index}].quantity must be a positive number")
    if not math.isfinite(raw_qty) or raw_qty <= 0:
        raise InvalidArgumentsError(f"items[{index}].quantity must be finite and greater than 0")
    quantity: int | float = int(raw_qty) if isinstance(raw_qty, int) else float(raw_qty)

    unit: str | None = None
    if "unit" in raw_item and raw_item["unit"] is not None:
        raw_unit = raw_item["unit"]
        if not isinstance(raw_unit, str) or not raw_unit.strip():
            raise InvalidArgumentsError(f"items[{index}].unit must be a non-empty string")
        unit = raw_unit.strip()
        if len(unit) > MAX_UNIT_LENGTH:
            raise InvalidArgumentsError(
                f"items[{index}].unit exceeds maximum length of {MAX_UNIT_LENGTH} characters"
            )

    notes: str | None = None
    if "notes" in raw_item and raw_item["notes"] is not None:
        raw_notes = raw_item["notes"]
        if not isinstance(raw_notes, str):
            raise InvalidArgumentsError(f"items[{index}].notes must be a string")
        cleaned_notes = raw_notes.strip()
        if len(cleaned_notes) > MAX_NOTES_LENGTH:
            raise InvalidArgumentsError(
                f"items[{index}].notes exceeds maximum length of {MAX_NOTES_LENGTH} characters"
            )
        notes = cleaned_notes or None

    return CartItem(name=name, quantity=quantity, unit=unit, notes=notes)


def validate_populate_cart_args(arguments: Any) -> PopulateCartRequest:
    """Strictly validate arguments for cart.populate_cart.

    Accepts ONLY ``{store: str, items: [{name, quantity, unit?, notes?}]}``.
    Rejects unknown keys and explicitly blocks payment/credential fields anywhere
    in top-level or item objects.
    """
    if not isinstance(arguments, dict):
        raise InvalidArgumentsError("Request field 'arguments' must be a JSON object")

    assert_no_payment_or_credential_fields(arguments, path="arguments")

    unknown_top = sorted(set(arguments.keys()) - ALLOWED_REQUEST_KEYS)
    if unknown_top:
        raise InvalidArgumentsError(f"Unsupported top-level argument(s): {', '.join(unknown_top)}")

    store = normalize_store_slug(arguments.get("store"))

    raw_items = arguments.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise InvalidArgumentsError("Argument 'items' must be a non-empty list")
    if len(raw_items) > MAX_CART_ITEMS:
        raise InvalidArgumentsError(
            f"Argument 'items' exceeds maximum length of {MAX_CART_ITEMS} items"
        )

    items = tuple(_validate_item(item, idx) for idx, item in enumerate(raw_items))
    return PopulateCartRequest(store=store, items=items)
