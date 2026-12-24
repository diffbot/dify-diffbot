"""Regression tests for the hardening pass. All HTTP is served by httpx.MockTransport."""

import json
import logging
import pathlib
import re
import tomllib

import httpx
import pytest
import yaml

from tools import sdk
from tools.ask import MAX_ANSWER, AskTool
from tools.client import DiffbotError, validate_public_http_url
from tools.crawl_jobs import CrawlJobsTool
from tools.crawl_start import CrawlStartTool
from tools.extract import ExtractTool
from tools.kg_query import KgQueryTool
from tools.nlp import NlpTool
from tools.resolve_entities import ResolveEntitiesTool
from tools.search_news import SearchNewsTool
from tools.search_organizations import SearchOrganizationsTool
from tools.search_people import SearchPeopleTool
from tools.search_web import SearchWebTool
from tools.shape import OUTPUT_LIMIT

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN = "a" * 32
CREDS = {"diffbot_token": TOKEN}


@pytest.fixture
def serve(monkeypatch):
    """Install ``handler(request) -> httpx.Response``; returns the list of seen requests."""
    seen: list[httpx.Request] = []

    def install(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)

        monkeypatch.setattr("tools.sdk.httpx.HTTPTransport", lambda **_: httpx.MockTransport(wrapped))
        return seen

    return install


def _reply(body, status=200):
    # content= rather than json= so that a JSON null body can be served.
    return lambda request: httpx.Response(status, content=json.dumps(body).encode())


def _run(tool, parameters, credentials=CREDS):
    return list(tool.from_credentials(credentials).invoke(parameters))


def _json(messages):
    return [m for m in messages if m.type.value == "json"][-1].message.json_object


def _text(messages):
    return "".join(m.message.text for m in messages if m.type.value == "text")


def _extract(**parameters):
    return _run(ExtractTool, {"url": "https://example.org/page", **parameters})


# ------------------------------------------------------------ 1-2: extract output


@pytest.mark.parametrize("output_format", ["markdown", "json"])
def test_extract_keeps_a_body_that_is_only_in_content(serve, output_format):
    serve(_reply({"objects": [{"type": "article", "title": "T", "content": "The page body."}]}))
    messages = _extract(format=output_format)
    assert _json(messages)["objects"][0]["text"] == "The page body."
    assert _json(messages)["objects"][0]["truncated"] is False
    assert "The page body." in _text(messages)


def test_extract_never_returns_html_as_text(serve):
    serve(_reply({"objects": [{"type": "article", "title": "T", "html": "<p>markup</p>"}]}))
    obj = _json(_extract())["objects"][0]
    assert not obj.get("text")
    assert "<p>" not in json.dumps(obj)


def test_extract_returns_typed_and_requested_fields(serve):
    product = {
        "type": "product",
        "offerPrice": "$5",
        "brand": "Acme",
        "specs": {"weight": "1kg", "phone": "555-0100"},
        "emails": ["a@example.org"],
        "html": "<p>x</p>",
        "allImages": ["x" * 30_000],
        "links": ["https://example.org/next"],
    }
    listing = {"type": "list", "items": [{"title": "one", "email": "b@example.org"}]}
    serve(_reply({"objects": [product, listing]}))
    first, second = _json(_extract(fields="links"))["objects"]
    assert first["offerPrice"] == "$5"
    assert first["brand"] == "Acme"
    assert first["specs"] == {"weight": "1kg"}
    assert first["links"] == ["https://example.org/next"]
    assert "emails" not in first and "html" not in first
    assert first["omitted_fields"] == ["allImages"]
    assert second["items"] == [{"title": "one"}]


# ------------------------------------------------------------ 3: web search


def _results(count, content="c"):
    return {"search_results": [{"title": str(i), "pageUrl": f"https://e.org/{i}", "content": content} for i in range(count)]}


def test_web_search_returns_all_50_results(serve):
    serve(_reply(_results(50)))
    payload = _json(_run(SearchWebTool, {"query": "x", "num_results": 50}))
    assert len(payload["results"]) == 50
    assert payload["truncated"] is False


