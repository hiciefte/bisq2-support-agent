"""Exercise the weekly import, publication failure handling and retrieval metadata."""

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from app.scripts import update_wiki
from app.services import published_wiki
from app.services.wiki_provenance import wiki_context_notice
from app.services.wiki_service import WikiService

ROUTE = "/wiki/sepa-p551/"
URL = "https://bisq.wiki" + ROUTE
BUILD = "Fri, 20 Nov 2026 12:33:41 GMT"
HTML = f"""<link rel="canonical" href="{URL}"><main><h1>SEPA</h1>
<nav>Other articles</nav><span hidden data-pagefind-filter="product:Bisq 1"></span>
<section class="about-check"><p>Needs maintainer review</p><p>Check first.</p></section>
<div class="wiki-recovered-article"><h2>Limits</h2><p>Do <em>not</em> skip this.</p>
<ol start="3"><li>Open settings.</li><li>Check the <a href="../wallet/">wallet</a>.</li></ol>
<table><tr><td>Method</td><td>Limit</td></tr></table>
<pre>  keep = 2\n\n  next()</pre><span class="sl-anchor-link">Section titled Limits</span></div>
<section class="source-history"><dl><dt>Revision</dt><dd><a>34</a> · 7 Nov 2026</dd></dl></section>
</main>"""


def inventory(paths):
    pages = {path: {"title": "SEPA"} for path in paths}
    pages["/categories/teams/"] = {"title": "Teams category"}
    return json.dumps(
        {
            "version": 1,
            "pages": pages,
            "routes": {**{path.strip("/"): 0 for path in paths}, "Sepa": 1},
        }
    ).encode()


@pytest.mark.asyncio
async def test_scheduled_import_reaches_wiki_loader(tmp_path, monkeypatch):
    settings = SimpleNamespace(WIKI_DIR_PATH=str(tmp_path / "wiki"))
    responses = {published_wiki.INDEX_URL: inventory([ROUTE]), URL: HTML.encode()}
    reads = []

    def fetch(client, url):
        reads.append(url)
        modified = (
            BUILD
            if url == published_wiki.INDEX_URL
            else "Mon, 30 Nov 2026 11:04:37 GMT"
        )
        return responses[url], modified

    monkeypatch.setattr(published_wiki, "_fetch", fetch)
    monkeypatch.setattr(update_wiki, "get_settings", lambda: settings)
    assert await update_wiki.main() == {"pages_processed": 1}
    (doc,) = WikiService(settings).load_wiki_data()
    assert doc.metadata["url"] == URL
    assert doc.metadata["protocol"] == "multisig_v1"
    assert reads == [published_wiki.INDEX_URL, URL, URL, published_wiki.INDEX_URL]
    assert doc.metadata["publication_modified"] == BUILD
    assert (
        doc.metadata["published_html_sha256"]
        == hashlib.sha256(HTML.encode()).hexdigest()
    )
    assert doc.metadata["source_revision"]["id"] == "34"
    assert "Needs maintainer review" in wiki_context_notice(doc.metadata)
    assert "Needs maintainer review" not in doc.page_content
    assert "## Limits" in doc.page_content
    assert "Do not skip this." in doc.page_content
    assert "3. Open settings." in doc.page_content
    assert "4. Check the wallet (https://bisq.wiki/wiki/wallet/)." in doc.page_content
    assert "Method | Limit" in doc.page_content
    assert "  keep = 2\n\n  next()" in doc.page_content
    assert "Section titled" not in doc.page_content
    assert "Other articles" not in doc.page_content


@pytest.mark.parametrize(
    "problem",
    [
        "empty",
        "route",
        "fetch",
        "changed_body",
        "canonical",
        "title",
        "body",
        "inventory",
        "inventory_metadata",
        "second_fetch",
    ],
)
def test_failed_import_preserves_cache(tmp_path, monkeypatch, problem):
    target = tmp_path / "processed_wiki.jsonl"
    target.write_bytes(b"existing snapshot\n")
    calls = 0
    article_calls = 0

    def fetch(client, url):
        nonlocal calls, article_calls
        if url == published_wiki.INDEX_URL:
            calls += 1
            if problem == "empty":
                return inventory([]), BUILD
            if problem == "route":
                return inventory(["/wiki/../review/"]), BUILD
            if problem == "inventory" and calls > 1:
                return inventory([ROUTE, "/wiki/new/"]), BUILD
            if problem == "inventory_metadata" and calls > 1:
                index = json.loads(inventory([ROUTE]))
                index["pages"][ROUTE]["sections"] = {"limits": "New section"}
                return json.dumps(index).encode(), BUILD
            return inventory([ROUTE]), BUILD
        assert url == URL
        article_calls += 1
        if problem == "fetch" or (problem == "second_fetch" and article_calls == 2):
            raise OSError("article unavailable")
        html = HTML
        if problem == "canonical":
            html = html.replace(URL, "https://bisq.wiki/old/")
        if problem == "title":
            html = html.replace("<h1>SEPA", "<h1>Different")
        if problem == "body":
            html = html.replace("wiki-recovered-article", "navigation")
        if problem == "changed_body" and article_calls == 2:
            html = html.replace("Open settings.", "Open another menu.")
        return html.encode(), BUILD

    monkeypatch.setattr(published_wiki, "_fetch", fetch)
    with pytest.raises((ValueError, OSError)):
        published_wiki.refresh_published_wiki(tmp_path)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"existing snapshot\n"


def test_revalidation_503_exhaustion_keeps_complete_cache(tmp_path, monkeypatch):
    target = tmp_path / "processed_wiki.jsonl"
    target.write_bytes(b"previous complete snapshot\n")
    article_reads = 0

    def serve(request):
        nonlocal article_reads
        if str(request.url) == published_wiki.INDEX_URL:
            return httpx.Response(200, content=inventory([ROUTE]))
        assert str(request.url) == URL
        article_reads += 1
        if article_reads == 1:
            return httpx.Response(200, content=HTML.encode())
        return httpx.Response(503, headers={"Retry-After": "0"})

    real_client = httpx.Client

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(serve), **kwargs)

    monkeypatch.setattr(published_wiki.httpx, "Client", client)
    with pytest.raises(httpx.HTTPStatusError):
        published_wiki.refresh_published_wiki(tmp_path)
    assert article_reads == 3
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"previous complete snapshot\n"
