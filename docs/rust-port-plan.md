# Rust migration plan: proxy-suite-flake (Python)

1 package, 54 source files (33160 lines), 6 test files, 0 UI files, grouped into 8 units.

| Ready | Caution | Blocked | Keep in source language |
| ---: | ---: | ---: | ---: |
| 4 | 3 | 1 | 0 |

## Start here

Best first ports: safe to port (readiness) and worth porting (loops and string work, tests, size).

| # | Unit | Lines | Priority | Readiness | Tests | Bridge | Main risks |
| ---: | --- | ---: | ---: | ---: | ---: | --- | --- |
| 1 | `nix/options-doc/` | 59 | 85 | 91 | 0 | PyO3 | String offsets and slicing (4); Dynamic typing (1) |
| 2 | `modules/proxy-suite/zapret2/` | 24 | 82 | 94 | 0 | PyO3 | String offsets and slicing (2); Dynamic typing (2) |
| 3 | `zapret2-profiles/` | 149 | 82 | 86 | 0 | PyO3 | String offsets and slicing (3); Dynamic typing (5); Exceptions (1) |
| 4 | `pkgs/proxy-ctl/icons/` | 71 | 75 | 90 | 0 | PyO3 | String offsets and slicing (1); Regexes built at runtime (1); Dynamic typing (3) |

### `nix/options-doc/`

59 lines in 1 file, wave 0, priority 85, readiness 91, bridge **PyO3**.

- Leaf: imports no other unit.
- String offsets and slicing x4: `nix/options-doc/compact-fields.py:44`, `nix/options-doc/compact-fields.py:45`, `nix/options-doc/compact-fields.py:48`
- Dynamic typing x1: `nix/options-doc/compact-fields.py:26`

### `modules/proxy-suite/zapret2/`

24 lines in 1 file, wave 0, priority 82, readiness 94, bridge **PyO3**.

- Leaf: imports no other unit.
- String offsets and slicing x2: `modules/proxy-suite/zapret2/public-suffixes.py:6`, `modules/proxy-suite/zapret2/public-suffixes.py:7`
- Dynamic typing x2: `modules/proxy-suite/zapret2/public-suffixes.py:10`, `modules/proxy-suite/zapret2/public-suffixes.py:14`

### `zapret2-profiles/`

149 lines in 1 file, wave 0, priority 82, readiness 86, bridge **PyO3**.

- Leaf: imports no other unit.
- String offsets and slicing x3: `zapret2-profiles/convert-bats.py:45`, `zapret2-profiles/convert-bats.py:52`, `zapret2-profiles/convert-bats.py:55`
- Dynamic typing x5: `zapret2-profiles/convert-bats.py:44`, `zapret2-profiles/convert-bats.py:49`, `zapret2-profiles/convert-bats.py:70`
- Exceptions x1: `zapret2-profiles/convert-bats.py:54`

### `pkgs/proxy-ctl/icons/`

71 lines in 1 file, wave 0, priority 75, readiness 90, bridge **PyO3**.

- Leaf: imports no other unit.
- String offsets and slicing x1: `pkgs/proxy-ctl/icons/badges.py:87`
- Regexes built at runtime x1: `pkgs/proxy-ctl/icons/badges.py:43`
- Dynamic typing x3: `pkgs/proxy-ctl/icons/badges.py:42`, `pkgs/proxy-ctl/icons/badges.py:46`, `pkgs/proxy-ctl/icons/badges.py:73`

## Order by package

Packages come after the workspace packages they use. Inside a package, port by wave: a unit's imports are in earlier waves.

### 1. root (`.`, portable, 6 test files)

| Wave | Unit | Status | Lines | Readiness | Bridge | Main risks |
| ---: | --- | --- | ---: | ---: | --- | --- |
| 0 | `modules/proxy-suite/zapret2/` | ready | 24 | 94 | PyO3 | String offsets and slicing (2); Dynamic typing (2) |
| 0 | `nix/options-doc/` | ready | 59 | 91 | PyO3 | String offsets and slicing (4); Dynamic typing (1) |
| 0 | `pkgs/proxy-ctl/icons/` | ready | 71 | 90 | PyO3 | String offsets and slicing (1); Regexes built at runtime (1) |
| 0 | `zapret2-profiles/` | ready | 149 | 86 | PyO3 | String offsets and slicing (3); Dynamic typing (5) |
| 0 | `pkgs/` | caution | 83 | 78 | PyO3 | String offsets and slicing (5); Hash iteration order (1) |
| 0 | `pkgs/proxy-suite-dbus/` | caution | 1387 | 8 | PyO3 | Hash iteration order (10); String offsets and slicing (1) |
| 0 | `pkgs/proxy-ctl/` | blocked | 13345 | 0 | PyO3 | String offsets and slicing (161); Hash iteration order (99) |
| 0 | `scripts/` | caution | 18042 | 0 | PyO3 | Hash iteration order (203); String offsets and slicing (83) |

## PyPI dependencies