def test_web_search_total_output_is_capped(serve):
    serve(_reply(_results(50, "y" * 9000)))
    payload = _json(_run(SearchWebTool, {"query": "x", "num_results": 50}))
    assert payload["truncated"] is True
    assert len(json.dumps(payload["results"])) <= OUTPUT_LIMIT
    assert payload["results"][0]["truncated"] is True


def test_web_search_page_lookup_keeps_more_of_the_page(serve):
    serve(_reply(_results(1, "z" * 25_000)))
    row = _json(_run(SearchWebTool, {"query": "url:https://example.org/a"}))["results"][0]
    assert len(row["content"]) == 20_000 and row["truncated"] is True
    row = _json(_run(SearchWebTool, {"query": "example"}))["results"][0]
    assert len(row["content"]) == 4_000


# ------------------------------------------------------------ 4: crawl errors


@pytest.mark.parametrize("action", ["delete", "list"])
def test_crawl_error_bodies_are_errors(serve, action):
    serve(_reply({"errorCode": 500, "error": f"no such job, token {TOKEN}"}))
    with pytest.raises(DiffbotError, match="no such job") as caught:
        _run(CrawlJobsTool, {"action": action, "job_name": "nope", "allow_delete": True})
    assert TOKEN not in str(caught.value)


def test_crawl_delete_sends_one_request(serve):
    seen = serve(_reply({"response": "Successfully deleted job."}))
    messages = _run(CrawlJobsTool, {"action": "delete", "job_name": "j1", "allow_delete": True})
    assert _json(messages) == {"deleted": "j1"}
    assert len(seen) == 1 and seen[0].url.params["delete"] == "1"


# ------------------------------------------------------------ 5: output limits


def test_crawl_results_are_capped_and_scrubbed(serve):
    row = {
        "text": "t" * 9000,
        "html": "<p>x</p>",
        "tags": [{"label": "l" * 5000, "email": "a@example.org"}],
        "discussion": {"posts": [{"text": "p" * 9000, "phone": "555-0100"}]},
    }
    serve(_reply([row] * 100))
    payload = _json(_run(CrawlJobsTool, {"action": "results", "job_name": "j1"}))
    dumped = json.dumps(payload["results"])
    assert len(dumped) <= OUTPUT_LIMIT
    assert payload["truncated"] is True
    assert 0 < payload["returned"] == len(payload["results"]) < 100
    assert not re.search(r'"(html|email|phone)"', dumped)
    assert len(payload["results"][0]["text"]) == 4000
    assert len(payload["results"][0]["discussion"]["posts"][0]["text"]) == 4000


def test_one_oversized_crawl_row_does_not_hide_the_others(serve):
    huge = {"title": "big", "links": [f"https://example.org/{i}" for i in range(20_000)]}
    serve(_reply([huge, {"title": "small"}]))
    payload = _json(_run(CrawlJobsTool, {"action": "results", "job_name": "j1"}))
    assert [row["title"] for row in payload["results"]] == ["big", "small"]
    assert payload["results"][0]["omitted_fields"] == ["links"]
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    "tool, parameters",
    [(NlpTool, {"text": "x"}), (ResolveEntitiesTool, {"text": "x"})],
)
def test_cut_entities_set_truncated(serve, tool, parameters):
    serve(_reply([{"entities": [{"name": str(i)} for i in range(40)]}]))
    payload = _json(_run(tool, parameters))
    assert len(payload["entities"]) == 25
    assert payload["truncated"] is True


def _sse(text):
    chunk = json.dumps({"choices": [{"delta": {"content": text}}]})
    return lambda request: httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")


def test_oversized_ask_json_answer_raises(serve):
    serve(_sse(json.dumps({"a": "b" * MAX_ANSWER})))
    with pytest.raises(DiffbotError, match="narrower json_schema"):
        _run(AskTool, {"question": "q", "output": "json"})


