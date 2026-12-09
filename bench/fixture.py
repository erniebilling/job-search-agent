"""Shared pieces of the model-test harness (docs/model-test-plan.md).

- Fixture: one recorded case in bench/fixtures/<name>/ (record_fixture.py),
  with its answer key (labels.json) and CV.
- serve_fixture(): answers the app's own openserp requests (jobfit.tools
  calls requests.get for /mega/search and /extract) from the recording, so
  the real search_jobs and read_job_page code runs unchanged and every model
  sees identical input. Every search returns the recorded results, whatever
  the query; a page that was not recorded fails as a blocked fetch would.
- TimedModel: wraps the real model to log each turn: seconds, tokens, tool
  calls, text, and llama-server's own prompt/generation times from /metrics.
- canonical_url(): the same posting written different ways (tracking
  parameters, Indeed's several link forms) compares equal.

The harness imports the app's code, so set OLLAMA_BASE_URL and the model
names (configure_env) before importing anything from jobfit.
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest import mock

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
FIXTURES_DIR = os.path.join(BENCH_DIR, "fixtures")
RESULTS_DIR = os.path.join(BENCH_DIR, "results")


def configure_env(base_url: str, model: str, report_model: str | None = None) -> None:
    """jobfit.config reads these when it is first imported."""
    os.environ["OLLAMA_BASE_URL"] = base_url
    os.environ["OLLAMA_MODEL"] = model
    os.environ["OLLAMA_REPORT_MODEL"] = report_model or model
    os.environ.setdefault("OPENSERP_BASE_URL", "http://openserp.fixture")
    os.environ.setdefault("DB_PATH", "/tmp/jobfit-bench.db")


# --- urls -------------------------------------------------------------------

_LINKEDIN_JOB_ID_RE = re.compile(r"linkedin\.com/jobs/view/(?:[^/?]*-)?(\d+)")


def canonical_url(url: str) -> str:
    """A key that is equal for two spellings of the same page."""
    url = (url or "").strip().replace("&amp;", "&")
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower().removeprefix("www.")
    query = urllib.parse.parse_qs(parsed.query)
    if host.endswith("indeed.com"):
        jk = (query.get("jk") or query.get("vjk") or query.get("fromjk") or [None])[0]
        if jk:
            return f"indeed:{jk}"
    if m := _LINKEDIN_JOB_ID_RE.search(url):
        return f"linkedin:{m.group(1)}"
    path = parsed.path.rstrip("/")
    if host.endswith("google.com") and path == "/goto":
        return f"google-goto:{query.get('url', [''])[0][:40]}"
    return f"{host}{path}"


def domain(url: str) -> str:
    host = urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


# --- fixtures -----------------------------------------------------------------

@dataclass
class Fixture:
    name: str
    path: str
    meta: dict
    results: list[dict]
    labels: list[dict]
    pages: dict[str, str]  # result url -> recorded page text
    cv_text: str

    @classmethod
    def load(cls, name: str, cv_file: str | None = None, need_cv: bool = True) -> "Fixture":
        path = os.path.join(FIXTURES_DIR, name)
        meta = json.load(open(os.path.join(path, "meta.json")))
        results = json.load(open(os.path.join(path, "search.json")))
        labels = json.load(open(os.path.join(path, "labels.json")))
        pages = {}
        for n, r in enumerate(results):
            page = os.path.join(path, "pages", f"{n:02d}.md")
            if os.path.exists(page):
                pages[r["url"]] = open(page).read()
        return cls(name, path, meta, results, labels, pages, _load_cv(path, meta, cv_file, need_cv))

    @property
    def preferences(self) -> str:
        return self.meta["preferences"]

    def label_for(self, url: str) -> dict | None:
        key = canonical_url(url)
        return next((l for l in self.labels if canonical_url(l["url"]) == key), None)

    def postings(self) -> dict[str, dict]:
        """Every labelled posting, by canonical url. A posting listed on more
        than one page appears once."""
        out = {}
        for label in self.labels:
            for p in label.get("postings", []):
                out.setdefault(canonical_url(p["url"]), p)
        return out


def _load_cv(path: str, meta: dict, cv_file: str | None, need_cv: bool = True) -> str:
    """The fixture's own CV (F2's is made up) if it has one, else the one
    given: a text file or a JSON profile export with cv_text. F1 and F3 use
    the candidate's real CV, which is never copied into the fixture."""
    if meta.get("cv_file"):
        cv_file = os.path.join(path, meta["cv_file"])
    if not cv_file:
        if not need_cv:
            return ""
        raise SystemExit(f"fixture {meta['name']} has no CV of its own; pass --cv FILE")
    text = open(cv_file).read()
    if cv_file.endswith(".json"):
        text = json.loads(text)["cv_text"]
    return text


# --- openserp from the recording ------------------------------------------------

@dataclass
class FixtureServer:
    fixture: Fixture
    overrides: dict[str, str] | None = None  # url -> text served instead of the recorded page (Track C3)
    searches: list[str] = field(default_factory=list)  # queries as sent (after normalize_search_query)
    reads: list[dict] = field(default_factory=list)  # {url, ok, label kind}

    def get(self, url, params=None, timeout=None):
        import requests

        resp = mock.Mock()
        resp.raise_for_status = lambda: None
        if url.endswith("/mega/search"):
            self.searches.append(params.get("text"))
            items = [{"title": r["title"], "url": r["url"], "snippet": r["description"]} for r in self.fixture.results]
            resp.json = lambda: {"results": items}
            return resp
        if url.endswith("/extract"):
            page_url = params.get("url")
            text = self.fixture.pages.get(page_url)
            if self.overrides is not None and page_url in self.overrides:
                text = self.overrides[page_url]
            label = self.fixture.label_for(page_url)
            self.reads.append({"url": page_url, "ok": text is not None, "kind": label["kind"] if label else "not-in-fixture"})
            if text is None:
                raise requests.HTTPError(f"502 Bad Gateway: page not in fixture {self.fixture.name}")
            resp.text = text
            return resp
        raise AssertionError(f"unexpected request {url}")


