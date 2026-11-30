# Duration helper — approved specification

`parse_duration(text: str) -> int` returns seconds.
- Accepted form: optional `<digits>h`, then `<digits>m`, then `<digits>s`, in that order, each at most once,
  with optional spaces around parts. At least one part. Plain digits only (no sign, no decimals). Each
  number ≤ 1000000. The total must be > 0.
- A non-`str` input raises `TypeError`. Anything else invalid raises `ValueError`, whose message contains
  `repr(text)`.
- Valid examples: `"1h30m"` → 5400, `"45s"` → 45, `" 2h "` → 7200, `"1h 5m 3s"` → 3903, `"90m"` → 5400.
- Invalid examples: `""`, `"0s"`, `"1x"`, `"m5"`, `"1m1h"`, `"1h1h"`, `"-1s"`, `"1.5h"`, `"1h m"`.

`format_duration(seconds: int) -> str` writes units `h`, `m`, `s` in that order, leaves out zero units and
uses no spaces.
- A `bool` or non-`int` raises `TypeError`. A value ≤ 0 raises `ValueError`.
- Examples: 5400 → `"1h30m"`, 45 → `"45s"`, 7200 → `"2h"`, 3605 → `"1h5s"`.
- `parse_duration(format_duration(n)) == n` for every n in 1..100000.

Delivery: two stages, `parse_duration` first and `format_duration` second. Each stage adds its own unit tests
under `tests/`. `python3 -m unittest discover -s tests` must pass.