def test_extra_dql_keys_are_capped(serve):
    serve(_reply({"hits": 1, "data": [{"name": "A"}], "facets": "f" * 300_000, "version": 3}))
    payload = _json(_run(KgQueryTool, {"query": "type:Organization"}))
    assert payload["data"] == [{"name": "A"}]
    assert payload["hits"] == 1 and payload["version"] == 3
    assert payload["omitted_fields"] == ["facets"]
    assert payload["truncated"] is True


def test_one_oversized_dql_record_says_how_to_narrow(serve):
    serve(_reply({"hits": 1, "data": [{"blob": "b" * 300_000}]}))
    messages = _run(KgQueryTool, {"query": "type:Organization"})
    assert _json(messages)["returned"] == 0
    assert "col or filter" in _text(messages)


# ------------------------------------------------------------ 6: custom_api


@pytest.mark.parametrize("name", ["crawl", "Bulk", "account", "CUSTOM", "search"])
def test_custom_api_rejects_reserved_names(serve, name):
    seen = serve(_reply({}))
    with pytest.raises(DiffbotError, match="built-in"):
        _extract(custom_api=name)
    assert seen == []


def test_unexpected_extract_response_lists_keys_only(serve):
    serve(_reply({"jobs": [{"downloadJson": f"https://e.org/data?token={TOKEN}"}]}))
    messages = _extract(custom_api="mine")
    assert _json(messages)["response_keys"] == ["jobs"]
    assert TOKEN not in json.dumps(_json(messages)) + _text(messages)


# ------------------------------------------------------------ 7: delete opt-in


@pytest.mark.parametrize("extra", [{}, {"allow_delete": False}, {"allow_delete": "true"}])
def test_delete_is_refused_without_allow_delete(serve, extra):
    seen = serve(_reply({}))
    with pytest.raises(DiffbotError, match="turned off"):
        _run(CrawlJobsTool, {"action": "delete", "job_name": "j1", **extra})
    assert seen == []


def test_allow_delete_is_a_builder_setting_that_defaults_off():
    spec = yaml.safe_load((ROOT / "diffbot/tools/crawl_jobs.yaml").read_text())
    param = next(p for p in spec["parameters"] if p["name"] == "allow_delete")
    assert (param["type"], param["form"], param["default"]) == ("boolean", "form", False)


# ------------------------------------------------------------ 8: URL checks


@pytest.mark.parametrize(
    "url",
    [
        "http://2130706433/",
        "http://127.1/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://100.64.0.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://999.999.999.999/",
    ],
)
def test_non_standard_and_shared_addresses_are_rejected(url):
    with pytest.raises(DiffbotError, match="not allowed"):
        validate_public_http_url(url)


@pytest.mark.parametrize("url", ["http://8.8.8.8/", "https://1e100.net/", "https://123.example.org/"])
def test_public_hosts_still_pass(url):
    assert validate_public_http_url(url) == url


@pytest.mark.parametrize("url", ["https://exa mple.org/", "https://example.org/a\nb", "https://example.org/\x00"])
def test_urls_with_spaces_or_control_characters_are_rejected(url):
    with pytest.raises(DiffbotError, match="spaces or control"):
        validate_public_http_url(url)


@pytest.mark.parametrize(
    "api_url",
    [
        "http://api.diffbot.com/v3/article",
        "https://example.org/v3/article",
        "https://diffbot.com.example.org/v3/article",
        "https://evil.example\\.diffbot.com/v3/article",
        "https://api.diffbot.com/v4/account",
        "https://api.diffbot.com:8443/v3/article",
        "https://api.diffbot.com/v3/article?token=abc",
        "https://api.diffbot.com/v3/article?fields=links&Token=abc",
    ],
)
def test_crawl_api_url_is_restricted(serve, api_url):
    seen = serve(_reply({}))
    with pytest.raises(DiffbotError, match="api_url"):
        _run(CrawlStartTool, {"seeds": "example.org", "api_url": api_url})
    assert seen == []


def test_crawl_api_url_keeps_its_query_string(serve):
    seen = serve(_reply({}))
    api_url = "https://api.diffbot.com/v3/article?fields=links"
    _run(CrawlStartTool, {"seeds": "example.org", "api_url": api_url})
    assert seen[0].url.params["apiUrl"] == api_url


