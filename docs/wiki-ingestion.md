# Wiki ingestion and recovery checks

## Scheduled documentation import

The weekly job imports the site published by
[bisq-network/documentation](https://github.com/bisq-network/documentation).
It reads canonical article routes from the [published index](https://bisq.wiki/saved-wiki-links.json)
and imports each rendered article, including accepted edits and restored template
content. Links use the published route, including separate addresses for
similarly named pages. Legacy cache entries retain title-based citations.

Every article must match its indexed title and canonical URL. After staging all
articles, the job reads each article again and compares its full HTML digest.
It also compares the full inventory digest from the start and end of the import.
The job replaces the cache atomically only after both checks pass. A failed
download, parsing error or digest mismatch preserves the previous cache. Each
public GET can retry once on a connection failure or an HTTP 502, 503 or 504.
For these HTTP errors the job waits one second by default and honors a valid
Retry-After of up to five seconds. A longer requested wait ends the import.

After a successful import, the scheduler requests the live RAG rebuild. If that
rebuild fails, the endpoint reports failure and the newly published cache
remains available for retry.

The API records the weekly job as successful after the live index rebuild
completes. A failed rebuild records a failure and preserves the timestamp of
the last successful job. Wiki alerts and dashboard panels read the API job
series. The standalone cache import reports the number of articles it loaded.

Each record includes the canonical route, published HTML digest, inventory
Last-Modified header and original revision label when available. Published
historical warnings and migration checks accompany retrieved chunks as separate
context.
Product filters use reviewed exceptions, then published product labels. Pages
without product labels use the existing content classifier.

To verify the current corpus without rebuilding an index, run from the API
directory in the application Python environment.

    python - <<'PYTHON'
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from app.services.published_wiki import refresh_published_wiki
    from app.services.wiki_service import WikiService

    with TemporaryDirectory() as directory:
        count = refresh_published_wiki(Path(directory))
        docs = WikiService().load_wiki_data(directory)
        assert len(docs) == count and all(doc.metadata["url"] for doc in docs)
        print(f"Loaded {count} published wiki articles")
    PYTHON

## Historical MediaWiki exports

The following tools process saved MediaWiki data for recovery and comparison.
The downloader captures one revision of main-namespace pages, including
redirects, and template definitions (namespace 10). It does not capture upload
binaries, other namespaces, or full revision history. Content and revision
metadata are read in the same request. A failed page fetch, an export with no
articles, or invalid XML leaves the previous snapshot untouched.

The processor parses wikitext instead of deleting template syntax with a regular
expression. Warning and note prose is retained. Simple definitions present in
the export can expand, including parameter defaults and nested calls. Missing
or unsupported expansions remain explicit in the text and are recorded in each
article's optional `source_gaps` field. Parser functions, dynamic template
names, `onlyinclude` selection and other unsupported constructs are not guessed.
`noinclude` documentation is excluded from template expansion, while
`includeonly` content is hidden on directly rendered articles. Expansion,
fallback traversal and output have independent budgets. A deeply nested
fallback retains an exact source copy; exceeding the overall rendering budget
fails processing rather than publishing a partial article. Nested gap records
can reference a retained outer invocation by digest instead of duplicating it.
Literal code remains literal. Pure redirects and template definitions do not
become standalone retrieval articles. A redirect with substantive trailing prose retains that prose and its
`redirect_target` metadata. Full-history exports, including repeated WikiTeam
page chunks, are coalesced by page identity; the newest revision is selected by
UTC timestamp and numeric revision ID. Conflicting identities or revisions and
unavailable latest content fail rather than falling back silently.

A `presentation_wrapper_only` gap means a warning/note's prose was recovered,
but its original presentation-template definition was absent. Other gaps can
represent unavailable substantive content, such as a transcluded limit or
wallet explanation. Gap counts must not be described as counts of missing
articles. Captured values and recovered warnings remain historical evidence;
preservation does not establish that advice is current.

## Reprocess a saved export offline

From `api/`, use the existing application environment and an output directory
separate from runtime data:

```sh
python -m app.scripts.process_wiki_dump \
  --input-file /path/to/saved/bisq2_dump.xml \
  --output-file /path/to/audit/processed_wiki.jsonl
```

The output directory must already exist. Processing errors, conflicting page identities
or revisions, and an empty result do not replace an existing JSONL file. A successful
result is published by atomic replacement. Existing owner, group, mode and
access ACL are preserved and verified before replacement; failures leave the
old file intact. This supports Linux extended attributes/ACLs and macOS extended
ACLs, and fails closed for existing-file replacement on unsupported platforms.
New public-wiki outputs use mode `0644`. Inspect title coverage and
`source_gaps`, and verify warning/note content against the raw source before
promoting a regenerated corpus. Retain the preceding snapshot and separately
record any older processed-only articles absent from the raw export; these do
not have the same provenance as original wikitext.

The runtime loader passes article content through unchanged and retains optional
`source_revision`, `source_gaps` and `redirect_target` metadata. Retrieved chunks
carry separate source context: an article revision date is not a currentness
check, and an old seed without dates remains explicitly undated. Packaged,
release-pinned notices in `api/app/services/wiki_source_notices.json` match exact
wiki titles only, never FAQ records. They accompany normal retrieval context
and staff evidence snapshots without replacing original text. Only the stated
claims and releases were checked; the historical corpus is not certified current.

Regenerating a
file in an audit directory does not change the running service or its Qdrant
index. Deploying these code changes alone also does not regenerate an existing
wiki cache or replace the bundled bootstrap seed. Runtime corpus promotion,
source-metadata verification, and the documented index rebuild remain separate
operator steps; do not reset the vector store as part of this audit.

## Verification

Focused regression tests cover warning and note content, nested/unknown
calls, unavailable definitions, literal code, template expansion limits,
atomic publication, redirects, and loading regenerated text through
`WikiService`. Run these with the normal API test environment:

```sh
pytest tests/scripts/test_download_wiki.py \
  tests/scripts/test_wiki_dump_preservation.py \
  tests/scripts/test_wiki_atomic.py \
  tests/scripts/test_update_wiki.py \
  tests/rag/test_wiki_provenance.py \
  tests/services/test_wiki_protocol_metadata.py
```

The atomic tests include actual separate group and named-user ACL readers for
both writers when run as root inside an isolated Linux test container. Those
cases skip on unprivileged/macOS hosts; the native macOS ACL case runs on macOS.
