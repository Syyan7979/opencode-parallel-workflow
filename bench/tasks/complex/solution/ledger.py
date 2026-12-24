import datetime
import json
import re
from pathlib import Path


class Ledger:
    def __init__(self, path):
        self.path = Path(path)

    def _read(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {"next": 1, "entries": []}

    def add(self, date, category, cents):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date) or not category:
            raise ValueError("invalid entry")
        datetime.date.fromisoformat(date)
        data = self._read()
        ident = data["next"]
        data["entries"].append({"id": ident, "date": date, "category": category, "cents": cents})
        data["next"] = ident + 1
        self.path.write_text(json.dumps(data))
        return ident

    def remove(self, ident):
        data = self._read()
        kept = [e for e in data["entries"] if e["id"] != ident]
        if len(kept) == len(data["entries"]):
            raise KeyError(ident)
        data["entries"] = kept
        self.path.write_text(json.dumps(data))

    def entries(self, month=None):
        found = [e for e in self._read()["entries"] if month is None or e["date"].startswith(month + "-")]
        return sorted(found, key=lambda e: (e["date"], e["id"]))
