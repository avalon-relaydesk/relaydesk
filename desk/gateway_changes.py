"""Single-item edits for the owner gateway console. No files or runtime plugins are opened here."""
import json
import re
import secrets
from urllib.parse import unquote, urlsplit

from .model_gateway import (
    ENV, MODELS, POOL_FIELDS, SUPPORTED_PROTOCOLS, UPSTREAM_FIELDS, is_private_or_loopback_host, local,
)
from .store import Fault


_ENV_FIELDS = {"base_url_env", "model_env", "api_key_env"}
_EDIT_FIELDS = (UPSTREAM_FIELDS - _ENV_FIELDS) | {"source_index", "api_key", "clear_api_key"}
_OWN_ENV = re.compile(r"AVALON_PROVIDER_[0-9A-F]{24}_(BASE|KEY)")
_PLUGINS = {"rate_limit", "agent_budget", "privacy_guard", "model_rewrite", "header_inject"}
_LABEL_HEADERS = {"x-title", "x-project", "x-client-name", "x-request-source"}
_PUBLIC_CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:basic|bearer)\s+[A-Za-z0-9._+/=-]{6,}"
    r"|(?:api[_-]?key|access[_-]?token|password)\s*[:=]\s*\S+"
    r"|://[^/?#\s]*@|AIza[A-Za-z0-9_-]{30,}|(?:gh[pousr]_|github_pat_)[\w-]{16,}"
    r"|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)


def _require(condition, message, status=400):
    if not condition:
        raise Fault(status, message)


def contains_credential(value, secrets_to_mask=()) -> bool:
    """Check public fields (including map keys) without returning any matched text."""
    from .gateway_bridge import SECRET_PATTERNS

    if isinstance(secrets_to_mask, str):
        secrets_to_mask = (secrets_to_mask,)
    # Short placeholders such as "local" are common with keyless development servers.
    known = tuple(s for s in secrets_to_mask if isinstance(s, str) and len(s) >= 8)

    def check(item):
        if isinstance(item, dict):
            return any(check(k) or check(v) for k, v in item.items())
        if isinstance(item, (list, tuple)):
            return any(check(v) for v in item)
        if not isinstance(item, str):
            return False
        candidates = (item, unquote(item)) if "%" in item else (item,)
        return any(SECRET_PATTERNS.search(text) or _PUBLIC_CREDENTIAL.search(text)
                   or any(key in text for key in known) for text in candidates)

    return check(value)


def _require_public(value, credentials):
    _require(not contains_credential(value, credentials),
             "公开字段中疑似包含凭据，请检查名称、模型、地址与设置，仅在专用密钥栏填写 API Key")


def _credentials(cfg, secrets_env, environ, master_key):
    from .gateway_bridge import _SECRET_ENV_NAMES, _SECRET_ENV_SUFFIXES

    values = {master_key, environ.get("RELAYDESK_MODEL_KEY")}
    values.update(v for name, v in secrets_env.items()
                  if name in _SECRET_ENV_NAMES or name.endswith(_SECRET_ENV_SUFFIXES))
    for route in cfg["models"].values():
        for node in _nodes(route):
            if "api_key_env" in node:
                values.add(environ.get(node["api_key_env"]))
                values.add(secrets_env.get(node["api_key_env"]))
    return values


def _plugin_options(item):
    from . import gateway_bridge as bridge

    _require(isinstance(item, dict) and item.get("type") in _PLUGINS, "此插件仅支持本机管理")
    kind = item["type"]
    _require(not item.keys() - bridge._PLUGIN_ALLOWED_FIELDS[kind], "包含不支持的插件设置")
    cleaned = bridge._validate_plugins([item])[0]
    if kind == "rate_limit":
        _require(cleaned.get("rpm") or cleaned.get("per_alias"), "请设置每分钟请求上限")
    elif kind == "agent_budget":
        _require(any(v for k, v in cleaned.items() if k not in {"type", "enabled"}),
                 "请设置 Agent 限流、预算或吊销名单")
    elif kind == "privacy_guard":
        from .privacy_models import PRIVACY_MODEL_CATALOG

        _require("mode" in item, "请选择隐私处理模式")
        _require(cleaned.get("l2_backend") != "pf_serve", "外部程序后端仅支持本机手工管理")
        for field in ("l2_model_id", "model_id"):
            if cleaned.get(field):
                model = PRIVACY_MODEL_CATALOG.get(cleaned[field])
                _require(model and model.get("supported") is not False, "请选择已支持的本机隐私模型")
    elif kind == "header_inject":
        seen = set()
        for name, label in cleaned["headers"].items():
            _require(name.lower() in _LABEL_HEADERS and name.lower() not in seen,
                     "仅支持不重复的 X-Title、X-Project、X-Client-Name、X-Request-Source 标签头")
            _require(re.fullmatch(r"[ -~]{1,128}", label) and
                     not re.search(r"(?i)\b(?:bearer |basic |sk-|av[mk]_|eyJ[A-Za-z0-9_-]+\.)", label),
                     "请求头请填写 1 至 128 个可打印 ASCII 字符，不得包含凭据")
            seen.add(name.lower())
    return cleaned


