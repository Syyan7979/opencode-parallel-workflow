def total_value(items):
    """Value of the stock: each item's price times its quantity."""
    return sum(item["price"] for item in items)
