Build a small expense tracker, standard library only, with tests. The parts share these contracts:
- `money.py`: `parse(text) -> int` cents from "12", "12.5" or "12.34" (optional leading "-"), else ValueError; `format(cents) -> str` with two decimals.
- `ledger.py`: `Ledger(path)` stores entries in a JSON file that may not exist yet. `add(date, category, cents) -> int` returns a new id starting at 1 and never reused; `remove(id)` raises KeyError for an unknown id; `entries(month=None)` returns dicts with id, date, category, cents, ordered by date then id. Dates are YYYY-MM-DD, months YYYY-MM; an invalid date or empty category raises ValueError.
- `report.py`: `totals(entries) -> list of (category, cents)`, largest total first, ties by category.
- `cli.py`: `python3 cli.py FILE add DATE CATEGORY AMOUNT` prints the id; `remove ID`; `report [--month YYYY-MM]` prints one "category amount" line per total. A bad value or unknown id prints a message to stderr and exits 1.
Run the tests with `python3 -m unittest discover -s tests` and commit your work.