def plugin_is_managed(item) -> bool:
    """Whether this individual entry is editable. Duplicate names also require list-level checks."""
    try:
        _plugin_options(item)
    except (Fault, TypeError, ValueError, OverflowError):
        return False
    return True


def _apply_plugin(change, cfg, credentials):
    action = change["action"]
    writing = action in {"install", "configure"}
    _require(writing or action in {"enable", "disable", "uninstall"}, "无效的插件操作")
    _require(change.keys() == ({"kind", "action", "id", "options"} if writing else {"kind", "action", "id"}),
             "插件操作字段不完整或包含额外参数")
    kind = change["id"]
    _require(kind in _PLUGINS, "此插件常驻或仅支持本机管理")
    items = list(cfg.get("plugins", []))
    matches = [i for i, item in enumerate(items)
               if item == kind or isinstance(item, dict) and kind in (item.get("type"), item.get("name"))]
    _require(len(matches) <= 1, "存在同名插件，请在本机配置中管理", 409)
    if action == "install":
        _require(not matches, "该插件已安装", 409)
        current = {"type": kind}
    else:
        _require(matches, "该插件尚未安装", 404)
        current = items[matches[0]]
        _require(plugin_is_managed(current), "该插件包含本机手工配置，不可通过控制台修改", 409)

    if action == "uninstall":
        del items[matches[0]]
    else:
        options = change["options"] if writing else {"enabled": action == "enable"}
        _require(isinstance(options, dict) and options and "type" not in options, "请提供有效的插件设置")
        if writing:
            _require_public(options, credentials)
        if kind == "privacy_guard" and current.get("mode") == "off" and "enabled" not in options:
            # Legacy profiles used the mode itself as the off switch. Saving a new
            # mode is a settings edit, not an implicit request to enable the plugin.
            options = options | {"enabled": False}
        entry = current | options
        if kind == "privacy_guard" and entry.get("mode") == "off":
            _require("mode" not in options, "请使用启停开关关闭隐私插件")
            if options.get("enabled") is True:
                entry["mode"] = "mask"
        checked = _plugin_options(entry)
        if action != "disable":
            models = cfg["models"]
            if kind == "model_rewrite":
                _require(all(r["to"] in models for r in checked["rules"]), "模型改写目标必须为已配置路由")
            elif kind == "header_inject":
                _require(all(a in models for a in checked.get("aliases", [])), "请求头作用范围包含未知路由")
                _require_public(checked["headers"], credentials)
        if matches:
            # Validation can normalize whitespace or supply defaults. Only change edited fields.
            edited = options.keys() | ({"mode"} if current.get("mode") != entry.get("mode") else set())
            saved = {k: v for k, v in current.items() if k not in edited}
            saved.update({k: v for k, v in checked.items() if k in edited})
            items[matches[0]] = saved
        else:
            items.append(checked)
    cfg["plugins"] = items


def _nodes(route):
    """Read both pooled and legacy single-upstream routes without changing their shape."""
    message = "已有路由配置不完整，请先在本机检查"
    _require(isinstance(route, dict), message)
    if "upstreams" in route:
        _require(not route.keys() - POOL_FIELDS, message)
        nodes = route["upstreams"]
    else:
        _require(not route.keys() - (UPSTREAM_FIELDS | POOL_FIELDS), message)
        nodes = [{k: v for k, v in route.items() if k in UPSTREAM_FIELDS}]
    _require(isinstance(nodes, list) and nodes, message)
    for node in nodes:
        _require(isinstance(node, dict) and not node.keys() - UPSTREAM_FIELDS
                 and len(node.keys() & {"model", "model_env"}) == 1
                 and len(node.keys() & {"base_url", "base_url_env"}) == 1
                 and isinstance(node.get("protocols"), list) and node["protocols"]
                 and all(p in SUPPORTED_PROTOCOLS for p in node["protocols"]), message)
        for field in _ENV_FIELDS & node.keys():
            _require(isinstance(node[field], str) and ENV.fullmatch(node[field]), message)
        if "model" in node:
            _require(isinstance(node["model"], str) and MODELS.fullmatch(node["model"]), message)
        if "base_url" in node:
            _require(isinstance(node["base_url"], str) and node["base_url"].strip(), message)
    return nodes


