"""Shared physical return limit for Armado Central APIs.

The 100 g allowance is one margin for the complete Armado delivery (or for
the complete set of origins in a Mesa union).  It is deliberately not a
per-origin or per-piece allowance and is not used by other return flows.
"""

from decimal import Decimal


ARMADO_RETURN_MARGIN_KG = Decimal("0.100")


def armado_return_limit(delivered_kg):
    """Return the maximum measured NET accepted for this Armado return."""
    return delivered_kg + ARMADO_RETURN_MARGIN_KG
