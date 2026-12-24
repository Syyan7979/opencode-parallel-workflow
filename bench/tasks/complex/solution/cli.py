import argparse
import sys

import money
from ledger import Ledger
from report import totals

parser = argparse.ArgumentParser()
parser.add_argument("file")
sub = parser.add_subparsers(dest="command", required=True)
add = sub.add_parser("add")
for name in ("date", "category", "amount"):
    add.add_argument(name)
sub.add_parser("remove").add_argument("id")
sub.add_parser("report").add_argument("--month")
args = parser.parse_args()
ledger = Ledger(args.file)
try:
    if args.command == "add":
        print(ledger.add(args.date, args.category, money.parse(args.amount)))
    elif args.command == "remove":
        ledger.remove(int(args.id))
    else:
        for category, cents in totals(ledger.entries(args.month)):
            print(category, money.format(cents))
except (ValueError, KeyError) as error:
    print(f"error: {error}", file=sys.stderr)
    sys.exit(1)
