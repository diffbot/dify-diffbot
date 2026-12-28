"""Trim Diffbot payloads before they are returned to a model.

Knowledge Graph records can contain emails, phone numbers, and long HTML.
v1 keeps the fields an agent needs for citation and lookup, and drops the rest
even if the API included them.
"""

from __future__ import annotations

import json
from typing import Any

TEXT_LIMIT = 4000
SUMMARY_LIMIT = 6000
OUTPUT_LIMIT = 200_000  # characters of JSON rows returned to the model
EXTRA_FIELDS_LIMIT = 20_000  # characters of typed/requested fields per extracted object
PAGE_LOOKUP_LIMIT = 20_000  # characters of page text for a lone url: web search
WEB_RESULT_LIMIT = 50
ENTITY_LIMIT = 25
CRAWL_STRING_LIMIT = 500
CRAWL_ROW_LIMIT = 50_000
PAGE_TEXT_KEYS = frozenset({"text", "content", "markdown"})
# Extract object keys the record already represents, or drops on purpose.
EXTRACT_CORE_KEYS = frozenset(
    {"type", "title", "author", "date", "siteName", "pageUrl", "text", "content", "markdown", "html"}
)


def clip(value: object, limit: int = TEXT_LIMIT) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _place(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    place: dict[str, str] = {}
    for level in ("city", "region", "country"):
        nested = value.get(level)
        name = nested.get("name") if isinstance(nested, dict) else None
        if isinstance(name, str) and name:
            place[level] = name
    return place


def _entity_id(entity: dict[str, Any]) -> str | None:
    raw = entity.get("id") or entity.get("diffbotUri") or ""
    if not isinstance(raw, str) or not raw:
        return None
    return raw.rstrip("/").rsplit("/", 1)[-1] or None


def trim_organization(entity: dict[str, Any]) -> dict[str, Any]:
    categories = []
    for category in entity.get("categories") or []:
        if isinstance(category, dict) and category.get("name"):
            categories.append(
                {"name": category.get("name"), "isPrimary": bool(category.get("isPrimary"))}
            )
        if len(categories) >= 5:
            break
    revenue = entity.get("revenue") if isinstance(entity.get("revenue"), dict) else {}
    record: dict[str, Any] = {
        "name": entity.get("name"),
        "homepageUri": entity.get("homepageUri"),
        "summary": clip(entity.get("summary") or entity.get("descriptors") or "", 500),
        "nbEmployees": entity.get("nbEmployees"),
        "revenue": revenue.get("value") if isinstance(revenue, dict) else None,
        "revenueCurrency": revenue.get("currency") if isinstance(revenue, dict) else None,
        "isPublic": entity.get("isPublic"),
        "location": _place(entity.get("location")),
        "categories": categories,
        "id": _entity_id(entity),
        "diffbotUri": entity.get("diffbotUri"),
    }
    return {key: value for key, value in record.items() if value not in (None, "", [], {})}


def trim_person(entity: dict[str, Any]) -> dict[str, Any]:
    employments = []
    for job in entity.get("employments") or []:
        if not isinstance(job, dict):
            continue
        employer = job.get("employer") if isinstance(job.get("employer"), dict) else {}
        employments.append(
            {
                "title": job.get("title"),
                "employer": employer.get("name"),
                "isCurrent": job.get("isCurrent"),
            }
        )
        if len(employments) >= 3:
            break
    record: dict[str, Any] = {
        "name": entity.get("name"),
        "summary": clip(entity.get("summary") or entity.get("description") or "", 500),
        "employments": employments,
        "location": _place(entity.get("location")),
        "linkedInUri": entity.get("linkedInUri"),
        "id": _entity_id(entity),
        "diffbotUri": entity.get("diffbotUri"),
    }
    return {key: value for key, value in record.items() if value not in (None, "", [], {})}


def trim_article(entity: dict[str, Any], *, include_text: bool) -> dict[str, Any]:
    date = entity.get("date")
    if isinstance(date, dict):
        date = date.get("str") or date.get("timestamp")
    record: dict[str, Any] = {
        "title": entity.get("title"),
        "date": date,
        "siteName": entity.get("siteName"),
        "author": entity.get("author"),
        "language": entity.get("language"),
        "sentiment": entity.get("sentiment"),
        "pageUrl": entity.get("pageUrl") or entity.get("resolvedPageUrl"),
        "summary": clip(entity.get("summary") or "", 800),
        "id": _entity_id(entity),
    }
    if include_text:
        record["text"] = clip(entity.get("text") or "", TEXT_LIMIT)
    return {key: value for key, value in record.items() if value not in (None, "", [], {})}


def trim_kg(data: dict[str, Any], kind: str, *, include_text: bool = False, limit: int = 20) -> dict[str, Any]:
    rows = []
    for item in (data.get("data") or [])[:limit]:
        entity = item.get("entity") if isinstance(item, dict) and "entity" in item else item
        if not isinstance(entity, dict):
            continue
        if kind == "organization":
            rows.append(trim_organization(entity))
        elif kind == "person":
            rows.append(trim_person(entity))
        else:
            rows.append(trim_article(entity, include_text=include_text))
    return {
        "dql": data.get("dql"),
        "hits": data.get("hits"),
        "returned": len(rows),
        "results": rows,
    }


def trim_extract(data: dict[str, Any]) -> dict[str, Any]:
    objects = data.get("objects")
    trimmed = []
    if isinstance(objects, list):
        for obj in objects[:5]:
            if not isinstance(obj, dict):
                continue
            # mode=llm (the Markdown format) and Analyze put the body in "content".
            # There is no "html" fallback: page markup is never returned.
            text = str(obj.get("content") or obj.get("markdown") or obj.get("text") or "")
            record = {
                "type": obj.get("type"),
                "title": clip(obj.get("title") or "", 300),
                "author": obj.get("author"),
                "date": obj.get("date"),
                "siteName": obj.get("siteName"),
                "pageUrl": obj.get("pageUrl") or obj.get("resolvedPageUrl") or obj.get("url"),
                "text": clip(text, TEXT_LIMIT),
            }
            record = {key: value for key, value in record.items() if value not in (None, "")}
            record["truncated"] = len(text) > TEXT_LIMIT
            # Typed fields (offerPrice, items, ...) and whatever the caller asked for.
            extras = scrub_private(
                {
                    key: value
                    for key, value in obj.items()
                    if key not in EXTRACT_CORE_KEYS and value not in (None, "", [], {})
                }
            )
            kept, omitted = fit_fields(extras, EXTRA_FIELDS_LIMIT)
            record.update({key: value for key, value in kept.items() if key not in record})
            if omitted:
                record["omitted_fields"] = omitted
            trimmed.append(record)
    payload: dict[str, Any] = {"objects": trimmed}
    if data.get("humanLanguage"):
        payload["humanLanguage"] = data.get("humanLanguage")
    if not trimmed:
        # Key names only: an unexpected response can hold secrets in its values.
        payload["note"] = "Diffbot returned no extracted objects."
        payload["response_keys"] = [clip(str(key), 100) for key in list(data)[:50]]
    return payload


def trim_web_search(data: dict[str, Any], *, content_limit: int = TEXT_LIMIT) -> dict[str, Any]:
    items = data.get("search_results") or []
    results = []
    for item in items[:WEB_RESULT_LIMIT]:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "")
        results.append(
            {
                "score": item.get("score"),
                "title": item.get("title"),
                "pageUrl": item.get("pageUrl"),
                "date": item.get("date"),
                "content": clip(content, content_limit),
                "truncated": len(content) > content_limit,
            }
        )
    results, cut = fit_rows(results, OUTPUT_LIMIT)
    return {
        "query": data.get("query"),
        "timeMs": data.get("timeMs"),
        "results": results,
        "truncated": cut or len(items) > WEB_RESULT_LIMIT,
    }


