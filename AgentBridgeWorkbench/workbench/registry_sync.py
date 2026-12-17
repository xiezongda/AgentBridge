"""Read and publish the schema-v1 model registry shared by local applications."""

from argparse import ArgumentParser
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit

from .models import EFFORTS, PROVIDERS, resolve_cli_executable


_CLI_COMMANDS = {"agy_cli": "agy", "codex_cli": "codex"}
_CARD_FIELDS = {
    "id", "name", "provider", "model_id", "executable", "base_url", "api_key_env",
    "api_key", "default_effort", "timeout_s",
}
_DEFAULT_CARDS = (
    ("neon", "Neon", "agy_cli", "gemini-4-neon-high", None),
    ("sol", "Sol", "codex_cli", "gpt-6.2-sol", "high"),
    ("astra", "Astra", "codex_cli", "gpt-6.2-astra", "high"),
)
_DEFAULT_BINDINGS = {
    "coordinator": "neon", "executor": "sol", "scientist": "astra",
    "planner": "neon", "extractor": "sol", "screen": "sol", "reviewer": "astra",
}
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMERIC = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_NUMERIC_TOKEN = re.compile(rf"(?<![\w.]){_NUMERIC.pattern}(?![\w.])")
_JSON_ESCAPE = re.compile(r'\\(?:u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|["\\/bfnrt])')
_SECRET_FIELDS = {"apikey", "authorization", "accesskey", "clientsecret", "accesstoken", "refreshtoken"}
_MASK = "[redacted]"


class SafeArgumentParser(ArgumentParser):
    """Report invalid launch arguments without printing credential-like inputs."""

    def error(self, message):
        super().error("invalid arguments; use --help for accepted options")


def default_registry_path():
    configured = os.environ.get("AGENTBRIDGE_REGISTRY")
    return Path(configured) if configured else Path.home() / ".agentbridge" / "registry.json"