def _new_env(reserved, suffix):
    for _ in range(8):
        name = f"AVALON_PROVIDER_{secrets.token_hex(12).upper()}_{suffix}"
        if name not in reserved:
            reserved.add(name)
            return name
    raise Fault(409, "未能分配独立的供应商变量，请重试")


def _prepare_node(raw, old, *, environ, private, reserved, credentials):
    from . import gateway_bridge as bridge

    merged = old | raw
    node = {k: v for k, v in merged.items() if k in UPSTREAM_FIELDS - _ENV_FIELDS}
    if "name" in node:
        name = node["name"]
        _require(isinstance(name, str) and name.strip() and not re.search(r"[\x00-\x1f]", name),
                 "上游名称须为非空单行文本")
    _require("protocols" in node, "请选择上游原生协议")

    old_model = environ.get(old["model_env"]) if "model_env" in old else old.get("model")
    model = raw.get("model", old_model)
    _require(isinstance(model, str) and MODELS.fullmatch(model.strip()), "请填写有效模型 ID")
    if old.get("model_env") and model.strip() == old_model:
        node.pop("model", None)
        node["model_env"] = old["model_env"]
    else:
        node["model"] = model.strip()

    old_base = environ.get(old["base_url_env"]) if "base_url_env" in old else old.get("base_url")
    base = bridge._validate_base_url(raw.get("base_url", old_base), allow_private_network=private)
    _require_public(node | {"base_url": base, "model": model}, credentials)
    if isinstance(raw.get("provider"), str):
        # The legacy route normalizer lowercases this particular field before storage.
        _require_public(raw["provider"].lower(), credentials)
    same = isinstance(old_base, str) and old_base.strip().rstrip("/") == base
    if same and old.get("base_url_env"):
        node.pop("base_url", None)
        node["base_url_env"] = old["base_url_env"]
    else:
        # The normalizer always stores literal URLs via env. Restore unchanged legacy literals later.
        node["base_url"] = base
        node["base_url_env"] = _new_env(reserved, "BASE")

    key = raw.get("api_key", "")
    clear = raw.get("clear_api_key", False)
    _require(isinstance(key, str) and isinstance(clear, bool) and not (key.strip() and clear),
             "API Key 与清除选项无效或相互冲突")
    key = key.strip()
    previous = old.get("api_key_env")
    previous_value = environ.get(previous) if previous else None
    host = urlsplit(base).hostname
    optional = local(host) or (private and is_private_or_loopback_host(host))
    if key:
        _require(same or not previous or key != previous_value, "更换上游地址时须使用新的 API Key")
        node.update(api_key=key, api_key_env=_new_env(reserved, "KEY"))
    elif previous and same and not clear:
        _require(previous_value, "原 API Key 不可用，请重新填写")
        node["api_key_env"] = previous
    else:
        _require(optional, "远端上游须填写独立的 API Key")
        _require(not previous or clear, "更换上游地址时须填写新的 API Key，或明确清除原密钥")
        # Never allow the legacy normalizer to infer a key from an alias or a position.
        node["clear_api_key"] = True
    return node, same and "base_url" in old