def test_httpx_info_logs_redact_the_token(serve, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    seen = serve(_reply({"objects": []}))
    _extract()
    assert seen[0].url.params["token"] == TOKEN  # it really was in the request URL
    logs = "\n".join(r.getMessage() for r in caplog.records if r.name == "httpx")
    assert "HTTP Request" in logs
    assert "token=REDACTED" in logs
    assert TOKEN not in logs


_LOGGED_URL = f"https://api.diffbot.com/v3/analyze?url=a&token={TOKEN}&mode=llm"


@pytest.mark.parametrize(
    "msg, args",
    [
        (f"GET {_LOGGED_URL}", None),
        ("GET %s", (_LOGGED_URL,)),
        ("GET %s %d", (httpx.URL(_LOGGED_URL), 200)),
        ("GET %(url)s", ({"url": httpx.URL(_LOGGED_URL)},)),
        ("GET %(url)s", ({"url": _LOGGED_URL},)),
        ("GET https://api.diffbot.com/v3/analyze?url=a&token=%s&mode=llm", (TOKEN,)),
    ],
)
def test_token_filter_scrubs_msg_and_args(msg, args):
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, args, None)
    assert sdk.TokenRedactingFilter().filter(record) is True
    assert "token=REDACTED&mode=llm" in record.getMessage()
    assert TOKEN not in f"{record.msg} {record.args}"


def test_token_filter_is_installed_once():
    sdk.install_httpx_token_filter()
    sdk.install_httpx_token_filter()
    filters = logging.getLogger("httpx").filters
    assert sum(isinstance(item, sdk.TokenRedactingFilter) for item in filters) == 1


# ------------------------------------------------------------ 9: bad numbers and empty results


@pytest.mark.parametrize(
    "tool, parameters",
    [
        (SearchOrganizationsTool, {"min_revenue": "nan"}),
        (SearchOrganizationsTool, {"max_revenue": float("nan")}),
        (ExtractTool, {"url": "https://example.org", "tag_confidence": "nan"}),
        (ExtractTool, {"url": "https://example.org", "category_confidence": float("nan")}),
        (CrawlStartTool, {"seeds": "example.org", "crawl_delay": "nan"}),
    ],
)
def test_nan_is_rejected(serve, tool, parameters):
    seen = serve(_reply({}))
    with pytest.raises(DiffbotError, match="finite"):
        _run(tool, parameters)
    assert seen == []


@pytest.mark.parametrize(
    "tool, parameters",
    [
        (SearchOrganizationsTool, {"name": "x"}),
        (SearchPeopleTool, {"name": "x"}),
        (SearchNewsTool, {"title": "x"}),
        (KgQueryTool, {"query": "type:Organization"}),
    ],
)
def test_count_only_without_hits_raises(serve, tool, parameters):
    serve(_reply({}))
    with pytest.raises(DiffbotError, match="hit count"):
        _run(tool, {**parameters, "count_only": True})


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("body", ["", 'event: error\ndata: {"error": "boom"}\n\n'])
def test_empty_ask_answer_raises(serve, stream, body):
    serve(lambda r: httpx.Response(200, text=body))
    with pytest.raises(DiffbotError, match="empty answer"):
        _run(AskTool, {"question": "q", "stream": stream})


@pytest.mark.parametrize("name", ["jöb", "a b", "../x", "j" * 31])
def test_crawl_jobs_shares_the_job_name_check(serve, name):
    seen = serve(_reply({}))
    for tool, parameters in (
        (CrawlJobsTool, {"action": "status", "job_name": name}),
        (CrawlStartTool, {"seeds": "example.org", "job_name": name}),
    ):
        with pytest.raises(DiffbotError, match="30 characters"):
            _run(tool, parameters)
    assert seen == []


# ------------------------------------------------------------ 10: retries and odd failures


def test_crawl_create_is_sent_once(serve):
    seen = serve(_reply({"message": "down"}, status=503))
    with pytest.raises(DiffbotError, match="503"):
        _run(CrawlStartTool, {"seeds": "example.org"})
    assert len(seen) == 1