def mcp_config_snippet():
    """Return a client-neutral launch template that can be shared across machines."""
    return {"mcpServers": {"agentbridge-workbench": {
        "command": "python", "args": ["-B", "<WORKBENCH_DIR>/mcp_server.py"],
    }}}


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _object(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _identifier(value, field):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase ASCII identifier")
    return value


def _validate_url(value):
    try:
        url = urlsplit(value)
        url.port  # Validate an explicitly supplied port.
        valid = (
            url.scheme in {"http", "https"} and url.hostname
            and url.username is None and url.password is None and not url.query
            and not url.fragment and "\\" not in value
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("base_url must be an HTTP or HTTPS URL without credentials, a query, or a fragment")


def _credential_placeholder(value):
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    token = value.strip().lower()
    masks = {"[redacted]", "<redacted>", "redacted", "[masked]", "<masked>"}
    return not token or token in masks or not token.strip("*•●…")


def _card_record(card, previous=None):
    card = _object(card, "model card")
    if card.keys() - (_CARD_FIELDS | {"has_api_key"}):
        raise ValueError("unrecognized model card field")
    previous = previous or {}
    record = {**previous, **card}
    record.pop("has_api_key", None)
    for field in ("id", "name", "provider", "model_id"):
        _text(record.get(field), field)
    provider = record["provider"]
    if provider not in PROVIDERS:
        raise ValueError("unsupported provider; choose agy_cli, codex_cli, openai_compat, or ollama")
    if previous and provider != previous["provider"]:
        for field in ("executable", "base_url"):
            if field not in card:
                record.pop(field, None)
    for field in ("executable", "base_url", "api_key_env"):
        if record.get(field) is not None:
            _text(record[field], field)
    base_url = record.get("base_url")
    if provider not in _CLI_COMMANDS and base_url is None:
        raise ValueError(f"base_url is required for {provider}")
    if base_url is not None:
        _validate_url(base_url)
    env_name = record.get("api_key_env")
    if env_name is not None and not _ENV_NAME.fullmatch(env_name):
        raise ValueError("api_key_env must be an environment variable name")
    secret = record.get("api_key")
    if "api_key" in card and _credential_placeholder(secret):
        if "api_key" in previous:
            record["api_key"] = previous["api_key"]
        else:
            record.pop("api_key", None)
    elif secret is not None and not isinstance(secret, str):
        raise ValueError("api_key must be a string or null")
    if record.get("default_effort") is not None:
        _identifier(record["default_effort"], "default_effort")
    timeout = record.setdefault("timeout_s", 300)
    if type(timeout) is not int or timeout < 1:
        raise ValueError("timeout_s must be a positive integer")
    return record


def _binding(cards, card_id, effort):
    _text(card_id, "card_id")
    if card_id not in cards:
        raise ValueError("unknown model card")
    binding = {"card_id": card_id}
    if effort is not None:
        binding["effort"] = _identifier(effort, "effort")
    return binding


def _workbench_catalog(shared_cards, workbench_cards):
    """Use Model Library defaults where a local card exists, retaining shared identity."""
    catalog = {card["id"]: card for card in shared_cards}
    for card in workbench_cards:
        card_id = card["id"]
        if card_id in catalog:
            catalog[card_id] = {
                **catalog[card_id], "timeout_s": card["timeout_s"], "default_effort": card["default_effort"],
            }
        else:
            catalog[card_id] = {field: card[field] for field in _CARD_FIELDS if field in card}
    return catalog


def _bindings(cards, entries):
    bindings = {}
    for role, entry in _object(entries, "bindings").items():
        _identifier(role, "role")
        entry = _object(entry, "role binding")
        if entry.keys() - {"card_id", "effort"}:
            raise ValueError("role bindings accept card_id and effort")
        bindings[role] = _binding(cards, entry.get("card_id"), entry.get("effort"))
    return bindings


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_json_constant(_):
    raise ValueError("invalid JSON constant")


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_json_constant)
    except ValueError:
        raise ValueError("registry must contain valid UTF-8 JSON without duplicate keys") from None


def _registry_state(value):
    state = _object(value, "registry")
    version = state.get("schema_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError("unsupported registry schema_version")
    cards = state.get("cards", [])
    if not isinstance(cards, list):
        raise ValueError("registry cards must be an array")
    catalog = {}
    for value in cards:
        # Existing schema-v1 records may legitimately contain null or empty credentials.
        card = _card_record(value, previous=value if isinstance(value, dict) else None)
        if card["id"] in catalog:
            raise ValueError("duplicate model card ID")
        catalog[card["id"]] = card
    bindings = _bindings(catalog, state.get("bindings", {}))
    profiles = {
        _text(name, "profile name"): _bindings(catalog, entries)
        for name, entries in _object(state.get("profiles", {}), "profiles").items()
    }
    projects = {
        _text(project, "project_id"): _bindings(catalog, entries)
        for project, entries in _object(state.get("project_overrides", {}), "project_overrides").items()
    }
    profile = state.get("active_profile")
    if profile is not None and _text(profile, "profile name") not in profiles:
        raise ValueError("unknown model profile")
    return {"schema_version": 1, "cards": list(catalog.values()), "bindings": bindings,
            "profiles": profiles, "active_profile": profile, "project_overrides": projects}


def _seed():
    cards = [{"id": card_id, "name": name, "provider": provider, "model_id": model,
              "default_effort": effort, "timeout_s": 300}
             for card_id, name, provider, model, effort in _DEFAULT_CARDS]
    bindings = {role: {"card_id": card_id} for role, card_id in _DEFAULT_BINDINGS.items()}
    legacy = deepcopy(bindings)
    for role in ("executor", "scientist"):
        legacy[role]["effort"] = "high"
    return {"schema_version": 1, "cards": cards, "bindings": bindings,
            "profiles": {"legacy": legacy}, "active_profile": None, "project_overrides": {}}


@contextmanager
def _write_lock(path):
    """Share the same stable lock file as AgentBridge on POSIX and Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b", buffering=0) as stream:
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise ValueError("registry is already locked or inaccessible") from exc
                time.sleep(0.02)
        yield


def _atomic_write(path, state):
    data = (json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # A Windows reader may briefly have the previous file open.
                if os.name != "nt" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _secret_field(key):
    return isinstance(key, str) and re.sub(r"[\s_-]+", "", key.casefold()) in _SECRET_FIELDS


def _card_secrets(cards):
    if isinstance(cards, dict):
        cards = cards.values()
    secrets = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        secret = card.get("api_key")
        if type(secret) in {int, float}:
            secret = str(secret)
        env_name = card.get("api_key_env")
        env_value = os.environ.get(env_name) if isinstance(env_name, str) else None
        secrets.update(value for value in (secret, env_value) if isinstance(value, str) and value)
    return secrets


def _decimal(value):
    try:
        return Decimal(value)
    except (ValueError, InvalidOperation):
        return None


def _escaped_text_view(text, positions):
    """Decode embedded JSON escapes while tracking their span in the original string."""
    fragments = []
    spans = []
    cursor = 0
    for match in _JSON_ESCAPE.finditer(text):
        start, end = match.span()
        fragments.extend((text[cursor:start], json.loads(f'"{match[0]}"')))
        spans.extend(positions[cursor:start])
        spans.append((positions[start][0], positions[end - 1][1]))
        cursor = end
    if cursor == 0:
        return text, positions
    fragments.append(text[cursor:])
    spans.extend(positions[cursor:])
    return "".join(fragments), spans


class _Redactor:
    def __init__(self, secrets):
        self.pattern = None
        self.numbers = {_decimal(secret) for secret in secrets if _NUMERIC.fullmatch(secret)} - {None}
        if secrets:
            ordered = sorted(secrets, key=lambda secret: (-len(secret), secret))
            self.pattern = re.compile("|".join(re.escape(secret) for secret in ordered))
        self.mask = next(mask for mask in (_MASK, "***", "") if not self.pattern or not self.pattern.search(mask))

    def _matches(self, text):
        if self.pattern:
            yield from (match.span() for match in self.pattern.finditer(text))
        if self.numbers:
            yield from (match.span() for match in _NUMERIC_TOKEN.finditer(text)
                        if _decimal(match[0]) in self.numbers)

    def _redact_text(self, text):
        matches = list(self._matches(text))
        if "\\" in text and (self.pattern or self.numbers):
            view = text
            spans = [(index, index + 1) for index in range(len(text))]
            # The second pass handles JSON strings nested in an encoded message.
            for _ in range(2):
                decoded, spans = _escaped_text_view(view, spans)
                if decoded == view:
                    break
                matches.extend((spans[start][0], spans[end - 1][1]) for start, end in self._matches(decoded))
                view = decoded
        if not matches:
            return text
        replacements = []
        for start, end in sorted(matches):
            if replacements and start < replacements[-1][1]:
                start, end = replacements[-1][0], max(end, replacements.pop()[1])
            replacements.append((start, end))
        fragments = []
        cursor = 0
        for start, end in replacements:
            fragments.extend((text[cursor:start], self.mask))
            cursor = end
        fragments.append(text[cursor:])
        return "".join(fragments)

    def __call__(self, value, *, redact_keys=True):
        if isinstance(value, dict):
            return {
                (self(key) if redact_keys else key): self(item, redact_keys=redact_keys)
                for key, item in value.items() if not _secret_field(key)
            }
        if isinstance(value, (list, tuple)):
            return [self(item, redact_keys=redact_keys) for item in value]
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if isinstance(value, str):
            return self._redact_text(value)
        if type(value) in {int, float} and self.numbers and _decimal(str(value)) in self.numbers:
            return self.mask
        return value


def _display_card(card, redactor):
    return {**redactor(card, redact_keys=False), "has_api_key": bool(card.get("api_key"))}


def _resolved_card(card):
    record = card.copy()
    if record["provider"] in _CLI_COMMANDS:
        record["executable"] = resolve_cli_executable(record["provider"], record.get("executable"))
    return record


class SharedRegistryBridge:
    """Re-read each operation so role changes are visible across local processes."""

    def __init__(self, registry_path: Path | None = None):
        self.path = Path(registry_path if registry_path is not None else default_registry_path()).expanduser().absolute()
        self.registry_path = self.path

    def _read(self):
        return _registry_state(_read_json(self.path))

    def _load(self):
        try:
            return self._read()
        except FileNotFoundError:
            with _write_lock(self.path):
                try:
                    return self._read()
                except FileNotFoundError:
                    state = _seed()
                    _atomic_write(self.path, state)
                    return state

    def _update(self, change):
        with _write_lock(self.path):
            try:
                state = self._read()
            except FileNotFoundError:
                state = _seed()
            result = change(state)
            _atomic_write(self.path, state)
            return result, state

    def redact_secrets(self, value, *, redact_keys=True, extra_cards=()):
        """Sanitize output without creating a registry or modifying the input."""
        try:
            raw = _read_json(self.path)
        except (OSError, ValueError):
            raw = {}
        cards = raw.get("cards", []) if isinstance(raw, dict) else []
        known = _card_secrets(cards if isinstance(cards, (list, dict)) else ())
        return _Redactor(known | _card_secrets(extra_cards))(value, redact_keys=redact_keys)

    def load_or_seed(self):
        return self.snapshot()

    def snapshot(self, redacted=True):
        return self._snapshot(self._load(), redacted=redacted)

    def workbench_snapshot(self, cards):
        state = self._load()
        snapshot = self._snapshot(state)
        catalog = list(_workbench_catalog(state["cards"], cards).values())
        redact = _Redactor(_card_secrets(catalog))
        snapshot["workbench_cards"] = [_display_card(_resolved_card(card), redact) for card in catalog]
        return snapshot

    def _snapshot(self, state, *, redacted=True):
        snapshot = {**state, "registry_path": str(self.path), "exists": True,
                    "mcp_config_snippet": mcp_config_snippet()}
        if not redacted:
            return deepcopy(snapshot)
        redact = _Redactor(_card_secrets(state["cards"]))
        snapshot = {field: redact(value) for field, value in snapshot.items() if field != "cards"}
        snapshot["cards"] = [_display_card(_resolved_card(card), redact) for card in state["cards"]]
        return snapshot

    def upsert_card(self, card):
        card = _object(card, "model card")
        card_id = _text(card.get("id"), "id")

        def change(state):
            catalog = {item["id"]: item for item in state["cards"]}
            record = _card_record(card, previous=catalog.get(card_id))
            catalog[card_id] = record
            state["cards"] = list(catalog.values())
            return record

        result, state = self._update(change)
        return _display_card(_resolved_card(result), _Redactor(_card_secrets(state["cards"])))

    def publish_workbench_card(self, card, changes=None):
        """Publish normalized Model Library edits while preserving untouched shared fields."""
        card_id = card["id"]

        def change(state):
            catalog = {item["id"]: item for item in state["cards"]}
            previous = catalog.get(card_id)
            fields = _CARD_FIELDS & card.keys()
            if previous is not None and changes is not None:
                edited = set(changes)
                if "effort" in edited:
                    edited.add("default_effort")
                if "default_timeout_s" in edited:
                    edited.add("timeout_s")
                if _credential_placeholder(changes.get("api_key")):
                    edited.discard("api_key")
                fields &= edited | {"id"}
            catalog[card_id] = _card_record({key: card[key] for key in fields}, previous=previous)
            state["cards"] = list(catalog.values())

        self._update(change)

    def bind_role(self, role, card_id, *, effort=None, project_id=None):
        _identifier(role, "role")
        if project_id is not None:
            _text(project_id, "project_id")

        def change(state):
            binding = _binding({item["id"] for item in state["cards"]}, card_id, effort)
            target = state["bindings"] if project_id is None else state["project_overrides"].setdefault(project_id, {})
            target[role] = binding
            return binding

        result, state = self._update(change)
        return _Redactor(_card_secrets(state["cards"]))(result, redact_keys=False)

    def bind_project_roles(self, project_id, role_overrides):
        _text(project_id, "project_id")

        def change(state):
            catalog = {item["id"]: item for item in state["cards"]}
            bindings = _bindings(catalog, role_overrides)
            state["project_overrides"].setdefault(project_id, {}).update(bindings)
            return bindings

        result, state = self._update(change)
        return _Redactor(_card_secrets(state["cards"]))(result)

    def _apply_profile(self, name, bindings=None, *, activate):
        _text(name, "profile name")

        def change(state):
            if bindings is not None:
                state["profiles"][name] = _bindings({item["id"] for item in state["cards"]}, bindings)
            if name not in state["profiles"]:
                raise ValueError("unknown model profile")
            if activate:
                state["active_profile"] = name
                return {"active_profile": name}
            return state["profiles"][name]

        result, state = self._update(change)
        return _Redactor(_card_secrets(state["cards"]))(result)

    def activate_profile(self, name, *, bindings=None):
        return self._apply_profile(name, bindings, activate=True)

    def save_profile(self, name, bindings):
        _object(bindings, "bindings")
        return self._apply_profile(name, bindings, activate=False)

    def resolve_role(self, role, *, project_id=None, card_override=None, effort_override=None, profile=None,
                     workbench_cards=(), include_role_card=False):
        """Return effective settings and the internal adapter card with its credentials."""
        if role is not None:
            _identifier(role, "role")
        state = self._load()
        catalog = _workbench_catalog(state["cards"], workbench_cards)
        project = {} if role is None or project_id is None else state["project_overrides"].get(
            _text(project_id, "project_id"), {},
        )
        if profile is None:
            profile = state["active_profile"]
        named = {} if role is None or profile is None else state["profiles"].get(_text(profile, "profile name"))
        if named is None:
            raise ValueError("unknown model profile")
        role_source, binding = "model_card", {}
        for scope, bindings in (("project_override", project), ("profile", named), ("global", state["bindings"])):
            if role in bindings:
                role_source, binding = scope, bindings[role]
                break
        if card_override is not None:
            card_id = _binding(catalog, card_override, None)["card_id"]
            source = "explicit"
        elif binding:
            card_id, source = binding["card_id"], role_source
        else:
            raise ValueError("no model card binding for role")
        card = _resolved_card(catalog[card_id])
        if effort_override is not None:
            effort, effort_source = effort_override, "explicit"
            _identifier(effort, "effort")
        elif "effort" in binding:
            effort, effort_source = binding["effort"], role_source
        else:
            effort, effort_source = card.get("default_effort"), "model_card"
        return {"role": role, "card_id": card_id, "provider": card["provider"], "model_id": card["model_id"],
                "executable": card.get("executable"), "effort": effort, "timeout_s": card["timeout_s"],
                "card": card, "card_redacted": _display_card(card, _Redactor(_card_secrets(catalog.values()))),
                "source": source, "effort_source": effort_source,
                **({"role_card_id": binding.get("card_id")} if include_role_card else {})}

    def sync_with_workbench_store(self, store):
        """Publish local-only cards and use shared settings when an ID exists on both sides."""
        local = {card["id"]: card for card in store.list_model_cards()}

        def change(state):
            catalog = {item["id"]: item for item in state["cards"]}
            for card_id, card in local.items():
                if card_id not in catalog:
                    catalog[card_id] = _card_record({field: card[field] for field in _CARD_FIELDS if field in card})
                elif not catalog[card_id].get("api_key") and not _credential_placeholder(card.get("api_key")):
                    catalog[card_id]["api_key"] = card["api_key"]
            state["cards"] = list(catalog.values())

        _, state = self._update(change)
        for card in state["cards"]:
            card_id = card["id"]
            current = store.get_model_card(card_id)
            # Persist the configured source, not today's version directory.
            record = card.copy()
            if record["provider"] in _CLI_COMMANDS:
                record.setdefault("executable", None)
            if record.get("default_effort") not in EFFORTS:
                record["default_effort"] = current["effort"] if current is not None else "high"
            if _credential_placeholder(record.get("api_key")):
                record.pop("api_key", None)
            if current is None:
                store.create_model_card(record)
            else:
                store.update_model_card(card_id, record)
        return self._snapshot(state)