@contextmanager
def serve_fixture(fixture: Fixture, overrides: dict[str, str] | None = None):
    """Answer jobfit.tools' openserp requests from the fixture, and record the
    queries exactly as the model wrote them (before normalize_search_query).
    overrides: text to serve for some urls instead of the recorded page."""
    from jobfit import tools

    server = FixtureServer(fixture, overrides)
    raw_queries = []
    real_normalize = tools.normalize_search_query

    def record_and_normalize(query):
        raw_queries.append(query)
        return real_normalize(query)

    with mock.patch.object(tools.requests, "get", server.get), \
            mock.patch.object(tools, "normalize_search_query", record_and_normalize):
        server.raw_queries = raw_queries
        yield server


# --- model timing ---------------------------------------------------------------

_METRICS = {
    "prompt_tokens": "llamacpp:prompt_tokens_total",
    "prompt_secs": "llamacpp:prompt_seconds_total",
    "gen_tokens": "llamacpp:tokens_predicted_total",
    "gen_secs": "llamacpp:tokens_predicted_seconds_total",
}


def read_metrics(base_url: str) -> dict | None:
    """llama-server's counters (needs --metrics), or None if unavailable."""
    url = base_url.rstrip("/").removesuffix("/v1") + "/metrics"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            text = r.read().decode()
    except Exception:
        return None
    out = {}
    for key, name in _METRICS.items():
        m = re.search(rf"^{re.escape(name)}(?:{{[^}}]*}})?\s+([0-9.eE+-]+)$", text, re.M)
        if m:
            out[key] = float(m.group(1))
    return out or None


def make_timed_model(inner, base_url: str, log: list, role: str):
    """A Model that forwards to `inner` and appends one record per turn to `log`."""
    from agents.models.interface import Model

    class TimedModel(Model):
        async def get_response(self, *args, **kwargs):
            before = read_metrics(base_url)
            t0 = time.time()
            error = None
            try:
                resp = await inner.get_response(*args, **kwargs)
            except Exception as exc:
                error = repr(exc)
                raise
            finally:
                rec = {"role": role, "secs": round(time.time() - t0, 1), "error": error}
                after = read_metrics(base_url)
                if before and after:
                    rec["server"] = {k: round(after[k] - before[k], 2) for k in after if k in before}
                log.append(rec)
            usage = resp.usage
            rec.update(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                tool_calls=[{"name": o.name, "arguments": o.arguments} for o in resp.output if getattr(o, "type", None) == "function_call"],
                text="".join(c.text for o in resp.output if getattr(o, "type", None) == "message" for c in o.content if hasattr(c, "text")),
            )
            return resp

        def stream_response(self, *args, **kwargs):
            return inner.stream_response(*args, **kwargs)

    return TimedModel()


def make_stub_model(text: str, log: list, role: str):
    """A Model that answers every turn with fixed text (no server needed)."""
    from agents import Usage
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText

    class StubModel(Model):
        async def get_response(self, *args, **kwargs):
            log.append({"role": role, "stub": True})
            msg = ResponseOutputMessage(id="stub", role="assistant", status="completed", type="message",
                                        content=[ResponseOutputText(text=text, type="output_text", annotations=[])])
            return ModelResponse(output=[msg], usage=Usage(requests=1), response_id=None)

        def stream_response(self, *args, **kwargs):
            raise NotImplementedError

    return StubModel()


def make_scripted_search_model(query: str, urls: list[str], log: list, handoff_name: str):
    """A search model that makes one search, then reads `urls` one per turn,
    as a real model typically does. After MAX_PAGE_READS reads the app's code
    ends its turn (READING_DONE); with fewer, the model hands off itself."""
    import json as _json

    from agents import Usage
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from openai.types.responses import ResponseFunctionToolCall

    calls = [("search_jobs", {"query": query, "limit": 10})] + [("read_job_page", {"url": u}) for u in urls]
    calls.append((handoff_name, {}))

    class ScriptedSearch(Model):
        async def get_response(self, *args, **kwargs):
            if not calls:
                raise AssertionError("scripted search model ran out of calls (fewer reads than MAX_PAGE_READS?)")
            name, arguments = calls.pop(0)
            i = len(log)
            log.append({"role": "search", "scripted": True, "tool_calls": [{"name": name, "arguments": _json.dumps(arguments)}]})
            call = ResponseFunctionToolCall(arguments=_json.dumps(arguments), call_id=f"s{i}", name=name,
                                            type="function_call", id=f"fs{i}", status="completed")
            return ModelResponse(output=[call], usage=Usage(requests=1), response_id=None)

        def stream_response(self, *args, **kwargs):
            raise NotImplementedError

    return ScriptedSearch()


def run_context_dump(ctx) -> dict:
    """What score.py needs to rebuild the run context (page texts come back
    from the fixture)."""
    return {
        "seen_urls": sorted(ctx.seen_urls),
        "search_results": ctx.search_results,
        "read_urls": list(ctx.page_texts),
        "link_sources": ctx.link_sources,
        "search_call_count": ctx.search_call_count,
        "read_call_count": ctx.read_call_count,
        "repeat_read_block_count": ctx.repeat_read_block_count,
    }


def save_result(track: str, fixture: str, model: str, data: dict) -> str:
    out_dir = os.path.join(RESULTS_DIR, track, fixture)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{re.sub(r'[^A-Za-z0-9._-]+', '_', model)}.json")
    with open(path, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    return path
