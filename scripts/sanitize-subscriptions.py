#!/usr/bin/env python3
"""Print a shareable, redacted layout of one or more proxy subscriptions.

This is a local-only helper. It reads subscription URLs, a file of URLs, or a file of
share-links (vless/vmess/trojan/ss/...), and prints only:

  - the subscription alias / tag,
  - the number of entries,
  - per entry: index, remark with every secret replaced by XXX, and the HOME/WHITELIST
    verdict of the build-time classifier.

It never prints a URL, host, port, UUID, password, flow detail, or full share-link.
The output is safe to paste into a chat.

Parsing the body of a fetched subscription and slugifying remarks reuse
scripts/proxy_parsing.py when it can be imported; the small fallback keeps the script
usable on its own.

Usage example:
  python3 scripts/sanitize-subscriptions.py --sub main --url-file /run/secrets/main-sub
"""

import argparse
import base64
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import proxy_parsing as _proxy_parsing
except Exception:  # pragma: no cover - only when run without the sibling scripts
    _proxy_parsing = None

DEFAULT_USER_AGENT = "sanitize-subscriptions/1.0"

# ---------------------------------------------------------------------------
# Classifier parity
# ---------------------------------------------------------------------------
# Byte-for-byte transcription of modules/proxy-suite/autogroups.nix:
#   tokenize, foldedTokens, foldedTagTokens, isWhitelist, classifyTag.
#
# Parity notes:
#   - separators are the Nix regex "[-_ .|/[:space:]]+"; [:space:] is ASCII in Nix, so
#     Python uses re.ASCII and does not treat every Unicode space as a separator;
#   - Nix lib.toLower folds ASCII only, so this helper does the same (no NFKC and no
#     Unicode casefold). The Nix runtime stage owns Unicode folding;
#   - U+FE0F is stripped before comparison, matching stripVs16 in autogroups.nix, so
#     "\U0001F3F3\uFE0F" and "\U0001F3F3" classify the same.

WHITELIST_TOKENS = ("WL", "WLTE", "LTE", "\U0001F3F3\uFE0F")
TOKEN_SEPARATORS = re.compile(r"[-_ .|/\s]+", re.ASCII)
VS16 = "\ufe0f"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold_token(token):
    # stripVs16 then lib.toLower, in the same order as autogroups.nix.
    return token.replace(VS16, "").translate(_ASCII_LOWER)


_WANTED = frozenset(_fold_token(token) for token in WHITELIST_TOKENS)


def tokenize(tag):
    """autogroups.nix tokenize: split on the Nix separator class, drop empty strings."""
    return [token for token in TOKEN_SEPARATORS.split(tag) if token]


def is_whitelist(tag):
    """autogroups.nix isWhitelist: token-boundary match, not substring."""
    return any(_fold_token(token) in _WANTED for token in tokenize(tag))


def classify_tag(tag):
    """autogroups.nix classifyTag."""
    return "whitelist" if is_whitelist(tag) else "home"


def _is_marker(token):
    return bool(token) and _fold_token(token) in _WANTED


def _slugify(remark):
    if _proxy_parsing is not None:
        return _proxy_parsing.slugify_tag(remark)
    slug = re.sub(r"[^\w-]", "-", remark)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug[:60] or "proxy"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_ANY_URI_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+")
_UUID_RE = re.compile(
    r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}"
    r"-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f])"
)
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_BRACKET_IPV6_RE = re.compile(r"\[[0-9A-Fa-f:.]{2,}\]")
_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![0-9A-Fa-f:])"
)
_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,63}(?![A-Za-z0-9-])"
)
_HOST_PORT_RE = re.compile(r":\d{1,5}(?![0-9])")

# Query keys whose value may be a host or an address. Those go through the same
# label-preserving domain redaction as the server host.
_HOST_QUERY_KEYS = frozenset({"host", "sni", "authority"})
# Query keys whose value is otherwise sensitive or a flow detail that must not print.
_LITERAL_QUERY_KEYS = frozenset(
    {
        "path",
        "servicename",
        "pbk",
        "sid",
        "spx",
        "extra",
        "flow",
        "plugin",
        "obfs",
        "obfs-password",
        "password",
        "id",
        "alterid",
        "alpn",
        "auth",
        "pinsha256",
        "uuid",
    }
)

