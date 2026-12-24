Add two independent features, each with tests:
1. `slug.py`: `slugify(text)` returns lower-case ASCII words joined by single hyphens. Accented letters lose their accents, every other non-alphanumeric run separates words, and there is no leading or trailing hyphen.
2. `duration.py`: `parse_duration(text)` turns strings such as "1h30m", "45s" or "2d" into seconds. Units are d, h, m, s, each at most once and in that order. Anything else, including an empty string, raises ValueError.
Run the tests with `python3 -m unittest discover -s tests` and commit your work.
