"""Role-specific configuration, intentionally small and explicit."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .msm import SIGNAL_IDS
from .rtcm import MSM_CONSTELLATION_BASE
from .rtcm_filter import ACTIONS, PRESETS, FilterConfig, TypeOverride


@dataclass(frozen=True)
class ModemConfig:
    device: str
    baudrate: int = 115200
    reconnect_seconds: float = 1.0


COMMAND_NAMES = ("stop", "home", "start")
DEFAULT_COMMAND_ALLOW = ("stop", "home")
DEFAULT_CONTROL_SOCKET = "/run/mowgli-lora-robot/control.sock"
DEFAULT_API_TOKEN_FILE = "/var/lib/mowgli-lora/api-token"


@dataclass(frozen=True)
class CommandsConfig:
    """Authenticated high-level commands; off unless explicitly enabled."""

    enabled: bool = False
    context_dir: str | None = None
    allow: tuple[str, ...] = DEFAULT_COMMAND_ALLOW
    expiry_ms: int = 4000


@dataclass(frozen=True)
class TelemetryConfig:
    enabled: bool = False
    interval_s: float = 2.0


@dataclass(frozen=True)
class ServiceConfig:
    role: str
    modem: ModemConfig
    metrics_bind: str = "127.0.0.1"
    metrics_port: int = 9608
    logging_level: str = "INFO"
    rtcm_input: dict[str, Any] = field(default_factory=dict)
    rtcm_output: dict[str, Any] = field(default_factory=dict)
    #: Modem radio profile ids this host may transmit on (INFO ``profile_id``).
    radio_allowed_profiles: tuple[int, ...] = (2, 3)
    rtcm_filter: FilterConfig = field(default_factory=FilterConfig)
    commands: CommandsConfig = field(default_factory=CommandsConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    control_socket: str = DEFAULT_CONTROL_SOCKET
    api_allow_non_loopback: bool = False
    #: Bearer token file for POST /v1/robot/commands (base, commands enabled).
    api_token_file: str = DEFAULT_API_TOKEN_FILE
    #: Robot: forward MSM observations only as complete epochs.
    epoch_gate: bool = True


def _mapping(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{name} must be a mapping")
    return dict(value)


def _port(value: object, name: str) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be in range 1..65535")
    return port


def _positive_int(value: object, name: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if result <= 0:
        raise ValueError(f"{name} must be positive")
    return result


def _allowed_profiles(value: object) -> tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("radio.allowed_profiles must be a non-empty list")
    profiles = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError("radio.allowed_profiles entries must be integers")
        if not 1 <= item <= 255:
            raise ValueError("radio.allowed_profiles entries must be in range 1..255")
        profiles.add(item)
    return tuple(sorted(profiles))


def _rtcm_config(
    role: str, rtcm: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    if role == "base":
        source = _mapping(rtcm.get("input"), "rtcm.input")
        source_type = source.get("type")
        if source_type not in {"stdin", "tcp", "serial"}:
            raise ValueError("rtcm.input.type must be stdin, tcp, or serial")
        if source_type == "tcp":
            if not isinstance(source.get("host"), str) or not source["host"]:
                raise ValueError("rtcm.input.host must be a non-empty string")
            source["port"] = _port(source.get("port"), "rtcm.input.port")
        elif source_type == "serial":
            if not isinstance(source.get("device"), str) or not source["device"]:
                raise ValueError("rtcm.input.device must be a non-empty string")
            if "baudrate" not in source:
                raise ValueError("rtcm.input.baudrate is required for serial input")
            source["baudrate"] = _positive_int(
                source["baudrate"], "rtcm.input.baudrate"
            )
        return source, {}

    output = _mapping(rtcm.get("output"), "rtcm.output")
    if output.get("type") != "tcp":
        raise ValueError("rtcm.output.type must be tcp")
    if not isinstance(output.get("bind"), str) or not output["bind"]:
        raise ValueError("rtcm.output.bind must be a non-empty string")
    output["port"] = _port(output.get("port"), "rtcm.output.port")
    return {}, output


def _nonneg_float(value: object, name: str, maximum: float = 86400.0) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a number")
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(result) or not 0 <= result <= maximum:
        raise ValueError(f"{name} must be in range 0..{maximum:g}")
    return result


#: RTK has little margin beyond this, and the base station page counts 10 s
#: without a sent frame as not transmitting.
MAX_EPOCH_INTERVAL_S = 10.0
#: Filter keys that thin what a preset forwards.
_THINNING_KEYS = ("epoch_interval_s", "constellations", "signals", "max_satellites")


def _constellation(value: object, name: str) -> str:
    known = {c.lower(): c for c in MSM_CONSTELLATION_BASE.values()}
    if not isinstance(value, str) or value.lower() not in known:
        raise ValueError(
            f"{name}: unknown constellation {value!r}; use one of "
            f"{', '.join(known.values())}"
        )
    return known[value.lower()]


def _per_constellation(value: dict[str, Any], name: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, entry in value.items():
        constellation = _constellation(key, name)
        if constellation in result:
            raise ValueError(f"{name} lists {constellation} twice")
        result[constellation] = entry
    return result


def _epoch_interval(value: object) -> float | None:
    if value is None:
        return None
    name = "rtcm.filter.epoch_interval_s"
    interval = _nonneg_float(value, name, maximum=MAX_EPOCH_INTERVAL_S)
    milliseconds = round(interval * 1000)
    # A divisor of one day keeps the spacing even across day and week ends.
    if (
        milliseconds < 1
        or abs(interval * 1000 - milliseconds) > 1e-6
        or 86_400_000 % milliseconds
    ):
        raise ValueError(
            f"{name} must be a positive number of whole milliseconds that "
            "divides one day, such as 1, 2, 3, 5 or 10"
        )
    return milliseconds / 1000


def _constellations(value: object) -> frozenset[str] | None:
    if value is None:
        return None
    name = "rtcm.filter.constellations"
    if not isinstance(value, list) or not value:
        raise ValueError(f"{name} must be a non-empty list")
    return frozenset(_constellation(item, name) for item in value)


def _signals(value: object) -> dict[str, frozenset[int]]:
    """``{constellation: [RINEX code or signal ID, ...]}`` as signal IDs."""
    if value is None:
        return {}
    name = "rtcm.filter.signals"
    result: dict[str, frozenset[int]] = {}
    for constellation, entries in _per_constellation(
        _mapping(value, name), name
    ).items():
        if not isinstance(entries, list) or not entries:
            raise ValueError(f"{name}.{constellation} must be a non-empty list")
        table = SIGNAL_IDS[constellation]
        ids = set()
        for entry in entries:
            if isinstance(entry, str) and entry.upper() in table:
                ids.add(table[entry.upper()])
            elif type(entry) is int and 1 <= entry <= 32:
                ids.add(entry)
            else:
                raise ValueError(
                    f"{name}.{constellation}: unknown signal {entry!r}; use "
                    f"{', '.join(table)} or a signal ID 1..32"
                )
        result[constellation] = frozenset(ids)
    return result


def _max_satellites(value: object) -> dict[str, int]:
    """One cap for every constellation, or ``{constellation: cap}``."""
    if value is None:
        return {}
    name = "rtcm.filter.max_satellites"
    if isinstance(value, dict):
        caps = _per_constellation(value, name)
    else:
        caps = dict.fromkeys(MSM_CONSTELLATION_BASE.values(), value)
    for cap in caps.values():
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise TypeError(f"{name} must be an integer or one per constellation")
        if not 1 <= cap <= 64:
            raise ValueError(f"{name} must be in range 1..64")
    return caps


def _filter_config(rtcm: dict[str, Any]) -> FilterConfig:
    """Validate ``rtcm.filter``; absent means no filtering (legacy behaviour)."""
    raw = rtcm.get("filter")
    if raw is None:
        return FilterConfig()
    data = _mapping(raw, "rtcm.filter")
    unknown = set(data) - {
        "preset",
        "msm7_fallback",
        "msm7_fallback_after_s",
        "types",
        *_THINNING_KEYS,
    }
    if unknown:
        raise ValueError(f"unknown rtcm.filter keys: {sorted(map(str, unknown))}")
    preset = data.get("preset", "none")
    if preset not in PRESETS:
        raise ValueError(f"rtcm.filter.preset must be one of {', '.join(PRESETS)}")
    fallback = data.get("msm7_fallback", True)
    if not isinstance(fallback, bool):
        raise TypeError("rtcm.filter.msm7_fallback must be true or false")
    after = _nonneg_float(
        data.get("msm7_fallback_after_s", 5.0), "rtcm.filter.msm7_fallback_after_s"
    )
    if fallback and preset != "none" and after <= 0:
        raise ValueError("rtcm.filter.msm7_fallback_after_s must be positive")
    if preset == "none" and data.get("types"):
        # "none" forwards everything unchanged; per-type overrides only make
        # sense on top of a preset and would otherwise silently do nothing
        # (drop) or drop every other type (forward).
        raise ValueError("rtcm.filter.types needs a preset other than none")
    for key in _THINNING_KEYS:
        if preset == "none" and data.get(key) is not None:
            raise ValueError(f"rtcm.filter.{key} needs a preset other than none")
    types: dict[int, TypeOverride] = {}
    for key, value in _mapping(data.get("types") or {}, "rtcm.filter.types").items():
        try:
            message_type = int(key)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"rtcm.filter.types key {key!r} is not a type") from exc
        if not 1 <= message_type <= 4095:
            raise ValueError("rtcm.filter.types keys must be in range 1..4095")
        entry = _mapping(value, f"rtcm.filter.types.{key}")
        extra = set(entry) - {"action", "min_interval_s"}
        if extra:
            raise ValueError(f"unknown rtcm.filter.types.{key} keys: {sorted(extra)}")
        action = entry.get("action")
        if action is not None and action not in ACTIONS:
            raise ValueError(
                f"rtcm.filter.types.{key}.action must be one of {', '.join(ACTIONS)}"
            )
        interval = entry.get("min_interval_s")
        if interval is not None:
            interval = _nonneg_float(
                interval, f"rtcm.filter.types.{key}.min_interval_s"
            )
        types[message_type] = TypeOverride(action, interval)
    return FilterConfig(
        preset,
        fallback,
        after,
        types,
        epoch_interval_s=_epoch_interval(data.get("epoch_interval_s")),
        constellations=_constellations(data.get("constellations")),
        signals=_signals(data.get("signals")),
        max_satellites=_max_satellites(data.get("max_satellites")),
    )


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be true or false")
    return value


def _epoch_gate(role: str, rtcm: dict[str, Any]) -> bool:
    """``rtcm.epoch_gate.enabled``; on unless switched off (robot only)."""
    if "epoch_gate" not in rtcm:
        return True
    if role != "robot":
        raise ValueError("rtcm.epoch_gate is a robot setting")
    raw = rtcm["epoch_gate"]
    # Not ``or {}``: a bare ``epoch_gate: false`` must fail, not mean "on".
    gate = {} if raw is None else _mapping(raw, "rtcm.epoch_gate")
    unknown = set(gate) - {"enabled"}
    if unknown:
        raise ValueError(f"unknown rtcm.epoch_gate keys: {sorted(map(str, unknown))}")
    return _bool(gate.get("enabled", True), "rtcm.epoch_gate.enabled")


def _absolute_path(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")
    return value


def _commands_config(role: str, data: dict[str, Any]) -> CommandsConfig:
    commands = _mapping(data.get("commands") or {}, "commands")
    enabled = _bool(commands.get("enabled", False), "commands.enabled")
    context_dir = commands.get("context_dir")
    if enabled or context_dir is not None:
        context_dir = _absolute_path(context_dir, "commands.context_dir")
    allow = commands.get("allow", list(DEFAULT_COMMAND_ALLOW))
    if not isinstance(allow, list) or not all(isinstance(item, str) for item in allow):
        raise ValueError("commands.allow must be a list of command names")
    if len(set(allow)) != len(allow) or not set(allow) <= set(COMMAND_NAMES):
        raise ValueError(f"commands.allow entries must be unique, from {COMMAND_NAMES}")
    expiry_ms = commands.get("expiry_ms", 4000)
    if isinstance(expiry_ms, bool) or not isinstance(expiry_ms, int):
        raise TypeError("commands.expiry_ms must be an integer")
    if not 500 <= expiry_ms <= 5000:
        raise ValueError("commands.expiry_ms must be in range 500..5000")
    if role == "robot" and "expiry_ms" in commands:
        raise ValueError("commands.expiry_ms is a base setting")
    return CommandsConfig(enabled, context_dir, tuple(allow), expiry_ms)


def _telemetry_config(role: str, data: dict[str, Any]) -> TelemetryConfig:
    if "telemetry" in data and role != "robot":
        raise ValueError("telemetry is a robot setting")
    telemetry = _mapping(data.get("telemetry") or {}, "telemetry")
    enabled = _bool(telemetry.get("enabled", False), "telemetry.enabled")
    interval = telemetry.get("interval_s", 2.0)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise TypeError("telemetry.interval_s must be a number")
    if not math.isfinite(interval) or not 0.5 <= interval <= 60:
        raise ValueError("telemetry.interval_s must be in range 0.5..60")
    return TelemetryConfig(enabled, float(interval))


def load(path: str | Path) -> ServiceConfig:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - installation error
        raise RuntimeError("install host dependencies: pip install .") from exc
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise TypeError("configuration root must be a mapping")
    role = data.get("role")
    if role not in {"base", "robot"}:
        raise ValueError("role must be base or robot")
    modem = _mapping(data.get("modem"), "modem")
    if not isinstance(modem.get("device"), str) or not modem["device"].startswith(
        "/dev/serial/by-id/"
    ):
        raise ValueError("modem.device must use stable /dev/serial/by-id/... path")
    metrics = _mapping(data.get("metrics") or {}, "metrics")
    rtcm = _mapping(data.get("rtcm"), "rtcm")
    radio = _mapping(data.get("radio") or {}, "radio")
    allowed_profiles = _allowed_profiles(radio.get("allowed_profiles", [2, 3]))
    logging_config = _mapping(data.get("logging") or {}, "logging")
    baudrate = _positive_int(modem.get("baudrate", 115200), "modem.baudrate")
    reconnect_seconds = float(modem.get("reconnect_seconds", 1.0))
    metrics_port = _port(metrics.get("port", 9608), "metrics.port")
    level = str(logging_config.get("level", "INFO")).upper()
    if not math.isfinite(reconnect_seconds) or not 0 <= reconnect_seconds <= 60:
        raise ValueError("modem baudrate/reconnect_seconds out of range")
    if level not in {
        "CRITICAL",
        "ERROR",
        "WARNING",
        "INFO",
        "DEBUG",
    }:
        raise ValueError("metrics port or logging.level invalid")
    rtcm_input, rtcm_output = _rtcm_config(role, rtcm)
    commands = _commands_config(role, data)
    telemetry = _telemetry_config(role, data)
    control = _mapping(data.get("control") or {}, "control")
    if control and role != "robot":
        raise ValueError("control is a robot setting")
    control_socket = _absolute_path(
        control.get("socket", DEFAULT_CONTROL_SOCKET), "control.socket"
    )
    if role != "base" and "filter" in rtcm:
        raise ValueError("rtcm.filter is a base setting")
    rtcm_filter = _filter_config(rtcm) if role == "base" else FilterConfig()
    epoch_gate = _epoch_gate(role, rtcm)
    api = _mapping(data.get("api") or {}, "api")
    if api and role != "base":
        raise ValueError("api is a base setting")
    api_allow_non_loopback = _bool(
        api.get("allow_non_loopback", False), "api.allow_non_loopback"
    )
    unknown_api = set(api) - {"allow_non_loopback", "token_file"}
    if unknown_api:
        raise ValueError(f"unknown api keys: {sorted(map(str, unknown_api))}")
    api_token_file = _absolute_path(
        api.get("token_file", DEFAULT_API_TOKEN_FILE), "api.token_file"
    )
    return ServiceConfig(
        role=role,
        modem=ModemConfig(
            modem["device"],
            baudrate,
            reconnect_seconds,
        ),
        metrics_bind=str(metrics.get("bind", "127.0.0.1")),
        metrics_port=metrics_port,
        logging_level=level,
        rtcm_input=rtcm_input,
        rtcm_output=rtcm_output,
        radio_allowed_profiles=allowed_profiles,
        rtcm_filter=rtcm_filter,
        commands=commands,
        telemetry=telemetry,
        control_socket=control_socket,
        api_allow_non_loopback=api_allow_non_loopback,
        api_token_file=api_token_file,
        epoch_gate=epoch_gate,
    )