def _build_route(alias, patch, original, *, env, environ, master_key, private, reserved, credentials):
    from . import gateway_bridge as bridge

    _require(isinstance(patch, dict) and not patch.keys() - POOL_FIELDS, "不支持的路由字段")
    raw_nodes = patch.get("upstreams")
    _require(isinstance(raw_nodes, list) and raw_nodes, "每条路由至少需要一个上游")
    # A credential entered for a later node must not appear in an earlier node or a rule.
    credentials.update(n["api_key"].strip() for n in raw_nodes
                       if isinstance(n, dict) and isinstance(n.get("api_key"), str))
    _require_public([alias, {k: v for k, v in patch.items() if k != "upstreams"}], credentials)
    source = _nodes(original) if original else []
    seen, nodes, literals = set(), [], {}
    for index, raw in enumerate(raw_nodes):
        _require(isinstance(raw, dict) and not raw.keys() - _EDIT_FIELDS,
                 "请仅提交上游公开字段，不可指定环境变量")
        old = {}
        if "source_index" in raw:
            pos = raw["source_index"]
            _require(type(pos) is int and 0 <= pos < len(source) and pos not in seen,
                     "上游原始序号重复或无效，请刷新后重试")
            seen.add(pos)
            old = source[pos]
        node, keep_literal = _prepare_node(raw, old, environ=environ, private=private, reserved=reserved,
                                           credentials=credentials)
        if keep_literal:
            literals[index] = old["base_url"]
        nodes.append(node)

    pool = {k: v for k, v in original.items() if k in POOL_FIELDS} | patch | {"upstreams": nodes}
    result = bridge._normalize_routes_for_save(
        {alias: pool}, {}, env, master_key, old_models={}, allow_private_network=private,
    )[alias]
    for index, node in enumerate(result["upstreams"]):
        if index in literals:
            env.pop(node.pop("base_url_env"))
            node["base_url"] = literals[index]
        raw = raw_nodes[index]
        if "source_index" in raw:
            old = source[raw["source_index"]]
            # The legacy normalizer fills in a name and weight and lowercases provider.
            # Editing one field must not rename an existing unnamed node or rewrite metadata.
            for field in UPSTREAM_FIELDS - _ENV_FIELDS - {"base_url", "model"} - raw.keys():
                if field in old:
                    node[field] = old[field]
                else:
                    node.pop(field, None)
    if original:
        result = {k: v for k, v in result.items() if k in pool}
        if "upstreams" not in original and len(nodes) == 1:
            node = result.pop("upstreams")[0]
            result.update(node)
    return result


def _references(models):
    return {node[k] for route in models.values() for node in _nodes(route) for k in _ENV_FIELDS & node.keys()}


def _check_route_removal(cfg, alias):
    for group in cfg.get("route_groups", {}).values():
        _require(alias not in group["members"], "该路由正被路由组引用，请先调整组成员", 409)
    # "to" is a route destination. Match predicates and prefer_upstream are not.
    def targets(rules):
        return any(rule.get("to") == alias for rule in rules or ())

    _require(not targets(cfg.get("routing_rules")), "该路由正被全局路由规则引用，请先调整规则", 409)
    for source, route in cfg["models"].items():
        if source != alias:
            _require(not targets(route.get("rules")), "其他路由规则正指向此路由，请先调整规则", 409)
    for item in cfg.get("plugins", []):
        if not isinstance(item, dict) or item.get("enabled") is False:
            continue
        if item.get("type") == "model_rewrite":
            _require(not targets(item.get("rules")), "该路由正被模型改写规则引用，请先调整规则", 409)
        elif item.get("type") == "header_inject":
            # Removing the last alias from this list would silently broaden its scope to all routes.
            _require(alias not in (item.get("aliases") or ()), "该路由正被请求头插件引用，请先调整作用范围", 409)


def _apply_route(change, cfg, secrets_env, environ, master_key, before):
    alias = change.get("alias")
    action = change["action"]
    _require(isinstance(alias, str) and MODELS.fullmatch(alias) and not alias.startswith("auto/"),
             "路由别名无效或使用了保留的 auto/ 前缀")
    writing = action in {"create", "update"}
    _require(writing or action in {"pause", "resume", "delete"}, "无效的路由操作")
    _require(change.keys() == ({"kind", "action", "alias", "route"} if writing else {"kind", "action", "alias"}),
             "路由操作字段不完整或包含额外参数")
    _require("enabled_models_env" not in cfg, "已由环境变量控制启用路由，请在本机管理", 409)
    _require(cfg.get("secrets_env", "secrets.env") in {"secrets.env", "./secrets.env"},
             "使用自定义密钥文件的路由请在本机管理", 409)
    models = dict(cfg["models"])
    if action == "create":
        _require(alias not in models, "路由别名已存在", 409)
        _require(alias not in cfg.get("route_groups", {}), "同名路由组已存在，请更换别名", 409)
    else:
        _require(alias in models, "找不到指定路由", 404)
    env = dict(secrets_env)
    if writing:
        private = cfg.get("allow_private_network", False)
        _require(isinstance(private, bool), "私网访问配置无效")
        models[alias] = _build_route(
            alias, change["route"], models.get(alias, {}), env=env, environ=environ, master_key=master_key,
            private=private, reserved=before | env.keys() | environ.keys(),
            credentials=_credentials(cfg, secrets_env, environ, master_key),
        )
    elif action == "delete":
        _require(len(models) > 1, "必须保留至少一条模型路由", 409)
        _check_route_removal(cfg, alias)
        del models[alias]
    else:
        models[alias] = models[alias] | {"paused": action == "pause"}

    if "route_groups" in cfg:
        from .route_groups import validate

        try:
            validate(cfg["route_groups"], models)
        except ValueError:
            raise Fault(409, "请先调整引用这条路由的组，严格会话路由不能使用轮换策略") from None
    unused = {name for name in before - _references(models) if _OWN_ENV.fullmatch(name)}
    if unused:
        # A manually managed plugin may also reference a generated variable by name.
        manual = json.dumps(cfg.get("plugins", []))
        for name in unused:
            if name not in manual:
                env.pop(name, None)
    cfg["models"] = models
    secrets_env.clear()
    secrets_env.update(env)