_VMESS_SECRET_KEYS = (
    "add",
    "port",
    "id",
    "aid",
    "scy",
    "net",
    "type",
    "host",
    "path",
    "tls",
    "sni",
    "alpn",
)


def _b64decode(text):
    """Decode standard or URL-safe base64, with or without padding; "" on failure."""
    if not text:
        return ""
    cleaned = re.sub(r"\s+", "", text).translate(str.maketrans("-_", "+/"))
    padding = "=" * (-len(cleaned) % 4)
    try:
        return base64.b64decode(cleaned + padding).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _fragment(link):
    if "#" not in link:
        return ""
    return urllib.parse.unquote(link.split("#", 1)[1]).strip()


def _redact_label(label):
    """Redact hostname label parts, but keep WL/WLTE/LTE/flag tokens and separators."""
    pieces = re.split(r"([-_]+)", label)
    output = []
    for piece in pieces:
        if not piece:
            continue
        if piece in ("-", "_") or _is_marker(piece):
            output.append(piece)
        else:
            output.append("XXX")
    return "".join(output)


def _redact_domain(match):
    # Keep separators and whitelist markers; no other hostname label survives.
    return ".".join(_redact_label(label) for label in match.group(0).split("."))


def _add_literal_secret(secrets, value):
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value or value in ("/", "."):
        return
    secrets.add(value)
    # A remark may show the URL-encoded spelling of the same secret.
    if len(value) >= 3:
        for encoded in (
            urllib.parse.quote(value, safe=""),
            urllib.parse.quote_plus(value),
        ):
            if len(encoded) >= 3:
                secrets.add(encoded)


def _add_host_secret(secrets, host):
    """Dotted hosts are handled structurally by _redact_domain, preserving markers."""
    if not host:
        return
    host = host.strip().strip("[]")
    if not host:
        return
    # A host:port or [host]:port authority: keep the host for the domain pass.
    if "]" in host:
        host = host.split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    if not host or "." in host or ":" in host:
        return
    if _is_marker(host):
        return
    secrets.add(host)


def _ss_secrets(link, secrets):
    raw = link.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
    raw = urllib.parse.unquote(raw)
    userinfo = raw.rsplit("@", 1)[0] if "@" in raw else raw
    decoded = _b64decode(userinfo)
    if decoded and (":" in decoded or "@" in decoded):
        # The whole userinfo token is secret too; keep no copy of it.
        _add_literal_secret(secrets, userinfo)
        userinfo = decoded.rsplit("@", 1)[0] if "@" in decoded else decoded
    if ":" in userinfo:
        _, _, password = userinfo.partition(":")
        _add_literal_secret(secrets, password)
    if "@" not in raw:
        # Legacy ss://base64(method:password@host:port).
        legacy = _b64decode(raw)
        if legacy and "@" in legacy:
            legacy_userinfo = legacy.rsplit("@", 1)[0]
            _add_literal_secret(secrets, legacy_userinfo)
            _, _, password = legacy_userinfo.partition(":")
            _add_literal_secret(secrets, password)


