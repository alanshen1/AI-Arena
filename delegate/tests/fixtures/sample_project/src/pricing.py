"""Order totals with tiered discounts (sample material, not real code in use)."""

TIERS = ((100, 0.10), (50, 0.05))    # (minimum quantity, discount)


def discount(quantity):
    for minimum, rate in TIERS:
        if quantity >= minimum:
            return rate
    return 0.0


def total(unit_price, quantity):
    return round(unit_price * quantity * (1 - discount(quantity)), 2)
