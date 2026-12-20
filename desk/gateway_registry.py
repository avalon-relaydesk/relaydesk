"""Opt-in, credential-free public package and repository metadata lookup."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPException
import json
import re
import unicodedata
from urllib import error, parse, request

from .gateway_extensions import VERSION, validate_manifest
from .store import Fault

REGISTRIES = {"npm": "https://registry.npmjs.org", "mirror": "https://registry.npmmirror.com"}
_GITHUB_SEARCH = "https://api.github.com/search/repositories"
_GITHUB_TOPIC = "magpie-plugin"
_REPOSITORY = re.compile(r"(?=[A-Za-z0-9-]{1,39}/)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_.-]{1,100}")
MAX_BYTES = 384 * 1024
_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]{0,180}", re.I | re.ASCII)
_QUERY = re.compile(r"[\w .-]{1,64}")
_PRIVATE = re.compile(r"(?i)(?:^|[\s/@])(?:sk[-_]|av[mk][_-]|gh[pousr]_|npm_|bearer\b)|(?:\d{1,3}\.){3}\d{1,3}|\b[A-Za-z0-9_-]{32,}\b")


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Fault(502, "插件源发生重定向，已停止访问。请尝试另一来源。")


def _read(url):
    req = request.Request(url, headers={"Accept": "application/json", "Accept-Encoding": "identity"})
    try:
        with closing(request.build_opener(_NoRedirect()).open(req, timeout=6)) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise Fault(502, "插件源返回内容过大，请缩小搜索范围")
        data = json.loads(raw.decode("utf-8"))
    except error.HTTPError as exc:
        exc.close()
        raise Fault(502, f"插件源返回 HTTP {exc.code}，请稍后重试或切换来源") from None
    except (OSError, ValueError, HTTPException, RecursionError):
        raise Fault(502, "暂时无法读取插件源。可切换来源或使用本地目录。") from None
    if not isinstance(data, dict):
        raise Fault(502, "插件源未返回可识别的元数据")
    return data


def _label(value, limit):
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value[:limit] if not unicodedata.category(c).startswith("C")).strip()


def _github_search(word):
    from .gateway_changes import contains_credential

    # Only plain keywords may follow the fixed topic. No qualifiers, exclusions,
    # Boolean operators, scoped package names or repository paths.
    if (not re.fullmatch(r"[^\W_][\w-]*(?: +[^\W_][\w-]*)*", word)
            or re.search(r"(?i)\b(?:OR|AND|NOT)\b|github_pat_|gh[pousr]_", word)):
        raise Fault(400, "GitHub 搜索只接受公开关键词，请移除路径、搜索指令或凭据")
    query = parse.urlencode({"q": f"topic:{_GITHUB_TOPIC} {word}", "per_page": 12})
    reply = _read(f"{_GITHUB_SEARCH}?{query}")
    if not isinstance(reply.get("items"), list):
        raise Fault(502, "GitHub 返回的仓库列表格式异常")
    items = []
    seen = set()
    for repo in reply["items"][:12]:
        if (not isinstance(repo, dict) or repo.get("private") is not False
                or repo.get("visibility", "public") != "public" or repo.get("disabled")
                or not isinstance(repo.get("topics"), list) or _GITHUB_TOPIC not in repo["topics"]):
            continue
        name = repo.get("full_name")
        stars = repo.get("stargazers_count")
        description = repo.get("description")
        if (not isinstance(name, str) or not _REPOSITORY.fullmatch(name)
                or name.split("/")[1] in (".", "..") or name.lower() in seen
                or type(stars) is not int or not 0 <= stars <= 100_000_000
                or type(repo.get("archived")) is not bool
                or (description is not None and not isinstance(description, str))):
            continue
        seen.add(name.lower())
        description = _label(description, 300)
        if contains_credential(description) or re.search(r"(?i)://|www\.|[<>\x60]|\]\(", description):
            description = ""
        items.append({"name": name, "publisher": name.split("/")[0], "description": description,
                      "stars": stars, "archived": repo["archived"]})
    return {"source": "github", "items": items}


def discover(data):
    from .gateway_bridge import SECRET_PATTERNS

    if not isinstance(data, dict) or data.get("source") not in ("npm", "mirror", "github"):
        raise Fault(400, "请选择 npm、国内镜像或 GitHub")
    if data["source"] == "github" and set(data) != {"source", "query"}:
        raise Fault(400, "GitHub 仅支持搜索公开仓库简介")
    if set(data) == {"source", "query"}:
        word = data["query"]
        if (not isinstance(word, str) or not word.strip() or len(word) > 64
                or not (_QUERY.fullmatch(word) or _PACKAGE.fullmatch(word))
                or SECRET_PATTERNS.search(word) or _PRIVATE.search(word)):
            raise Fault(400, "请仅输入公开的插件名称或关键词，勿填写密钥或地址")
        if data["source"] == "github":
            return _github_search(word.strip())
        registry = REGISTRIES[data["source"]]
        reply = _read(f"{registry}/-/v1/search?" + parse.urlencode({"text": word.strip(), "size": 12}))
        if not isinstance(reply.get("objects"), list):
            raise Fault(502, "插件源返回的搜索结果格式异常")
        items = []
        for entry in reply["objects"][:12]:
            pkg = entry.get("package") if isinstance(entry, dict) else None
            if not isinstance(pkg, dict):
                continue
            name = pkg.get("name")
            if not isinstance(name, str) or len(name) > 214 or not _PACKAGE.fullmatch(name):
                continue
            publisher = pkg.get("publisher")
            items.append({"name": name, "version": _label(pkg.get("version"), 40),
                          "description": _label(pkg.get("description"), 300),
                          "publisher": _label(publisher.get("username"), 80) if isinstance(publisher, dict) else ""})
        return {"items": items, "source": data["source"]}

    if set(data) == {"source", "name", "version"}:
        registry = REGISTRIES[data["source"]]
        name, version = data["name"], data["version"]
        if (not isinstance(name, str) or len(name) > 214 or not _PACKAGE.fullmatch(name)
                or _PRIVATE.search(name) or SECRET_PATTERNS.search(name)
                or not isinstance(version, str) or not VERSION.fullmatch(version)):
            raise Fault(400, "仅能检查完整包名及三段数字版本的公开元数据")
        package = _read(f"{registry}/{parse.quote(name, safe='@')}/{version}")
        if package.get("name") != name or package.get("version") != version:
            raise Fault(502, "插件源返回的名称或版本与选择不符")
        if "avalon" not in package:
            raise Fault(422, "这个包未提供 Avalon 扩展清单。已保留为外部搜索结果，未下载或运行代码。")
        manifest = validate_manifest(package["avalon"])
        if manifest["version"] != version:
            raise Fault(422, "扩展清单版本与发布版本不一致")
        return {"manifest": manifest, "name": name, "version": version, "source": data["source"]}
    raise Fault(400, "请提供插件搜索词或需要检查的包名与版本")
