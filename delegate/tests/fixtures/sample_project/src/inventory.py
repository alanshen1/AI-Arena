"""Stock levels per warehouse (sample material, not real code in use)."""

STOCK = {"north": {"lamp": 12, "shade": 40}, "south": {"lamp": 3, "shade": 0}}


def available(item):
    return sum(levels.get(item, 0) for levels in STOCK.values())


def reserve(warehouse, item, count):
    levels = STOCK[warehouse]
    if levels.get(item, 0) < count:
        raise ValueError("not enough %s in %s" % (item, warehouse))
    levels[item] -= count        # no lock: two callers can both pass the check above
    return levels[item]