def _apply_group(change, cfg, credentials):
    from .route_groups import validate

    _require("enabled_models_env" not in cfg, "启用的路由由环境变量管理，请在本机配置文件中修改", 409)
    _require(cfg.get("secrets_env", "secrets.env") in {"secrets.env", "./secrets.env"},
             "使用独立密钥文件时请在本机管理路由组", 409)
    alias, action = change.get("alias"), change["action"]
    editing = action in {"create", "update"}
    _require(action in {"create", "update", "delete", "pause", "resume"}, "无效的路由组操作")
    _require(change.keys() == ({"kind", "action", "alias", "group"} if editing else {"kind", "action", "alias"}),
             "路由组操作字段不完整或包含额外参数")
    _require_public(change, credentials)
    _require(isinstance(alias, str) and re.fullmatch(r"group/[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", alias),
             "路由组别名须为 group/ 加 1 至 64 个英文字母、数字、点、横线或下划线，并以字母或数字开头")
    models = cfg["models"]
    groups = validate(cfg.get("route_groups", {}), models)
    if action == "create":
        _require(alias not in models and alias not in groups, "该名称已被路由或路由组使用", 409)
        _require(len(groups) < 32, "最多可创建 32 个路由组")
    else:
        _require(alias in groups, "找不到指定路由组", 404)
    if editing:
        spec = change["group"]
        _require(isinstance(spec, dict) and spec.keys() == {"members", "strategy"},
                 "只需提供组成员和选择策略")
        _require(spec["strategy"] in ("order", "rotate"), "请选择按序或轮换")
        members = spec["members"]
        _require(isinstance(members, list) and 2 <= len(members) <= 16 and
                 all(isinstance(m, str) and m in models and not m.startswith("auto/") for m in members)
                 and len(set(members)) == len(members), "请选择 2 至 16 个不同的普通路由")
        _require(spec["strategy"] != "rotate" or all(models[m].get("stays") != "strict" for m in members),
                 "严格会话路由不能加入轮换组，请改用按序策略")
        groups[alias] = {**spec, "paused": groups.get(alias, {}).get("paused", False)}
    elif action == "delete":
        _check_route_removal(cfg, alias)
        del groups[alias]
    else:
        groups[alias]["paused"] = action == "pause"
    if groups:
        cfg["route_groups"] = validate(groups, models)
    else:
        cfg.pop("route_groups", None)


def apply_change(change, *, cfg, secrets_env, environ, master_key) -> None:
    """Apply an owner operation to the caller's locked copies; preserve all unrelated settings."""
    try:
        _require(isinstance(change, dict) and isinstance(change.get("action"), str), "需要指定变更操作")
        _require(isinstance(cfg, dict) and isinstance(cfg.get("models"), dict) and cfg["models"]
                 and isinstance(cfg.get("plugins", []), list), "网关尚未初始化或配置已损坏", 409)
        _require(all(isinstance(alias, str) and MODELS.fullmatch(alias) for alias in cfg["models"]),
                 "已有路由的别名无效，请先在本机检查", 409)
        _require(all(isinstance(p, str) or isinstance(p, dict) and isinstance(p.get("type"), str)
                     for p in cfg.get("plugins", [])), "已有插件配置损坏，请先在本机检查", 409)
        before = _references(cfg["models"])
        json.dumps(change, allow_nan=False, ensure_ascii=False).encode("utf-8")
        if change.get("kind") == "route":
            _apply_route(change, cfg, secrets_env, environ, master_key, before)
        elif change.get("kind") == "group":
            _apply_group(change, cfg, _credentials(cfg, secrets_env, environ, master_key))
        elif change.get("kind") == "plugin":
            _apply_plugin(change, cfg, _credentials(cfg, secrets_env, environ, master_key))
        else:
            raise Fault(400, "不支持的变更类型")
    except (TypeError, ValueError, OverflowError, AttributeError, RecursionError):
        raise Fault(400, "变更参数或原始配置格式无效") from None
