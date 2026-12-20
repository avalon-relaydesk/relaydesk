"""Synthetic GitHub repository metadata. Never contact a registry or download code."""
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from desk import extensions, gateway_bridge, gateway_registry
from desk.store import Fault


QUERY = {"source": "github", "query": " 大肥鱼 "}


def repository(**fields):
    return {"full_name": "Example-Team/whale.widget", "private": False, "visibility": "public",
            "topics": ["widget", "magpie-plugin"], "stargazers_count": 12, "archived": False,
            "description": "示例组件", **fields}


class GitHubDiscoveryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.server = SimpleNamespace(state=Path(folder), worker_only=False,
                                      store=SimpleNamespace(check_access=Mock(), owner_id="owner"))
        self.client = self.enterContext(patch.object(gateway_registry.request, "build_opener")).return_value

    def fetch(self, body=QUERY, *, method="POST", actor="owner"):
        return extensions.handle(self.server, actor, method, "/api/extensions/discover", body)

    def respond(self, body):
        self.client.open.return_value = io.BytesIO(json.dumps(body).encode("utf-8"))

    def reject(self, status, *args, **kwargs):
        with self.assertRaises(Fault) as caught:
            self.fetch(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)

    def test_fixed_search_and_exact_result_projection(self):
        self.respond({"items": [repository(
            html_url="https://example.invalid", clone_url="file:///tmp/repo",
            owner={"login": "mismatch"}, scripts={"install": "unused"}, avalon={"schema": 1}),
            repository(full_name="somebody/archived", description=None, archived=True, stargazers_count=0)]})
        with patch.dict("os.environ", {"GITHUB_TOKEN": "synthetic-test-token"}):
            self.assertEqual(self.fetch(), {"source": "github", "items": [
                {"name": "Example-Team/whale.widget", "publisher": "Example-Team", "description": "示例组件",
                 "stars": 12, "archived": False},
                {"name": "somebody/archived", "publisher": "somebody", "description": "",
                 "stars": 0, "archived": True},
            ]})
        self.client.open.assert_called_once()
        request = self.client.open.call_args.args[0]
        url = urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "api.github.com", "/search/repositories"))
        self.assertEqual(parse_qs(url.query), {"q": ["topic:magpie-plugin 大肥鱼"], "per_page": ["12"]})
        self.assertEqual(self.client.open.call_args.kwargs, {"timeout": 6})
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual({name.lower() for name, _ in request.header_items()}, {"accept", "accept-encoding"})
        self.assertEqual(list(self.server.state.iterdir()), [])

    def test_only_explicit_owner_extension_search_is_permitted(self):
        self.reject(403, actor="guest")
        self.reject(405, method="GET")
        self.server.worker_only = True
        self.reject(403)
        self.server.worker_only = False
        with self.assertRaises(Fault) as caught:
            gateway_bridge.handle(self.server, "owner", "POST", "/api/gateway/discover", QUERY)
        self.assertEqual(caught.exception.status, 400)
        for extra in ({"url": "https://example.invalid"}, {"per_page": 99}, {"headers": {}}, {"install": True}):
            self.reject(400, QUERY | extra)
        self.reject(400, {"source": "github", "name": "user/example", "version": "1.0.0"})
        with patch.dict("os.environ", {"GITHUB_TOKEN": "syntheticTestValue"}):
            for word in ("", "   ", None, [], "x" * 65, "repo:owner/name", "a OR b", "a -b", "topic:other",
                         "user/repo", "@scope/pkg", "https://example.invalid", "127.0.0.1", "a&per_page=2",
                         "a\nb", "ghp_Synthetic", "github_pat_synthetic", "sk-fake", "syntheticTestValue"):
                with self.subTest(word=word):
                    self.reject(400, QUERY | {"query": word})
        self.client.open.assert_not_called()

    def test_drop_malformed_private_and_unrelated_results(self):
        for patch_fields in (
            {"private": True}, {"private": 0}, {"visibility": "internal"}, {"disabled": True},
            {"topics": ["magpie-plugin-extra"]}, {"topics": "magpie-plugin"}, {"topics": None},
            {"full_name": "owner/../repo"}, {"full_name": "invalid owner/app"}, {"full_name": "abc/.."},
            {"full_name": "abc/https://example.invalid"}, {"full_name": None}, {"archived": "false"},
            {"stargazers_count": -1}, {"stargazers_count": True}, {"stargazers_count": 10**18},
            {"description": {"script": "ignored"}},
        ):
            with self.subTest(fields=patch_fields):
                self.respond({"items": [None, repository(**patch_fields)]})
                self.assertEqual(self.fetch()["items"], [])

    def test_bounded_plain_text_no_links_or_code(self):
        descriptions = ["A\u202eB", "<script>not trusted</script>", "https://example.invalid", "a" * 301]
        records = [repository(full_name=f"owner/r{i}", description=text) for i, text in enumerate(descriptions)]
        records.extend(repository(full_name=f"owner/extra{i}") for i in range(20))
        self.respond({"items": records})
        items = self.fetch()["items"]
        self.assertEqual(len(items), 12)
        self.assertEqual([item["description"] for item in items[:4]], ["AB", "", "", "a" * 300])
        self.respond({"items": {}})
        self.reject(502)
        self.client.open.return_value = io.BytesIO(b"x" * (gateway_registry.MAX_BYTES + 1))
        self.reject(502)
