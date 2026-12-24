def total_value(items):
    """Value of the stock: each item's price times its quantity."""
    return sum(item["price"] * item["quantity"] for item in items)
