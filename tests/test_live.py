"""Live smoke tests against the real Diffbot API: seven calls, one per test.

Deselected by default (pytest.ini). Run with ``DIFFBOT_API_TOKEN=... pytest -m live``.
"""

import os
import re

import pytest

from tools.ask import AskTool
from tools.extract import ExtractTool
from tools.kg_query import KgQueryTool
from tools.search_organizations import SearchOrganizationsTool
from tools.search_people import SearchPeopleTool
from tools.search_web import SearchWebTool

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def credentials():
    token = os.environ.get("DIFFBOT_API_TOKEN", "").strip()
    if not token:
        pytest.fail("DIFFBOT_API_TOKEN is not set.", pytrace=False)
    return {"diffbot_token": token, "request_timeout": "60"}


def _run(tool, credentials, parameters):
    messages = list(tool.from_credentials(credentials).invoke(parameters))
    return [m for m in messages if m.type.value == "json"][-1].message.json_object


def test_extract_with_default_settings_returns_the_body(credentials):
    payload = _run(ExtractTool, credentials, {"url": "https://en.wikipedia.org/wiki/Knowledge_graph"})
    assert len(payload["objects"][0]["text"]) >= 200


def test_extract_article_as_json(credentials):
    payload = _run(
        ExtractTool,
        credentials,
        {"url": "https://en.wikipedia.org/wiki/Web_crawler", "page_type": "article", "format": "json"},
    )
    assert payload["objects"][0]["type"] == "article"
    assert payload["objects"][0]["text"].strip()


def test_web_search(credentials):
    payload = _run(SearchWebTool, credentials, {"query": "Diffbot Knowledge Graph", "num_results": 3})
    assert any(row.get("pageUrl") and row.get("content") for row in payload["results"])


def test_search_organizations_by_homepage(credentials):
    payload = _run(SearchOrganizationsTool, credentials, {"homepage": "diffbot.com"})
    assert any(row.get("name") for row in payload["results"])


def test_search_people_by_employer_and_title(credentials):
    payload = _run(SearchPeopleTool, credentials, {"employer": "Microsoft", "title": "Software Engineer"})
    assert any(row.get("name") for row in payload["results"])


def test_ask(credentials):
    payload = _run(AskTool, credentials, {"question": "What is the capital of France?", "stream": False})
    assert re.sub(r"<think>.*?</think>", "", payload["answer"], flags=re.DOTALL).strip()


def test_dql_count(credentials):
    payload = _run(KgQueryTool, credentials, {"query": 'type:Organization name:"Diffbot"', "count_only": True})
    assert isinstance(payload["hits"], int)
    assert payload["hits"] > 0