def _vmess_json(link):
    body = link.split("://", 1)[1].split("#", 1)[0]
    try:
        value = json.loads(_b64decode(body))
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def parse_link(link):
    """Return (remark, secrets, host, port); never raises on a malformed link."""
    scheme_match = _SCHEME_RE.match(link)
    scheme = scheme_match.group(1).lower() if scheme_match else ""
    secrets = set()
    remark = ""
    host = None
    port = None

    if scheme == "vmess":
        payload = _vmess_json(link)
        if payload:
            remark = urllib.parse.unquote(str(payload.get("ps") or ""))
            for key in _VMESS_SECRET_KEYS:
                if key not in payload:
                    continue
                value = payload[key]
                if key in ("add", "host", "sni"):
                    _add_host_secret(secrets, value if isinstance(value, str) else None)
                elif key != "port":
                    _add_literal_secret(secrets, value)
            host = payload.get("add")
            port = payload.get("port")
            _add_host_secret(secrets, host if isinstance(host, str) else None)
        fragment = _fragment(link)
        if not remark:
            remark = fragment
        return remark, secrets, host, port

    remark = _fragment(link)
    try:
        parts = urllib.parse.urlsplit(link)
    except ValueError:
        parts = None

    if parts is not None:
        host = parts.hostname
        try:
            port = parts.port
        except ValueError:
            port = None
        if parts.username:
            _add_literal_secret(secrets, urllib.parse.unquote(parts.username))
        if parts.password:
            _add_literal_secret(secrets, urllib.parse.unquote(parts.password))

        for key, values in urllib.parse.parse_qs(
            parts.query, keep_blank_values=False
        ).items():
            lower = key.lower()
            for value in values:
                decoded = urllib.parse.unquote(value)
                if lower in _HOST_QUERY_KEYS:
                    _add_host_secret(secrets, decoded)
                elif lower in _LITERAL_QUERY_KEYS:
                    _add_literal_secret(secrets, decoded)
                    _add_literal_secret(secrets, value)
                    if lower == "path":
                        _add_literal_secret(secrets, decoded.strip("/"))
                        _add_literal_secret(secrets, value.strip("/"))
                    elif lower == "plugin":
                        for piece in decoded.split(";"):
                            name, _, plugin_secret = piece.partition("=")
                            if name.strip().lower() in (
                                "password",
                                "obfs-password",
                                "secret",
                                "token",
                            ):
                                _add_literal_secret(secrets, plugin_secret)

        if parts.path and parts.path not in ("", "/"):
            path = urllib.parse.unquote(parts.path)
            _add_literal_secret(secrets, path)
            _add_literal_secret(secrets, path.strip("/"))

    if scheme == "ss":
        _ss_secrets(link, secrets)

    _add_host_secret(secrets, host)
    return remark, secrets, host, port


def _replace_literal(text, literal):
    if not literal or _is_marker(literal):
        return text
    flags = re.IGNORECASE | re.ASCII
    escaped = re.escape(literal)
    if len(literal) < 4:
        pattern = re.compile(
            r"(?<![A-Za-z0-9_.-])" + escaped + r"(?![A-Za-z0-9_.-])", flags
        )
    else:
        pattern = re.compile(escaped, flags)

    def replace(match):
        # Never eat a whitelist marker that a secret happens to spell.
        return match.group(0) if _is_marker(match.group(0)) else "XXX"

    return pattern.sub(replace, text)


def redact_remark(remark, secrets, port=None):
    """Redact a display remark while keeping whitelist markers and separators intact."""
    if not remark:
        return remark

    text = _ANY_URI_RE.sub("XXX", remark)
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        text = _replace_literal(text, secret)

    text = _EMAIL_RE.sub("XXX", text)
    text = _UUID_RE.sub("XXX", text)
    text = _IPV4_RE.sub("XXX", text)
    text = _BRACKET_IPV6_RE.sub("XXX", text)
    text = _IPV6_RE.sub("XXX", text)
    text = _DOMAIN_RE.sub(_redact_domain, text)

    # Ports: the entry's own port anywhere, then any host:port left after redaction.
    if port:
        text = re.sub(
            r"(?<![\d.])" + re.escape(str(port)) + r"(?![\d.])", "XXX", text
        )
    text = _HOST_PORT_RE.sub(":XXX", text)
    return text


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


def _looks_like_http(value):
    return value.lower().startswith(("http://", "https://"))


def _looks_like_link(value):
    match = _SCHEME_RE.match(value)
    if not match:
        return False
    scheme = match.group(1).lower()
    return scheme not in ("http", "https")


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(
            "sanitize: cannot read input file: " + (exc.strerror or type(exc).__name__),
            file=sys.stderr,
        )
        return ""


def _lines(text):
    return [line.strip() for line in text.splitlines() if line.strip()]


def _sources_from_text(text):
    """Split text into ("url", url) and ("links", [link, ...]) sources, in order."""
    urls = []
    links = []
    for line in _lines(text):
        if line.startswith("#"):
            continue
        if _looks_like_http(line):
            urls.append(line)
        elif _looks_like_link(line):
            links.append(line)
    sources = [("url", url) for url in urls]
    if links:
        sources.append(("links", links))
    return sources


def _sources_from_file(path):
    return _sources_from_text(_read_text(path))


def _fallback_fetch(url):
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("subscription URL must be http:// or https://")
    request = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    try:
        decoded = _b64decode(data.decode("utf-8", errors="replace"))
    except Exception:
        decoded = ""
    if "://" in decoded:
        return _lines(decoded)
    return _lines(data.decode("utf-8", errors="replace"))