def _clip_strings(value: Any, key: str = "") -> tuple[Any, bool]:
    """Clip every string at any depth; page text gets the larger limit."""
    if isinstance(value, str):
        limit = TEXT_LIMIT if key.lower() in PAGE_TEXT_KEYS else CRAWL_STRING_LIMIT
        return clip(value, limit), len(value) > limit
    if isinstance(value, dict):
        pairs = {name: _clip_strings(item, str(name)) for name, item in value.items()}
        return {name: item for name, (item, _) in pairs.items()}, any(cut for _, cut in pairs.values())
    if isinstance(value, list):
        items = [_clip_strings(item, key) for item in value]
        return [item for item, _ in items], any(cut for _, cut in items)
    return value, False


def trim_crawl_rows(rows: list[Any]) -> tuple[list[Any], bool]:
    """Scrub and size-limit crawl output. Returns the rows and whether anything was cut."""
    trimmed = []
    truncated = False
    for row in rows:
        row, cut = _clip_strings(scrub_private(row))
        truncated = truncated or cut
        # One oversized page must not crowd out every other row.
        if isinstance(row, dict) and len(json.dumps(row, default=str)) > CRAWL_ROW_LIMIT:
            row, omitted = fit_fields(row, CRAWL_ROW_LIMIT)
            row["omitted_fields"] = omitted
            truncated = True
        trimmed.append(row)
    kept, dropped = fit_rows(trimmed, OUTPUT_LIMIT)
    return kept, truncated or dropped


