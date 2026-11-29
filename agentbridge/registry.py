"""Share model cards and role bindings through a local JSON registry."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from .protocol import _load_json


_CLI_EXECUTABLES = {"agy_cli": "agy", "codex_cli": "codex"}
CLI_PROVIDERS = frozenset(_CLI_EXECUTABLES)
PROVIDERS = CLI_PROVIDERS | {"openai_compat", "ollama"}
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SECRET_FIELDS = {"api_key", "api-key", "apikey"}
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


def default_registry_path() -> Path:
    configured = os.environ.get("AGENTBRIDGE_REGISTRY")
    return Path(configured) if configured else Path.home() / ".agentbridge" / "registry.json"


def _text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _object(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _identifier(value, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase ASCII identifier")
    return value


def _validate_base_url(value: str) -> None:
    try:
        url = urlsplit(value)
        url.port  # Validate an explicitly supplied port.
        valid = (url.scheme in {"http", "https"} and url.hostname
                 and url.username is None and url.password is None
                 and not url.query and not url.fragment and "\\" not in value
                 and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("base_url must be an HTTP or HTTPS URL without credentials, a query, or a fragment")


def _card_secrets(card: dict) -> set[str]:
    raw = card.get("api_key")
    env_name = card.get("api_key_env")
    env_value = os.environ.get(env_name) if isinstance(env_name, str) else None
    return {value for value in (raw, env_value) if isinstance(value, str) and value}


def _secret_pattern(secrets: set[str]) -> re.Pattern | None:
    if secrets:
        # Provider output can contain the literal key or a copy escaped inside JSON.
        escaped = {json.dumps(secret, ensure_ascii=ascii_only)[1:-1]
                   for secret in secrets for ascii_only in (False, True)}
        variants = sorted(secrets | escaped, key=lambda secret: (-len(secret), secret))
        return re.compile("|".join(re.escape(secret) for secret in variants))
    return None


def _redact(value, pattern: re.Pattern | None, *, redact_keys=True):
    if isinstance(value, dict):
        return {
            (key if not redact_keys or key in {"api_key_env", "has_api_key"} else _redact(key, pattern)):
            _redact(item, pattern, redact_keys=redact_keys)
            for key, item in value.items()
            if not isinstance(key, str) or key.casefold() not in _SECRET_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item, pattern, redact_keys=redact_keys) for item in value]
    if isinstance(value, str) and pattern:
        return pattern.sub("[redacted]", value)
    return value


def _redact_card(card: dict, pattern: re.Pattern | None) -> dict:
    safe = {key: _redact(value, pattern) for key, value in card.items()
            if not isinstance(key, str) or key.casefold() not in _SECRET_FIELDS}
    safe["has_api_key"] = bool(card.get("api_key"))
    return safe


def redact_card(card: dict) -> dict:
    """Copy displayable card fields and indicate whether a raw API key is stored."""
    return _redact_card(card, _secret_pattern(_card_secrets(card)))


@contextmanager
def _write_lock(path: Path):
    # Keep the lock's identity stable while os.replace swaps the registry file.
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b", buffering=0) as stream:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("registry is already locked or inaccessible") from exc
        yield


class ModelRegistry:
    """An editable registry snapshot. Call save() to publish changes atomically."""

    redact_card = staticmethod(redact_card)

    def __init__(self, path: Path | str | None = None):
        self.path = (Path(path) if path is not None else default_registry_path()).absolute()
        self._cards: dict[str, dict] = {}
        self._bindings: dict[str, dict] = {}
        self._profiles: dict[str, dict[str, dict]] = {}
        self._project_overrides: dict[str, dict[str, dict]] = {}
        self._active_profile: str | None = None
        self._revision: bytes | None = None

    @property
    def active_profile(self) -> str | None:
        return self._active_profile

    @property
    def bindings(self) -> dict:
        return deepcopy(self._bindings)

    @property
    def profiles(self) -> dict:
        return deepcopy(self._profiles)

    @property
    def project_overrides(self) -> dict:
        return deepcopy(self._project_overrides)

    def _known_secrets(self) -> set[str]:
        return {secret for card in self._cards.values() for secret in _card_secrets(card)}

    def contains_secret(self, text: str) -> bool:
        pattern = _secret_pattern(self._known_secrets())
        return pattern is not None and pattern.search(text) is not None

    def redact_secrets(self, value, *, redact_keys=True):
        """Remove credential fields and echoes of registered secrets from JSON-like output."""
        return _redact(value, _secret_pattern(self._known_secrets()), redact_keys=redact_keys)

    @staticmethod
    def _resolved_card(card: dict) -> dict:
        resolved = card.copy()
        binary = _CLI_EXECUTABLES.get(card["provider"])
        if binary is not None and resolved.get("executable") is None:
            resolved["executable"] = shutil.which(binary) or binary
        return resolved

    def get_card(self, card_id: str, *, redacted: bool = True) -> dict:
        card_id = _text(card_id, "card_id")
        if card_id not in self._cards:
            raise ValueError(f"unknown model card: {self.redact_secrets(card_id)}")
        card = self._resolved_card(self._cards[card_id])
        return _redact_card(card, _secret_pattern(self._known_secrets())) if redacted else card

    def list_cards(self, redacted: bool = True) -> list[dict]:
        cards = [self._resolved_card(card) for card in self._cards.values()]
        if not redacted:
            return cards
        pattern = _secret_pattern(self._known_secrets())
        return [_redact_card(card, pattern) for card in cards]

    def upsert_card(self, card: dict) -> dict:
        """Add or update a card and return its redacted view."""
        card_id = self._store_card(card)
        return self.get_card(card_id)

    def _store_card(self, card: dict) -> str:
        card = _object(card, "model card")
        if card.keys() - (_CARD_FIELDS | {"has_api_key"}):
            raise ValueError("unrecognized model card field")
        card_id = _text(card.get("id"), "id")
        previous = self._cards.get(card_id, {})
        record = {**previous, **card}
        record.pop("has_api_key", None)
        for field in ("name", "provider", "model_id"):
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
        if provider not in CLI_PROVIDERS and base_url is None:
            raise ValueError(f"base_url is required for {provider}")
        if base_url is not None:
            _validate_base_url(base_url)
        env_name = record.get("api_key_env")
        if env_name is not None and not _ENV_NAME.fullmatch(env_name):
            raise ValueError("api_key_env must be an environment variable name")
        secret = record.get("api_key")
        if secret is None:
            if "api_key" in previous:
                record["api_key"] = previous["api_key"]
            else:
                record.pop("api_key", None)
        elif not isinstance(secret, str):
            raise ValueError("api_key must be a string or null")
        if record.get("default_effort") is not None:
            _identifier(record["default_effort"], "default_effort")
        timeout = record.setdefault("timeout_s", 300)
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("timeout_s must be a positive integer")
        self._cards[card_id] = record
        return card_id

    def delete_card(self, card_id: str) -> None:
        self.get_card(card_id, redacted=False)
        for group in (self._bindings, *self._profiles.values(), *self._project_overrides.values()):
            if any(binding["card_id"] == card_id for binding in group.values()):
                raise ValueError(f"card is still bound to a role: {self.redact_secrets(card_id)}")
        del self._cards[card_id]

    def _binding(self, card_id: str, effort: str | None) -> dict:
        card_id = _text(card_id, "card_id")
        if card_id not in self._cards:
            raise ValueError(f"unknown model card: {self.redact_secrets(card_id)}")
        binding = {"card_id": card_id}
        if effort is not None:
            binding["effort"] = _identifier(effort, "effort")
        return binding

    def bind_role(self, role: str, card_id: str, *, effort: str | None = None,
                  project_id: str | None = None) -> dict:
        role = _identifier(role, "role")
        binding = self._binding(card_id, effort)
        target = (self._bindings if project_id is None else
                  self._project_overrides.setdefault(_text(project_id, "project_id"), {}))
        target[role] = binding
        return binding.copy()

    def _normalized_bindings(self, bindings: dict) -> dict:
        result = {}
        for role, entry in _object(bindings, "bindings").items():
            _identifier(role, "role")
            entry = _object(entry, "role binding")
            if entry.keys() - {"card_id", "effort"}:
                raise ValueError("role bindings accept card_id and effort")
            result[role] = self._binding(entry.get("card_id"), entry.get("effort"))
        return result

    def save_profile(self, name: str, bindings: dict) -> dict:
        name = _text(name, "profile name")
        self._profiles[name] = self._normalized_bindings(bindings)
        return deepcopy(self._profiles[name])

    def _profile(self, name: str) -> dict:
        name = _text(name, "profile name")
        if name not in self._profiles:
            raise ValueError(f"unknown model profile: {self.redact_secrets(name)}")
        return self._profiles[name]

    def activate_profile(self, name: str) -> dict:
        self._bindings.update(deepcopy(self._profile(name)))
        self._active_profile = name
        return {"active_profile": name}

    def resolve_role(self, role: str, *, project_id: str | None = None, profile: str | None = None,
                     card_override: str | None = None, effort_override: str | None = None) -> dict:
        """Resolve card and effort in precedence order. The internal card may contain credentials."""
        role = _identifier(role, "role")
        project = {} if project_id is None else self._project_overrides.get(_text(project_id, "project_id"), {})
        named = {} if profile is None else self._profile(profile)
        candidates = (
            ("explicit", {"card_id": card_override, "effort": effort_override}),
            ("project_override", project.get(role, {})),
            ("profile", named.get(role, {})),
            ("global", self._bindings.get(role, {})),
        )
        for source, binding in candidates:
            if binding.get("card_id") is not None:
                card = self.get_card(binding["card_id"], redacted=False)
                break
        else:
            raise ValueError(f"no model card binding for role: {self.redact_secrets(role)}")
        effort = effort_override
        if effort is None:
            # An inherited effort describes the card bound at that layer.
            effort = next((binding["effort"] for _, binding in candidates
                           if binding.get("card_id") == card["id"] and binding.get("effort") is not None),
                          card.get("default_effort"))
        if effort is not None:
            _identifier(effort, "effort")
        return {
            "role": role, "card_id": card["id"], "provider": card["provider"], "model_id": card["model_id"],
            "executable": card.get("executable"), "effort": effort, "timeout_s": card["timeout_s"],
            "card": card, "card_redacted": _redact_card(card, _secret_pattern(self._known_secrets())),
            "source": source,
        }

    @classmethod
    def load(cls, path: Path | str | None = None) -> "ModelRegistry":
        registry = cls(path)
        content = registry.path.read_bytes()
        try:
            state = _load_json(content.decode("utf-8-sig"))
        except ValueError:
            raise ValueError("registry must contain valid UTF-8 JSON without duplicate keys") from None
        state = _object(state, "registry")
        version = state.get("schema_version", 1)
        if type(version) is not int or version != 1:
            raise ValueError("unsupported registry schema_version")
        cards = state.get("cards", [])
        if not isinstance(cards, list):
            raise ValueError("registry cards must be an array")
        for card in cards:
            card_id = _text(_object(card, "model card").get("id"), "id")
            if card_id in registry._cards:
                raise ValueError("duplicate model card ID")
            registry._store_card(card)
        registry._bindings = registry._normalized_bindings(state.get("bindings", {}))
        for name, bindings in _object(state.get("profiles", {}), "profiles").items():
            registry.save_profile(name, bindings)
        for project_id, bindings in _object(state.get("project_overrides", {}), "project_overrides").items():
            registry._project_overrides[_text(project_id, "project_id")] = registry._normalized_bindings(bindings)
        active_profile = state.get("active_profile")
        if active_profile is not None:
            registry._profile(active_profile)
            registry._active_profile = active_profile
        registry._revision = sha256(content).digest()
        return registry

    def save(self) -> None:
        state = {
            "schema_version": 1, "cards": list(self._cards.values()), "bindings": self._bindings,
            "profiles": self._profiles, "active_profile": self.active_profile,
            "project_overrides": self._project_overrides,
        }
        content = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock(self.path):
            try:
                revision = sha256(self.path.read_bytes()).digest()
            except FileNotFoundError:
                revision = None
            if revision != self._revision:
                raise ValueError("registry changed on disk; reload before saving")
            temporary = None
            try:
                with NamedTemporaryFile(mode="wb", dir=self.path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            self._revision = sha256(content).digest()

    def export_for_zotero_config(self, *, project_id: str | None = "zotero_intro_lib") -> dict:
        """Export redacted role settings for the Zotero model router."""
        project = {} if project_id is None else self._project_overrides.get(_text(project_id, "project_id"), {})
        settings = {}
        for role in ("planner", "extractor", "screen"):
            if role not in project and role not in self._bindings:
                continue
            selection = self.resolve_role(role, project_id=project_id)
            card = selection["card_redacted"]
            provider = card["provider"]
            settings[role] = {
                "backend": _CLI_EXECUTABLES.get(provider, provider), "provider": provider,
                "executable": card.get("executable"), "model": card["model_id"], "card_id": card["id"],
                "effort": selection["effort"], "timeout_s": card["timeout_s"],
                "base_url": card.get("base_url"), "api_key_env": card.get("api_key_env"),
                "has_api_key": card["has_api_key"],
            }
        return self.redact_secrets(settings)

    def export_for_workbench_cards(self) -> list[dict]:
        """Export redacted cards with the Workbench defaults and aliases."""
        cards = self.list_cards()
        for card in cards:
            card["effort"] = card.get("default_effort")
            card["default_timeout_s"] = card["timeout_s"]
            card["sandbox_mode"] = card["default_sandbox_mode"] = "read-only"
        return cards


def seed_default_registry(path: Path | str | None = None) -> ModelRegistry:
    """Fill missing defaults and leave user-defined cards and bindings in place."""
    try:
        registry = ModelRegistry.load(path)
    except FileNotFoundError:
        registry = ModelRegistry(path)
    changed = False
    for card_id, name, provider, model_id, effort in _DEFAULT_CARDS:
        if card_id not in registry._cards:
            registry.upsert_card({"id": card_id, "name": name, "provider": provider,
                                  "model_id": model_id, "default_effort": effort})
            changed = True
    for role, card_id in _DEFAULT_BINDINGS.items():
        if role not in registry._bindings:
            registry.bind_role(role, card_id)
            changed = True
    if "legacy" not in registry._profiles:
        legacy = {role: {"card_id": card_id} for role, card_id in _DEFAULT_BINDINGS.items()}
        for role in ("executor", "scientist"):
            legacy[role]["effort"] = "high"
        registry.save_profile("legacy", legacy)
        changed = True
    if changed:
        registry.save()
    return registry