def _fetch_lines(url):
    """Fetch a subscription; on failure print a type-only error that cannot carry the URL."""
    try:
        if _proxy_parsing is not None:
            data, _headers = _proxy_parsing.fetch_subscription(url)
            return _proxy_parsing.decode_subscription(data)
        return _fallback_fetch(url)
    except Exception as exc:
        # type(exc).__name__ only: several urllib errors quote the URL or its userinfo.
        print(
            "sanitize: subscription fetch failed (" + type(exc).__name__ + ")",
            file=sys.stderr,
        )
        return None


def _alias(index, subs):
    if index < len(subs):
        alias = subs[index]
    elif subs:
        alias = subs[-1] + "-" + str(index + 1)
    else:
        alias = "sub-" + str(index + 1)
    # Do not let an accidental URL in --sub reach stdout.
    if "://" in alias or _ANY_URI_RE.search(alias):
        return "sub-" + str(index + 1)
    return alias


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Print a shareable redacted layout of subscriptions or share-link files. "
            "No URL, host, port, UUID, password, flow detail, or full link is printed."
        ),
        epilog=(
            "examples:\n"
            "  python3 scripts/sanitize-subscriptions.py --sub main --url-file /run/secrets/main-sub\n"
            "  python3 scripts/sanitize-subscriptions.py --sub phone --links-file ./phone-links.txt\n"
            "  cat ./links.txt | python3 scripts/sanitize-subscriptions.py --sub shared\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--sub",
        action="append",
        default=[],
        dest="subs",
        metavar="ALIAS",
        help="Subscription tag/alias, used in the classifier and the output header. "
        "Repeat it to name several sources; otherwise sub-1, sub-2, ... are used.",
    )
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        dest="urls",
        metavar="URL",
        help="Subscription URL (http/https). May be repeated.",
    )
    parser.add_argument(
        "--url-file",
        action="append",
        default=[],
        dest="url_files",
        metavar="PATH",
        help="File holding subscription URL(s), one per line. May be repeated.",
    )
    parser.add_argument(
        "--links-file",
        action="append",
        default=[],
        dest="links_files",
        metavar="PATH",
        help="File holding share-links, one per line. May be repeated.",
    )
    parser.add_argument(
        "sources",
        nargs="*",
        metavar="SOURCE",
        help="A URL, a URL file, or a share-link file (auto-detected).",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    sources = []
    for url in args.urls:
        sources.append(("url", url))
    for path in args.url_files:
        sources.extend(_sources_from_file(path))
    for path in args.links_files:
        sources.extend(_sources_from_file(path))
    for item in args.sources:
        if _looks_like_http(item):
            sources.append(("url", item))
        elif _looks_like_link(item):
            sources.append(("links", [item]))
        else:
            sources.extend(_sources_from_file(item))

    if not sources:
        if sys.stdin.isatty():
            print(
                "sanitize: no input; pass --url/--url-file/--links-file, a file, or stdin "
                "(see --help)",
                file=sys.stderr,
            )
            return 1
        sources = _sources_from_text(sys.stdin.read())

    if not sources:
        print("sanitize: no subscription URL or share-link found", file=sys.stderr)
        return 1

    print("=== SANITIZED SUBSCRIPTIONS (safe to share) ===")
    print("# URLs, hosts, ports, UUIDs, passwords, flow details, and full links are omitted.")
    print()

    produced = 0
    for index, (kind, payload) in enumerate(sources):
        alias = _alias(index, args.subs)
        if kind == "url":
            lines = _fetch_lines(payload)
            if lines is None:
                continue
        else:
            lines = payload

        entries = []
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or not _looks_like_link(line):
                continue
            remark, secrets, _host, port = parse_link(line)
            display = redact_remark(remark, secrets, port) or "(no remark)"
            # The real tag is "<sub alias>-<slugified remark>": classify before redaction.
            tag = alias + "-" + (_slugify(remark) if remark else str(len(entries)))
            entries.append((display, classify_tag(tag)))

        print("subscription: " + alias + " (" + str(len(entries)) + " entries)")
        for item_index, (display, verdict) in enumerate(entries):
            print("[" + str(item_index) + "] " + display + " => " + verdict)
        print()
        produced += 1

    if produced == 0:
        print("sanitize: nothing to print", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
