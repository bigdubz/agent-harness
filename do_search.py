import json
import sys
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from ddgs import DDGS


def clean_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""

    parsed = urlparse(url)
    # Unwrap DuckDuckGo /l/?uddg=... style redirects if present
    qs = parse_qs(parsed.query)
    if "uddg" in qs and qs["uddg"]:
        return unquote(qs["uddg"][0])

    # Turn relative paths into full DuckDuckGo URLs if needed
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
