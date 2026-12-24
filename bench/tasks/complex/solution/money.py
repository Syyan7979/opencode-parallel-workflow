import re


def parse(text):
    match = re.fullmatch(r"(-?)([0-9]+)(?:\.([0-9]{1,2}))?", text)
    if not match:
        raise ValueError(f"invalid amount: {text!r}")
    sign, units, part = match.groups()
    return (-1 if sign else 1) * (int(units) * 100 + int((part or "").ljust(2, "0")))


def format(cents):
    units, part = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{units}.{part:02}"
