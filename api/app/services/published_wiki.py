"""Import the canonical articles served by bisq-network/documentation on GitHub Pages."""

import hashlib
import json
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from app.scripts.wiki_atomic import capture_wiki_preimage, replace_wiki_file
from app.services.wiki_metadata import classify_wiki_content, reviewed_wiki_category
from app.utils.wiki_url_generator import documentation_url
from bs4 import BeautifulSoup, NavigableString, Tag

INDEX_URL = "https://bisq.wiki/saved-wiki-links.json"


def _fetch(client: httpx.Client, url: str) -> tuple[bytes, str]:
    """Read one public document. Only the fixed index and validated article routes enter here."""
    request = client.build_request("GET", url)
    try:
        response = client.send(request, stream=True)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # A connect failure precedes the GET response. Retry this public read once.
        response = client.send(request, stream=True)
    try:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"Unexpected HTTP {response.status_code} for {url}")
        data = bytearray()
        for block in response.iter_bytes(65536):
            data.extend(block)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError(f"Documentation response too large: {url}")
        return bytes(data), response.headers["Last-Modified"]
    finally:
        response.close()


def _inventory(client: httpx.Client) -> tuple[dict[str, str], str]:
    body, published = _fetch(client, INDEX_URL)
    index = json.loads(body)
    if index["version"] != 1:
        raise ValueError("Unsupported documentation index version")
    pages = {}
    for path, page in index["pages"].items():
        if not path.startswith("/wiki/"):
            continue
        url = documentation_url(path)
        if not url or not isinstance(page["title"], str) or not page["title"].strip():
            raise ValueError(f"Invalid documentation index entry: {path}")
        pages[path] = page["title"]
    if not pages or set(pages) != {
        f"/{alias}/" for alias in index["routes"] if alias.startswith("wiki/")
    }:
        raise ValueError("Incomplete canonical documentation inventory")
    return pages, published


def _text(node: Tag, url: str) -> tuple[str, str]:
    """Return visible text for classification and text with link destinations for retrieval."""
    for tag in node.select(
        "script, style, svg, [hidden], .sl-anchor-link, .sr-only, button"
    ):
        tag.decompose()
    for image in node.select("img"):
        image.replace_with(NavigableString(str(image.get("alt") or "")))
    for heading in node.select("h1,h2,h3,h4,h5,h6"):
        heading.insert(0, "#" * int(heading.name[1]) + " ")
    for group in node.select("ol, ul"):
        number = int(str(group.get("start", "1")))
        for item in group.select(":scope > li"):
            number = int(str(item.get("value", str(number))))
            item.insert(0, f"{number}. " if group.name == "ol" else "- ")
            number += 1
    for cell in node.select("th + th, th + td, td + td, td + th"):
        cell.insert_before(" | ")
    for element in node.select(
        "p, pre, div, li, tr, br, hr, dt, dd, h1,h2,h3,h4,h5,h6"
    ):
        element.insert_before("\n")
        element.insert_after("\n")
    visible = node.get_text().strip()
    for link in node.select("a[href]"):
        href = urljoin(url, str(link["href"]))
        if (
            href.startswith(("https://", "http://"))
            and link.get_text(strip=True) != href
        ):
            link.append(f" ({href})")
    return visible, node.get_text().strip()


def _article(page: tuple[str, str], *, client: httpx.Client, published: str) -> dict:
    path, title = page
    url = documentation_url(path)
    if not url:
        raise ValueError(f"Invalid documentation route: {path}")
    html, modified = _fetch(client, url)
    if modified != published:
        raise ValueError(f"Documentation build changed during import: {url}")
    soup = BeautifulSoup(html.decode("utf-8"), "html.parser")
    canonical = soup.select_one("link[rel=canonical]")
    heading = soup.select_one("main h1")
    bodies = soup.select("main .wiki-recovered-article")
    if (
        canonical is None
        or canonical.get("href") != url
        or heading is None
        or heading.get_text(strip=True) != title
        or len(bodies) != 1
    ):
        raise ValueError(f"Documentation page does not match its index entry: {url}")
    body = bodies[0]
    visible, content = _text(body, url)
    if not content:
        raise ValueError(f"Empty documentation article: {url}")

    products = {
        tag["data-pagefind-filter"]
        for tag in soup.select('main [data-pagefind-filter^="product:"]')
    }
    mixed_products = {"product:Bisq 1", "product:Bisq 2"} <= products
    if products == {"product:Bisq 1"}:
        category = "bisq1"
    elif products == {"product:Bisq 2"}:
        category = "bisq2"
    elif mixed_products:
        category = "general"
    else:
        # Bare URLs can contain product names unrelated to the surrounding prose.
        category = classify_wiki_content(title, re.sub(r"https?://\S+", "", visible))
    record: dict[str, Any] = {
        "title": title,
        "content": content,
        "category": reviewed_wiki_category(title) or category,
        "documentation_path": path,
        "publication_modified": published,
        "published_html_sha256": hashlib.sha256(html).hexdigest(),
    }
    if mixed_products:
        record["wiki_product_scope"] = "mixed"
    notes = [
        _text(note, url)[1]
        for note in soup.select(
            "main .additional-source-notice, main .before-you-start, main .about-check"
        )
    ]
    if notes:
        record["publication_notes"] = list(dict.fromkeys(notes))

    for label in soup.select("main .source-history dt"):
        if label.get_text(strip=True) == "Revision":
            value = label.find_next_sibling("dd")
            if isinstance(value, Tag) and (link := value.select_one("a")):
                record["source_revision"] = {
                    "id": link.get_text(strip=True),
                    "label": value.get_text(" ", strip=True),
                }
    return record


def refresh_published_wiki(wiki_dir: Path) -> int:
    """Stage every article before replacing the cache shared with the retrieval index."""
    wiki_dir.mkdir(parents=True, exist_ok=True)
    destination = str(wiki_dir / "processed_wiki.jsonl")
    preimage = capture_wiki_preimage(destination)
    # Share one bounded-lifetime connection pool between the inventory and the
    # four article workers. HTTPX retains its normal system proxy/TLS settings.
    with httpx.Client(
        timeout=httpx.Timeout(30, connect=5), follow_redirects=False
    ) as client:
        pages, published = _inventory(client)
        with tempfile.NamedTemporaryFile(
            dir=wiki_dir, delete=False, mode="w", encoding="utf-8"
        ) as staged:
            try:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for record in pool.map(
                        partial(_article, client=client, published=published),
                        sorted(pages.items()),
                    ):
                        staged.write(json.dumps(record, ensure_ascii=False) + "\n")
                staged.close()
                if _inventory(client) != (pages, published):
                    raise ValueError("Documentation inventory changed during import")
                replace_wiki_file(staged.name, destination, expected_preimage=preimage)
            finally:
                Path(staged.name).unlink(missing_ok=True)
    return len(pages)
