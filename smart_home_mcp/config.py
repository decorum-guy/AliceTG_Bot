from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ENTITY = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_]+\Z")
PATTERN = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_*]+\Z")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
ENV_NAME = re.compile(r"SMART_HOME_[A-Z0-9_]+\Z")
SAFE_ATTRIBUTES = frozenset({
    "friendly_name", "unit_of_measurement", "device_class", "state_class", "icon",
    "current_temperature", "temperature", "humidity", "brightness", "volume_level",
    "is_volume_muted", "hvac_action", "hvac_mode", "supported_features",
})
ALLOWED_ACTIONS = {
    "switch": {"turn_on", "turn_off"},
    "light": {"turn_on", "turn_off"},
    "fan": {"turn_on", "turn_off"},
    "media_player": {"media_play", "media_pause", "media_stop", "volume_set"},
}


def checked_url(value: str, *, public: bool = False) -> str:
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("Invalid configured URL") from None
    if (parts.scheme not in ({"https"} if public else {"http", "https"})
            or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or any(c.isspace() for c in value)):
        raise ValueError("URL must have an explicit host and no credentials, query or fragment")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid URL port")
    return value.rstrip("/")


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CoffeeConfig(ConfigModel):
    switch: str = "switch.kofemashina"
    power: str = "sensor.kofemashina_potrebliaemaia_moshchnost"
    current: str = "sensor.kofemashina_potreblenie_toka"
    voltage: str = "sensor.kofemashina_tekushchee_napriazhenie"
    threshold_w: float = Field(default=500.0, gt=0, le=10000, allow_inf_nan=False)

    @field_validator("switch", "power", "current", "voltage")
    @classmethod
    def valid_entity(cls, value: str) -> str:
        if not ENTITY.fullmatch(value):
            raise ValueError("Invalid coffee entity ID")
        return value


class ServiceConfig(ConfigModel):
    label: str = Field(min_length=1, max_length=80)
    url_env: str
    token_env: str | None = None
    auth_header: str = "Authorization"
    auth_scheme: Literal["bearer", "raw"] = "bearer"
    # Explicit projections keep upstream URLs, logs and other fields private.
    fields: list[str] = Field(default_factory=lambda: ["status"], max_length=20)

    @field_validator("url_env", "token_env")
    @classmethod
    def valid_env_name(cls, value: str | None) -> str | None:
        if value is not None and not ENV_NAME.fullmatch(value):
            raise ValueError("Service variables must use the SMART_HOME_ prefix")
        return value

    @field_validator("auth_header")
    @classmethod
    def valid_header(cls, value: str) -> str:
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", value)
                or value.lower() in {"host", "cookie", "content-length", "connection", "proxy-authorization"}):
            raise ValueError("Invalid upstream authentication header")
        return value

    @field_validator("fields")
    @classmethod
    def valid_fields(cls, value: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,100}", name) for name in value):
            raise ValueError("Invalid service field projection")
        return value


class HostConfig(ConfigModel):
    label: str = Field(min_length=1, max_length=80)
    target_env: str
    key_file: str
    known_hosts_file: str

    @field_validator("target_env")
    @classmethod
    def valid_env_name(cls, value: str) -> str:
        if not ENV_NAME.fullmatch(value):
            raise ValueError("Host variable must use the SMART_HOME_ prefix")
        return value

    @field_validator("key_file", "known_hosts_file")
    @classmethod
    def absolute_file(cls, value: str) -> str:
        if not Path(value).is_absolute() or "\x00" in value:
            raise ValueError("SSH files must use absolute paths")
        return value


class ActionConfig(ConfigModel):
    label: str = Field(min_length=1, max_length=100)
    domain: str
    service: str
    entity_id: str
    data: dict[str, Any] = Field(default_factory=dict)
    expected_state: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def narrow_action(self) -> "ActionConfig":
        if self.service not in ALLOWED_ACTIONS.get(self.domain, set()):
            raise ValueError("Only explicitly supported device actions are permitted")
        if not ENTITY.fullmatch(self.entity_id) or self.entity_id.split(".")[0] != self.domain:
            raise ValueError("Action target must belong to its domain")
        if self.service == "volume_set":
            level = self.data.get("volume_level")
            if set(self.data) != {"volume_level"} or isinstance(level, bool) or not isinstance(level, (int, float)) or not 0 <= level <= 1:
                raise ValueError("volume_set accepts only a fixed volume_level between 0 and 1")
            if self.expected_state is not None:
                raise ValueError("volume_set has no state-string postcondition; it reports dispatch only")
        elif self.data:
            raise ValueError("This action accepts no additional data")
        if self.service in {"turn_on", "turn_off"}:
            target = "on" if self.service == "turn_on" else "off"
            if self.expected_state is not None and self.expected_state != target:
                raise ValueError("Expected state must match the configured on/off action")
            object.__setattr__(self, "expected_state", target)
        elif self.service in {"media_play", "media_pause"}:
            target = "playing" if self.service == "media_play" else "paused"
            if self.expected_state is not None and self.expected_state != target:
                raise ValueError("Expected state must match the configured playback action")
        return self