def trim_resolved_entities(data: dict[str, Any]) -> dict[str, Any]:
    found = data.get("entities") or []
    entities = []
    for entity in found[:ENTITY_LIMIT]:
        if not isinstance(entity, dict):
            continue
        types = []
        for type_info in entity.get("allTypes") or []:
            if isinstance(type_info, dict) and type_info.get("name"):
                types.append(type_info["name"])
        uri = entity.get("id") or entity.get("diffbotUri") or ""
        entity_id = uri.rstrip("/").rsplit("/", 1)[-1] if isinstance(uri, str) and uri else None
        entities.append(
            {
                "name": entity.get("name"),
                "types": types,
                "confidence": entity.get("confidence"),
                "salience": entity.get("salience"),
                "sentiment": entity.get("sentiment"),
                "id": entity_id,
                "mentions": len(entity.get("mentions") or []),
            }
        )
    ids = [entity["id"] for entity in entities if entity.get("id")]
    dql_filter = None
    if ids:
        quoted = ",".join(f'"{entity_id}"' for entity_id in ids)
        dql_filter = f"id:or({quoted})"
    return {
        "sentiment": data.get("sentiment"),
        "entities": entities,
        "dql_filter": dql_filter,
        "truncated": len(found) > ENTITY_LIMIT,
    }


def summarize_lines(title: str, lines: list[str]) -> str:
    body = "\n".join(lines) if lines else "No matching records."
    return clip(f"{title}\n{body}", SUMMARY_LIMIT)


# Keys dropped from raw Knowledge Graph and NLP output (case-insensitive). These are the
# contact fields the PRIVACY.md promise covers, plus the full-page HTML the trimmed tools drop.
PRIVATE_KEYS = frozenset(
    {
        "emails",
        "email",
        "emailaddress",
        "emailaddresses",
        "phonenumbers",
        "phonenumber",
        "phones",
        "phone",
        "html",
    }
)


def scrub_private(value: Any) -> Any:
    """Return ``value`` with every private key removed at any depth (dicts and lists)."""
    if isinstance(value, dict):
        return {
            key: scrub_private(item)
            for key, item in value.items()
            if not (isinstance(key, str) and key.lower() in PRIVATE_KEYS)
        }
    if isinstance(value, list):
        return [scrub_private(item) for item in value]
    return value


def fit_rows(rows: list[Any], limit: int) -> tuple[list[Any], bool]:
    """Keep leading ``rows`` while their JSON size stays within ``limit`` characters.

    Returns the kept rows and whether any were dropped.
    """
    kept: list[Any] = []
    used = 0
    for row in rows:
        used += len(json.dumps(row, default=str)) + 2  # the list separator
        if used > limit:
            return kept, True
        kept.append(row)
    return kept, False


def fit_fields(fields: dict[str, Any], limit: int) -> tuple[dict[str, Any], list[str]]:
    """Keep the ``fields`` that fit within ``limit`` characters of JSON.

    An oversized field is skipped, so smaller later ones are still kept. Returns the
    kept fields and the names of those left out.
    """
    kept: dict[str, Any] = {}
    omitted: list[str] = []
    used = 0
    for key, value in fields.items():
        size = len(json.dumps({key: value}, default=str))
        if used + size > limit:
            omitted.append(key)
            continue
        used += size
        kept[key] = value
    return kept, omitted
