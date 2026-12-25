import base64
import json
import re
import sys
import urllib.request
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from ddgs import DDGS

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"


def _b64_unwrap(u: str, strip: int = 0) -> str:
    """Decode a base64url-wrapped url (bing's u= param), dropping `strip` leading chars."""
    part = u[strip:]
    decoded = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8", "replace")
    return unquote(decoded)


def _brave_blob_url(blob_path: str) -> str:
    """Resolve a brave /go/v1/<blob> interstitial page to the real destination url."""
    req = urllib.request.Request(
        "https://search.brave.com" + blob_path, headers={"User-Agent": UA}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        page = resp.read().decode("utf-8", "replace")
    m = re.search(r'destination[^>]*href="([^"]+)"', page)
    return m.group(1) if m else ""


def clean_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)

    # Bing click trackers: real url is base64 in the u= param
    if parsed.netloc.endswith("bing.com") and qs.get("u"):
        try:
            if parsed.path == "/aclick":
                return _b64_unwrap(qs["u"][0])
            if parsed.path == "/ck/a":
                return _b64_unwrap(qs["u"][0], strip=2)
        except Exception:
            pass

    # Unwrap DuckDuckGo /l/?uddg=... style redirects if present
    if qs.get("uddg"):
        return unquote(qs["uddg"][0])

    # Brave /go/v1/<blob> interstitials: fetch the page, take the destination link.
    # (Without this, relative hrefs below get urljoined into fake duckduckgo.com urls.)
    if parsed.path.startswith("/go/v1/"):
        try:
            resolved = _brave_blob_url(parsed.path)
            if resolved:
                return resolved
        except Exception:
            pass

    # Last resort: turn remaining relative paths into full URLs
    if not parsed.scheme:
        return urljoin("https://duckduckgo.com", url)

    return url


query = " ".join(sys.argv[1:]).strip()
raw_results = list(DDGS().text(query, max_results=5)) if query else []

cleaned = []
for item in raw_results:
    cleaned.append({
        "title": item.get("title", ""),
        "href": clean_url(item.get("href", "")),
        "body": item.get("body", ""),
    })

print(json.dumps(cleaned))