class GatewayConfig(ConfigModel):
    read_entities: list[str] = Field(default_factory=lambda: [
        "switch.kofemashina", "sensor.kofemashina_potrebliaemaia_moshchnost",
        "sensor.kofemashina_potreblenie_toka", "sensor.kofemashina_tekushchee_napriazhenie",
    ], min_length=1, max_length=200)
    coffee: CoffeeConfig = Field(default_factory=CoffeeConfig)
    services: dict[str, ServiceConfig] = Field(default_factory=dict, max_length=30)
    hosts: dict[str, HostConfig] = Field(default_factory=dict, max_length=10)
    enable_actions: bool = False
    actions: dict[str, ActionConfig] = Field(default_factory=dict, max_length=50)

    @field_validator("read_entities")
    @classmethod
    def valid_patterns(cls, value: list[str]) -> list[str]:
        if any(not PATTERN.fullmatch(pattern) for pattern in value):
            raise ValueError("Use explicit entity IDs or domain-qualified wildcard patterns")
        return value

    @model_validator(mode="after")
    def valid_names_and_actions(self) -> "GatewayConfig":
        for collection in (self.services, self.hosts, self.actions):
            if any(not IDENTIFIER.fullmatch(name) for name in collection):
                raise ValueError("Use short lowercase IDs for services, hosts and actions")
        for action in self.actions.values():
            if not self.can_read(action.entity_id):
                raise ValueError("Action target must also be readable")
        if self.enable_actions and not self.actions:
            raise ValueError("Enabled control needs an explicit action allowlist")
        return self

    def can_read(self, entity_id: str) -> bool:
        return bool(ENTITY.fullmatch(entity_id)) and any(
            fnmatch.fnmatchcase(entity_id, pattern) for pattern in self.read_entities
        )


@dataclass(frozen=True)
class Runtime:
    config: GatewayConfig
    ha_url: str
    ha_token: str = field(repr=False)
    read_token: str = field(repr=False)
    control_token: str = field(default="", repr=False)
    public_url: str = ""
    state_dir: Path = Path("/var/lib/smart-home-mcp")
    environment: Mapping[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Runtime":
        env = dict(os.environ if env is None else env)
        path = env.get("SMART_HOME_MCP_CONFIG", "")
        try:
            raw = Path(path).read_text(encoding="utf-8") if path else "{}"
            if len(raw.encode("utf-8")) > 65536:
                raise ValueError("Configuration too large")
            config = GatewayConfig.model_validate(json.loads(raw))
        except (OSError, ValueError):
            # Pydantic errors contain rejected input; never log secrets from a bad config.
            raise ValueError("Invalid smart-home gateway configuration file") from None
        read_token = env.get("SMART_HOME_MCP_TOKEN", "")
        control_token = env.get("SMART_HOME_MCP_CONTROL_TOKEN", "")
        ha_token = env.get("SMART_HOME_HA_TOKEN", "")
        if len(read_token) < 32 or not ha_token:
            raise ValueError("Set a dedicated MCP token of at least 32 characters and an HA token")
        if any(c.isspace() for c in read_token + control_token + ha_token):
            raise ValueError("Credentials cannot contain whitespace")
        if config.enable_actions and len(control_token) < 32:
            raise ValueError("Enabled actions require a separate control token of at least 32 characters")
        if control_token and len(control_token) < 32:
            raise ValueError("Control token must contain at least 32 characters")
        secrets = [token for token in (read_token, control_token, ha_token) if token]
        if len(set(secrets)) != len(secrets):
            raise ValueError("MCP, control and upstream HA credentials must be distinct")
        public_url = env.get("SMART_HOME_MCP_PUBLIC_URL", "")
        if public_url:
            public_url = checked_url(public_url, public=True)
            if urlsplit(public_url).path != "/mcp":
                raise ValueError("Public MCP URL must end in /mcp")
        ha_url = checked_url(env.get("SMART_HOME_HA_URL", "http://127.0.0.1:18123"))
        if urlsplit(ha_url).path:
            raise ValueError("HA URL must be an origin without an API path")
        for service in config.services.values():
            if env.get(service.url_env):
                checked_url(env[service.url_env])
                if service.token_env:
                    token = env.get(service.token_env, "")
                    if not token or "\n" in token or "\r" in token:
                        raise ValueError("Configured upstream authentication is missing or invalid")
                    if token in {read_token, control_token}:
                        raise ValueError("Upstream services must not reuse gateway credentials")
        state_dir = Path(env.get("SMART_HOME_MCP_STATE_DIR", "/var/lib/smart-home-mcp"))
        if not state_dir.is_absolute():
            raise ValueError("State directory must be absolute")
        return cls(config, ha_url, ha_token, read_token, control_token, public_url, state_dir, env)

    def transport_hosts(self) -> list[str]:
        hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
        if self.public_url:
            hosts.append(urlsplit(self.public_url).netloc)
        return hosts

    def transport_origins(self) -> list[str]:
        if not self.public_url:
            return []
        parts = urlsplit(self.public_url)
        return [f"{parts.scheme}://{parts.netloc}"]