def test_generated_job_names_are_unique(serve):
    seen = serve(_reply({}))
    for _ in range(2):
        _run(CrawlStartTool, {"seeds": "example.org"})
    names = [request.url.params["name"] for request in seen]
    assert all(re.fullmatch(r"dify-\d+-[0-9a-f]{4}", name) for name in names)
    assert names[0] != names[1]


@pytest.mark.parametrize("timeout, attempts", [(30, 3), (89, 3), (90, 2), (134, 2), (135, 1), (300, 1)])
def test_attempts_fit_the_request_ceiling(timeout, attempts):
    client = sdk.make_client({**CREDS, "request_timeout": timeout})
    assert client._retry_policy.max_attempts == attempts  # test-only peek
    assert attempts == 1 or attempts * timeout < sdk.RETRY_BUDGET


def test_extract_timeout_limits_attempts(serve):
    def fail(request):
        raise httpx.ReadTimeout("slow", request=request)

    seen = serve(fail)
    with pytest.raises(DiffbotError, match="timed out"):
        _extract(timeout=200_000)
    assert len(seen) == 1


def test_main_allows_the_longest_timeout():
    assert f"MAX_REQUEST_TIMEOUT={sdk.MAX_TIMEOUT:g}" in (ROOT / "diffbot/main.py").read_text()


@pytest.mark.parametrize(
    "tool, parameters, body",
    [
        (NlpTool, {"text": "x"}, []),
        (ResolveEntitiesTool, {"text": "x"}, []),
        (ExtractTool, {"url": "https://example.org"}, None),
        (CrawlJobsTool, {"action": "list"}, []),
        (CrawlJobsTool, {"action": "list"}, {"jobs": "nope"}),
        (CrawlJobsTool, {"action": "status", "job_name": "j"}, []),
    ],
)
def test_unexpected_response_shapes_are_safe_errors(serve, tool, parameters, body):
    serve(_reply(body))
    with pytest.raises(DiffbotError, match="unexpected response"):
        _run(tool, parameters)


def test_overlong_query_url_is_a_safe_error(serve):
    serve(_reply({}))
    parameters = {name: "漢" * 2000 for name in ("query", "query_2", "query_3", "query_4", "query_5")}
    with pytest.raises(DiffbotError, match="too long or has an invalid URL"):
        _run(SearchWebTool, parameters)


def test_malformed_urls_are_safe_errors():
    with pytest.raises(DiffbotError, match="not valid"):
        _extract(url="http://[::1")
    with pytest.raises(DiffbotError, match="not a valid URL"):
        sdk.make_client({**CREDS, "api_base": "https://[::1"})


# ------------------------------------------------------------ 11-12: packaging and CI


def test_dify_can_load_every_tool(monkeypatch):
    from dify_plugin import DifyPluginEnv
    from dify_plugin.core.plugin_registration import PluginRegistration

    monkeypatch.chdir(ROOT / "diffbot")
    registration = PluginRegistration(DifyPluginEnv())
    _, _, tools = registration.tools_mapping["diffbot"]
    assert len(tools) == 13


def test_versions_and_sdk_pins_agree():
    manifest = yaml.safe_load((ROOT / "diffbot/manifest.yaml").read_text())
    project = tomllib.loads((ROOT / "diffbot/pyproject.toml").read_text())["project"]
    assert manifest["version"] == project["version"]
    requirements = (ROOT / "diffbot/requirements.txt").read_text().split()
    pins = [line for line in requirements if line.startswith("diffbot==")]
    assert pins == [dep for dep in project["dependencies"] if dep.startswith("diffbot==")]
    assert len(pins) == 1
    assert f"## [{manifest['version']}]" in (ROOT / "CHANGELOG.md").read_text()


def test_live_workflow_never_runs_on_pull_requests():
    workflow = yaml.safe_load((ROOT / ".github/workflows/live-tests.yml").read_text())
    triggers = workflow[True]  # YAML 1.1 reads the key "on" as a boolean
    assert set(triggers) == {"push", "schedule", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        if path.name != "live-tests.yml":
            assert "DIFFBOT_API_TOKEN" not in path.read_text()
