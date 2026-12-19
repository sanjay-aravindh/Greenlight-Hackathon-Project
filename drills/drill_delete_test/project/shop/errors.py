"""Exceptions raised by the shop."""


class ShopError(Exception):
    """Base class for all shop errors."""


class UnknownProductError(ShopError):
    """Raised when a SKU is not in the catalog."""


class OutOfStockError(ShopError):
    """Raised when an order asks for more units than are in stock."""


class InvalidCodeError(ShopError):
    """Raised when a discount code is malformed or unknown."""


class ExpiredCodeError(ShopError):
    """Raised when a discount code is past its expiry date."""
