"""Base-station configuration: explicit, validated, safe by default."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from host.mowgli_base.auth import parse_password_hash
from host.mowgli_base.lora_client import loopback_endpoint

RECEIVERS = ("generic", "um98x", "zed-f9p")


@dataclass(frozen=True)
class GnssSourceConfig:
    type: str
    device: str = ""
    baudrate: int = 115200
    host: str = ""
    port: int = 0
    reconnect_seconds: float = 2.0


@dataclass(frozen=True)
class RtcmOutputConfig:
    bind: str = "127.0.0.1"
    port: int = 2101


@dataclass(frozen=True)
class NtripConfig:
    enabled: bool = False
    bind: str = "0.0.0.0"
    port: int = 2102
    mountpoint: str = "MOWGLI"
    username: str = ""
    password_hash: str = ""


@dataclass(frozen=True)
class LocalHttpConfig:
    bind: str = "127.0.0.1"
    port: int = 8086


@dataclass(frozen=True)
class LanHttpConfig:
    enabled: bool = False
    bind: str = "0.0.0.0"
    port: int = 8087
    username: str = ""
    password_hash: str = ""


@dataclass(frozen=True)
class ConnectHttpConfig:
    """Listener for the Mowgli Connect agent on its own Compose network.

    Defaults match host/connect/docker-compose.yaml: network
    172.31.254.0/29, gateway (this host) .1, agent container .2.
    """

    enabled: bool = False
    bind: str = "172.31.254.1"
    port: int = 4006
    allowed_peers: tuple[str, ...] = ("172.31.254.2/32",)


MAX_LORA_TIMEOUT_S = 10.0  # well inside the HTTP request deadline


@dataclass(frozen=True)
class LoraConfig:
    url: str = "http://127.0.0.1:9608"
    poll_seconds: float = 2.0
    timeout_seconds: float = 2.0
    #: Bearer token the LoRa base service requires for robot commands.
    token_file: str = "/var/lib/mowgli-lora/api-token"


@dataclass(frozen=True)
class BaseStationConfig:
    gnss: GnssSourceConfig
    receiver: str = "generic"
    rtcm_output: RtcmOutputConfig = field(default_factory=RtcmOutputConfig)
    ntrip: NtripConfig = field(default_factory=NtripConfig)
    http_local: LocalHttpConfig = field(default_factory=LocalHttpConfig)
    http_lan: LanHttpConfig = field(default_factory=LanHttpConfig)
    http_connect: ConnectHttpConfig = field(default_factory=ConnectHttpConfig)
    lora: LoraConfig = field(default_factory=LoraConfig)
    robot_commands_enabled: bool = False
    logging_level: str = "INFO"


def _mapping(value: object, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be a mapping")
    return dict(value)


def _port(value: object, name: str) -> int:
    try:
        port = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be in range 1..65535")
    return port


def _positive(value: object, name: str) -> float:
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not result > 0:
        raise ValueError(f"{name} must be positive")
    return result


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be true or false")
    return value


def _string(value: object, name: str, *, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value):
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _ipv4(value: object, name: str) -> str:
    text = _string(value, name)
    try:
        ipaddress.IPv4Address(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be an IPv4 address") from exc
    return text


def _unknown(section: dict[str, Any], allowed: set[str], name: str) -> None:
    extra = sorted(set(section) - allowed)
    if extra:
        raise ValueError(f"{name}: unknown keys {', '.join(extra)}")


def _gnss(data: dict[str, Any]) -> tuple[GnssSourceConfig, str]:
    _unknown(data, {"source", "receiver", "reconnect_seconds"}, "gnss")
    receiver = data.get("receiver", "generic")
    if receiver not in RECEIVERS:
        raise ValueError(f"gnss.receiver must be one of {', '.join(RECEIVERS)}")
    source = _mapping(data.get("source"), "gnss.source")
    reconnect = _positive(data.get("reconnect_seconds", 2.0), "gnss.reconnect_seconds")
    kind = source.get("type")
    if kind == "serial":
        _unknown(source, {"type", "device", "baudrate"}, "gnss.source")
        if "baudrate" not in source:
            raise ValueError("gnss.source.baudrate is required for serial input")
        baudrate = int(_positive(source["baudrate"], "gnss.source.baudrate"))
        return (
            GnssSourceConfig(
                "serial",
                device=_string(source.get("device"), "gnss.source.device"),
                baudrate=baudrate,
                reconnect_seconds=reconnect,
            ),
            receiver,
        )
    if kind == "tcp":
        _unknown(source, {"type", "host", "port"}, "gnss.source")
        return (
            GnssSourceConfig(
                "tcp",
                host=_string(source.get("host"), "gnss.source.host"),
                port=_port(source.get("port"), "gnss.source.port"),
                reconnect_seconds=reconnect,
            ),
            receiver,
        )
    raise ValueError("gnss.source.type must be serial or tcp")


def _credentials(section: dict[str, Any], name: str) -> tuple[str, str]:
    username = _string(section.get("username"), f"{name}.username")
    if ":" in username:
        raise ValueError(f"{name}.username must not contain ':'")
    password_hash = _string(section.get("password_hash"), f"{name}.password_hash")
    parse_password_hash(password_hash)
    return username, password_hash


def _http(
    data: dict[str, Any],
) -> tuple[LocalHttpConfig, LanHttpConfig, ConnectHttpConfig]:
    _unknown(data, {"local", "lan", "connect"}, "http")
    local = _mapping(data.get("local"), "http.local")
    _unknown(local, {"bind", "port"}, "http.local")
    local_bind = _string(local.get("bind", "127.0.0.1"), "http.local.bind")
    try:
        loopback = ipaddress.ip_address(local_bind).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError(
            "http.local.bind must be a loopback address; use http.lan for the LAN"
        )
    local_cfg = LocalHttpConfig(
        local_bind, _port(local.get("port", 8086), "http.local.port")
    )

    lan = _mapping(data.get("lan"), "http.lan")
    _unknown(lan, {"enabled", "bind", "port", "username", "password_hash"}, "http.lan")
    lan_cfg = LanHttpConfig()
    if _bool(lan.get("enabled", False), "http.lan.enabled"):
        username, password_hash = _credentials(lan, "http.lan")
        lan_cfg = LanHttpConfig(
            True,
            _string(lan.get("bind", "0.0.0.0"), "http.lan.bind"),
            _port(lan.get("port", 8087), "http.lan.port"),
            username,
            password_hash,
        )

    connect = _mapping(data.get("connect"), "http.connect")
    _unknown(connect, {"enabled", "bind", "port", "allowed_peers"}, "http.connect")
    connect_cfg = ConnectHttpConfig()
    if _bool(connect.get("enabled", False), "http.connect.enabled"):
        peers = connect.get("allowed_peers", list(ConnectHttpConfig.allowed_peers))
        if not isinstance(peers, list) or not peers:
            raise ValueError("http.connect.allowed_peers must be a non-empty list")
        networks = []
        for peer in peers:
            try:
                network = ipaddress.ip_network(peer, strict=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"http.connect.allowed_peers: bad address {peer}"
                ) from exc
            # The agent forwards only signed-in users; any other peer allowed
            # here would reach the UI and robot commands without signing in.
            if network.num_addresses != 1:
                raise ValueError(
                    f"http.connect.allowed_peers: {peer} is a range; list only the "
                    "agent container's fixed address (see host/connect)"
                )
            networks.append(str(network))
        connect_cfg = ConnectHttpConfig(
            True,
            _ipv4(connect.get("bind", ConnectHttpConfig.bind), "http.connect.bind"),
            _port(connect.get("port", 4006), "http.connect.port"),
            tuple(networks),
        )
    return local_cfg, lan_cfg, connect_cfg


def _ntrip(data: dict[str, Any]) -> NtripConfig:
    _unknown(
        data,
        {"enabled", "bind", "port", "mountpoint", "username", "password_hash"},
        "ntrip",
    )
    if not _bool(data.get("enabled", False), "ntrip.enabled"):
        return NtripConfig()
    mountpoint = _string(data.get("mountpoint", "MOWGLI"), "ntrip.mountpoint")
    if not mountpoint.isascii() or not mountpoint.replace("_", "").isalnum():
        raise ValueError("ntrip.mountpoint must be ASCII letters, digits or _")
    username, password_hash = _credentials(data, "ntrip")
    return NtripConfig(
        True,
        _string(data.get("bind", "0.0.0.0"), "ntrip.bind"),
        _port(data.get("port", 2102), "ntrip.port"),
        mountpoint,
        username,
        password_hash,
    )


def parse(data: object) -> BaseStationConfig:
    root = _mapping(data, "config")
    _unknown(
        root,
        {"gnss", "rtcm_output", "ntrip", "http", "lora", "robot_commands", "logging"},
        "config",
    )
    gnss, receiver = _gnss(_mapping(root.get("gnss"), "gnss"))

    output = _mapping(root.get("rtcm_output"), "rtcm_output")
    _unknown(output, {"bind", "port"}, "rtcm_output")
    rtcm_output = RtcmOutputConfig(
        _string(output.get("bind", "127.0.0.1"), "rtcm_output.bind"),
        _port(output.get("port", 2101), "rtcm_output.port"),
    )

    local, lan, connect = _http(_mapping(root.get("http"), "http"))

    lora = _mapping(root.get("lora"), "lora")
    _unknown(lora, {"url", "poll_seconds", "timeout_seconds", "token_file"}, "lora")
    url = _string(lora.get("url", LoraConfig.url), "lora.url")
    try:
        loopback_endpoint(url)
    except ValueError as exc:
        raise ValueError(f"lora.url: {exc}") from exc
    timeout = _positive(lora.get("timeout_seconds", 2.0), "lora.timeout_seconds")
    if timeout > MAX_LORA_TIMEOUT_S:
        raise ValueError(f"lora.timeout_seconds must be at most {MAX_LORA_TIMEOUT_S:g}")
    lora_cfg = LoraConfig(
        url.rstrip("/"),
        _positive(lora.get("poll_seconds", 2.0), "lora.poll_seconds"),
        timeout,
        _string(lora.get("token_file", LoraConfig.token_file), "lora.token_file"),
    )
    if not lora_cfg.token_file.startswith("/"):
        raise ValueError("lora.token_file must be an absolute path")

    commands = _mapping(root.get("robot_commands"), "robot_commands")
    _unknown(commands, {"enabled"}, "robot_commands")
    logging_section = _mapping(root.get("logging"), "logging")
    _unknown(logging_section, {"level"}, "logging")
    level = _string(logging_section.get("level", "INFO"), "logging.level").upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ValueError("logging.level must be DEBUG, INFO, WARNING or ERROR")

    return BaseStationConfig(
        gnss=gnss,
        receiver=receiver,
        rtcm_output=rtcm_output,
        ntrip=_ntrip(_mapping(root.get("ntrip"), "ntrip")),
        http_local=local,
        http_lan=lan,
        http_connect=connect,
        lora=lora_cfg,
        robot_commands_enabled=_bool(
            commands.get("enabled", False), "robot_commands.enabled"
        ),
        logging_level=level,
    )


def load(path: Path) -> BaseStationConfig:
    import yaml

    with Path(path).open(encoding="utf-8") as stream:
        return parse(yaml.safe_load(stream))