| Package | Units | Rust | Fit | Note |
| --- | ---: | --- | --- | --- |
| `dbus-next` | 2 | ? | unknown |  |
| `gi` | 2 | ? | unknown |  |
| `amneziawg-config` | 1 | ? | unknown |  |
| `awg-inbound` | 1 | ? | unknown |  |
| `inbound-apply` | 1 | ? | unknown |  |
| `inbound-manager` | 1 | ? | unknown |  |
| `inbound-netfilter` | 1 | ? | unknown |  |
| `inbound-policy` | 1 | ? | unknown |  |
| `inbound-runtime` | 1 | ? | unknown |  |
| `inbound-subscription` | 1 | ? | unknown |  |
| `mitm-attach` | 1 | ? | unknown |  |
| `mitm-attach-client` | 1 | ? | unknown |  |
| `mitm-request-log` | 1 | ? | unknown |  |
| `mitmproxy` | 1 | ? | unknown |  |
| `per-app-dns` | 1 | ? | unknown |  |
| `proxy-ctl` | 1 | ? | unknown |  |
| `proxy-inbound` | 1 | ? | unknown |  |
| `proxy-model` | 1 | ? | unknown |  |
| `proxy-parsing` | 1 | ? | unknown |  |
| `proxy-sni` | 1 | ? | unknown |  |
| `proxy-suite-dbus` | 1 | ? | unknown |  |
| `proxy-url-parsers` | 1 | ? | unknown |  |
| `subscription-meta` | 1 | ? | unknown |  |
| `textual` | 1 | ? | unknown |  |
| `warp-outbound` | 1 | ? | unknown |  |
| `rich` | 1 | owo-colors, anstream | good |  |

## Blocked

- `pkgs/proxy-ctl/`: Uses dynamic code (eval, new Function or computed imports).

## Risk guide

- **String offsets and slicing** (High): JS indexes strings in UTF-16 code units, Rust in UTF-8 bytes. Offsets that cross the boundary must be converted, or non-ASCII text gets wrong ranges silently.
- **Regex features the `regex` crate lacks** (High): Lookaround, backreferences and the `y` flag are not in the `regex` crate. Use `fancy-regex` for those patterns, or rewrite them, and test them on non-ASCII text: `\w`, `\b` and case-insensitive matching differ between engines even where a pattern compiles. JS `/i` without `u` never matches a non-ASCII letter to an ASCII one, Rust `(?i)` does (`ſ` matches `s`, the Kelvin sign `K` matches `k`): write `(?i-u)` or compare with `eq_ignore_ascii_case`.
- **Regexes built at runtime** (High): Patterns come from data or config in JS syntax. Rust regex syntax differs, so user-visible behavior can change. Pin it with tests on real patterns.
- **Dynamic code (eval, new Function, computed import)** (High): eval, new Function and computed imports have no Rust equivalent. Keep this part in JS or replace it with an explicit registry.
- **Dynamic typing** (Medium): Values whose shape is checked at runtime need an explicit Rust enum or `serde_json::Value`.
- **Exceptions** (Low): Thrown errors become `Result`. Errors crossing the bridge must map back to the same JS error shape.
- **Async and promises** (Medium): Promises become futures. Bridge with napi-rs `async fn` or `wasm-bindgen-futures`, or keep the async shell in JS and port the sync core.
- **Generators** (Medium): Lazy generators become iterators, or return a collected Vec across the bridge.
- **Class inheritance** (Medium): Class hierarchies become traits plus composition; `instanceof` checks become enums.
- **Number semantics** (Low): JS numbers are f64; bitwise ops truncate to i32; parseInt is lenient. Pick Rust integer types deliberately. Printing differs: `${n}` gives `1e+21`, `1e-7` and `0` for -0 where Rust's `{}` does not, so use `js::number_to_string`. `Math.round` rounds halves up (-2.5 gives -2), Rust's `round` away from zero: use `js::math_round`. `toFixed` rounds exact halves up ((2.5).toFixed(0) is "3"), Rust's `{:.0}` to even.
- **Integer width and overflow** (Medium): Python ints never overflow; C, Go and Java ints wrap or are undefined on overflow. Pick i64, i128 or a bignum crate deliberately, and use wrapping_* where the source wraps.
- **Division and modulo** (Medium): Python `//` and `%` floor toward negative infinity; Rust `/` and `%` truncate: use `div_euclid`/`rem_euclid` or explicit floor math. C division by zero is undefined.
- **Hash iteration order** (High): Set and map iteration order comes from the source language's hash function. A port cannot reproduce it: sort before output, or make the order part of the contract.
- **Concurrency** (Medium): Threads, goroutines and locks need a design in Rust (channels, Send/Sync), not a line-by-line translation; keep concurrency in the caller where possible.
- **Runtime changes to code** (High): Code that rewrites classes or modules at runtime has no Rust equivalent: keep it in the source language and port the stable parts.
- **Clock and random numbers** (Low): Results that depend on the time or on random numbers differ on every run, so a plain recording cannot pin them down. Record with `record --pin-clock` (TS/JS with the napi bridge, Python): `Date.now()`, `new Date()` and `Math.random` (`time.time`, `datetime.now` and `random`) then return fixed values during record, diff and gate, and the port reads the same ones from `src/port/pinned.rs` (`now_ms()`, `random()`, a documented mulberry32). Or pass the time and the seed in as parameters.
