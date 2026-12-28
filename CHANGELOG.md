# Changelog

## [0.3.0] - 2026-12-24

Hardening release. Still pins `diffbot==3.4.1`.

### Changed

- **Crawl delete is off by default.** The Crawl jobs tool has a new builder-only setting, **Allow delete**. Existing workflows that delete crawl jobs must turn it on.
- Extract returns typed and requested fields (for example `offerPrice`, `items`, `links`) with email, phone and html fields removed, up to 20,000 characters of JSON per object. Fields left out are listed in `omitted_fields`, and each object has a `truncated` flag for its body.
- Extract no longer falls back to raw `html` for the body. A response with no objects returns a note and its top-level key names instead of `raw_preview`.
- `custom_api` rejects the built-in names `crawl`, `bulk`, `custom`, `account` and `search`.
- Crawl results are scrubbed of email, phone and html fields and limited to 200,000 characters. Page text is clipped at 4,000 characters, other strings at 500, and `truncated` is set.
- Start crawl `api_url` must be https on `diffbot.com`, with a `/v3/` path and no `token` parameter. Generated job names are now `dify-<timestamp>-<4 hex>`, and creating a crawl is never retried.
- Crawl job names are ASCII only, checked by both crawl tools.
- URLs containing spaces or control characters are rejected, as are shorthand, integer, octal and hex IP addresses of non-public hosts, and shared address space.
- Longer request timeouts allow fewer retries, so that a call stays under the plugin's 300 second limit (raised from 120).
- Memory limit raised from 64 MB to 256 MB.

### Fixed

- The default Markdown extract dropped the page body.
- Web search returned at most 20 results when up to 50 were requested. Its total output is now capped, and a lone `url:` query returns up to 20,000 characters of the page.
- Crawl delete and list reported success on an API error body.
- `nan` was accepted as a number.
- A missing hit count or an empty Ask answer looked like a real result. Both are now errors.
- NLP and Resolve entities set `truncated` when entities are cut. Ask JSON output over 60,000 characters is an error. DQL JSON caps every top-level key, not only `data`.
- Malformed URLs, over-long queries and unexpected response shapes now give plugin error messages instead of Python errors.
- `httpx` INFO logs showed the token in request URLs. A filter on the `httpx` logger now writes `token=REDACTED`.

### Tests and CI

- Offline regression tests in `tests/test_hardening.py`, including a check that Dify can load all 13 tools.
- Seven live smoke tests (`tests/test_live.py`), run by `.github/workflows/live-tests.yml` on pushes to `main`, on the 1st and 15th, and by hand. Never on pull requests.

## [0.2.0] - 2026-11-27

Pins `diffbot==3.4.1` (exact).

### Added

- `kg_query`: raw DQL with count-only, `size` 0 to 100, offset, and the SDK's named options (`type`, `col`, `filter`, `filter_exclude`, `exportspec`, `exportseparator`, `jsonmode`, `non_canonical_facts`, `no_dedup_articles`, `cluster`, `format`). JSON and jsonl are scrubbed of `emails`, `phoneNumbers`, and `html` and capped at 200,000 characters (`truncated` flag). csv, xls and xlsx come back as files and are not scrubbed.
- `kg_ontology`: types, composites, enums, taxonomies, fields, taxonomy values, enum values, name search, and a raw ontology file. One in-memory copy per ontology URL, 24 hour TTL, stale copy served on a failed refresh, five minute back-off.
- `ask`: Diffbot's LLM with text (streamed), JSON, or JSON-schema output.
- `nlp`: single-document NLP with selectable fields, language, format, document type, and summary length.
- `account_usage`: plan, status and daily usage only. Never the token, child tokens, or email.
- Advanced credential fields `api_base`, `kg_base`, `llm_base`, `nlp_base`. https on `diffbot.com` hosts only.
- `search_web`: up to five queries.
- `search_organizations`, `search_people`, `search_news`: `count_only`. The organization `industry` is matched against the `OrganizationCategory` taxonomy, with suggestions on a miss.
- `extract`: the `job` page type and an optional Custom API name.
- `crawl_start`: `url_crawl_regex`, `url_process_regex`, `page_process_pattern`, per-subdomain limits, `notify_webhook`, `notify_email`, and multi-line `custom_headers`.

### Changed

- Crawl robots.txt, proxy and canonical settings are now three-way selects (`obey_robots_mode`, `use_proxies_mode`, `use_canonical_mode`): Diffbot default (parameter omitted), on, off (`0`). On SDK 3.4.1 an explicit `False` is sent as `0`, so the old boolean fields, which Dify saves as `false`, would have made existing nodes ignore robots.txt. The old field names are no longer read.
- Plugin version 0.2.0 (`manifest.yaml` and `pyproject.toml`). The memory limit stays at 64 MB.
- Marketplace validator results in SUBMISSION.md are for the 3.4.0 / 0.1.0 package and are stale until rerun on 0.2.0.

## Earlier, still plugin 0.1.0

- Removed the `client.request()` fallbacks in `diffbot/tools/sdk.py` for `verify_token`, `crawl_download`, and extract options, and the local response TypedDicts in `tools/sdk_types.py`. `diffbot==3.4.0` has all of them natively. No behavior change.
- Reran the marketplace validator on the rebuilt package; results are in SUBMISSION.md.

## [0.1.0] - 2026-11-17

Plugin version stays 0.1.0. It is not on the Dify Marketplace.

### Changed

- Pin `diffbot==3.4.0` in `diffbot/requirements.txt` and `diffbot/pyproject.toml`.
- Remove the editable `/workspace/diffbot-python` path from `requirements-dev.txt`.
- CI installs the pin from PyPI and runs the SDK-dependent tests (the skip in `tests/conftest.py` is gone).

This repo does not publish to npm or PyPI. Shipping is a Dify Marketplace pull request, which is separate from merging this branch. The feature-detect fallbacks in `diffbot/tools/sdk.py` were removed afterwards (see below).
