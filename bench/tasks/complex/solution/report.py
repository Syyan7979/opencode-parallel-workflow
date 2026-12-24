def totals(entries):
    sums = {}
    for entry in entries:
        sums[entry["category"]] = sums.get(entry["category"], 0) + entry["cents"]
    return sorted(sums.items(), key=lambda item: (-item[1], item[0]))
