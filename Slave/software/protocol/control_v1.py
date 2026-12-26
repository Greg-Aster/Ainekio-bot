"""Table-driven validation for the Ainekio v1 wire protocol."""

from __future__ import annotations

import math
import re
from typing import Callable, Mapping

from protocol.binary_helpers import (
    MAX_BINARY_COUNTER,
    BinaryFrame,
    BinaryFrameError,
    decode_binary_frame,
)


PROTOCOL_VERSION = 1
MAX_SEQUENCE = (1 << 31) - 1
MAX_AUTH_CHARS = 128
MAX_FEATURES = 32
MAX_FEATURE_CHARS = 32
MOTION_PLAN_FEATURE = "motion_plan_v1"
MOTION_PLAN_V2_FEATURE = "motion_plan_v2"
MOTION_TARGETS_FEATURE = "motion_targets_v1"
MOTION_CURVES_FEATURE = "motion_curves_v1"
MOTION_PLAN_V2_JOINT_MAP = 2
MOTION_PLAN_V2_JOINTS = 12
COMMAND_DEADLINE_FEATURE = "command_deadline_v1"
CAMERA_PROFILES_FEATURE = "camera_profiles_v1"
CAMERA_ADAPTIVE_FEATURE = "camera_adaptive_v1"
CAMERA_CONTROLS_FEATURE = "camera_controls_v1"
CAMERA_MOTION_EXPOSURE_FEATURE = "camera_motion_exposure_v1"
AUDIO_INPUT_FEATURE = "audio_input_v1"
FACE_FEEDBACK_FEATURE = "face_feedback_v1"
FACE_STYLE_FEATURE = "face_style_v1"
FACE_STYLES = frozenset({"visor", "cyclops", "retro_oled", "mecha_slit", "aperture"})
BODY_CALIBRATION_FEATURE = "body_calibration_v2"
MAX_CALIBRATION_PULSE_US = (1 << 16) - 1  # Wire representation, not a servo travel limit.
ROBOT_SETTINGS_FEATURE = "robot_settings_v1"
GATEWAY_SWITCHING_FEATURE = "gateway_switching_v1"
STORAGE_CONTROL_FEATURE = "storage_control_v1"
MOTION_SPEED_FEATURE = "motion_speed_v1"
BALANCE_CONTROL_FEATURE = "balance_control_v1"
BALANCE_TUNING_FEATURE = "balance_tuning_v1"
BALANCE_TUNING_FIELDS = frozenset({"strength", "damping", "roll_deg", "pitch_deg"})
JOINT_SPEED_LIMIT_FEATURE = "joint_speed_limit_v1"
BODY_CAPABILITIES_FEATURE = "body_capabilities_v1"
BODY_COMMANDS_FEATURE = "body_commands_v1"
WALK_CONTROLS_FEATURE = "walk_controls_v1"
LOCOMOTION_FEATURE = "walk_controls_v2"
WALK_STEERING_FEATURE = "walk_steering_v1"
WALK_LATERAL_FEATURE = "walk_lateral_v1"
WALK_NOMINAL_FEATURE = "walk_nominal_v1"
NEURAL_POSE_FEATURE = "neural_pose_v1"
POSE_PROGRAM_MAX_SEGMENTS = 8
POSE_PROGRAM_MAX_KNOTS = 20
RUN_GAIT_FEATURE = "run_gait_v1"
CRAB_GAIT_FEATURE = "crab_gait_v1"
ROOM_CHAT_FEATURE = "room_chat_v1"
SIM_ROUTER_FEATURE = "sim_router_v1"
SIM_ROUTER_TARGETS = frozenset({"freestyle", "body", "fence"})
SIM_ROUTER_STATUSES = frozenset({"accepted", "executing", "completed", "cancelled", "error"})
MAX_MONOTONIC_MS = (1 << 53) - 1
MOTION_PLAN_JOINT_MAP = 1
MOTION_PLAN_JOINTS = 8
MOTION_PLAN_MAX_FRAMES = 32
MOTION_PLAN_MIN_FRAME_MS = 100
MOTION_PLAN_MAX_FRAME_MS = 5000
MOTION_PLAN_MAX_TOTAL_MS = 10000
MOTION_PLAN_MAX_CENTIDEGREES = 18000

ASSET_NAME = re.compile(r"[a-z0-9_]{1,32}\Z")
FEATURE_NAME = re.compile(r"[a-z0-9_]{1,32}\Z")

INTENT_NAMES = frozenset(
    {"sit", "stand", "neutral", "look", "walk", "emote", "face", "say"}
)
WALK_DIRECTIONS = frozenset({"fwd", "back", "turn_l", "turn_r", "side_l", "side_r"})
PROFILES = frozenset({"home", "tether"})
CAMERA_RESOLUTIONS = frozenset({"QVGA", "VGA", "XGA", "960P", "FHD"})
CAMERA_SNAPSHOT_RESOLUTIONS = CAMERA_RESOLUTIONS | {"AUTO"}
CAMERA_STREAM_RESOLUTIONS = CAMERA_RESOLUTIONS
CAMERA_ORIGINS = frozenset({"request", "action", "audio"})
MIC_GATES = frozenset({"open", "vad", "wake"})
BODY_STATES = frozenset({"active", "idle", "dozing", "deep-sleep", "failsafe"})
EVENT_NAMES = frozenset(
    {
        "vad_open",
        "vad_close",
        "wake_word",
        "battery_warn",
        "battery_cutoff",
        "brownout_recovered",
        "boot",
        "sd_fail",
        "sd_corrupt",
        "littlefs_fail",
        "asset_missing",
        "tts_orphan",
        "tts_overflow",
        "imu",
        "servo_stall",
        "idle_rest",
        "servo_feedback",
        "wake",
        "room_chat",
        "assistant_text",
        "user_transcript",
        "bridge_status",
        "sim_command",
        "sim_command_result",
    }
)
NAK_CODES = frozenset(
    {"stale", "mode", "unsafe", "limit", "unknown", "busy", "profile", "malformed", "asset_missing"}
)
CANCEL_CODES = frozenset({"stop", "disconnect", "reconnect", "overflow"})


class ProtocolValidationError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _fail(reason: str) -> None:
    raise ProtocolValidationError(reason)


def _required(message: Mapping[str, object], name: str) -> object:
    if name not in message:
        _fail(f"missing:{name}")
    return message[name]


def _string(
    message: Mapping[str, object],
    name: str,
    *,
    allowed: frozenset[str] | None = None,
    min_length: int = 1,
    max_length: int | None = None,
) -> str:
    value = _required(message, name)
    if not isinstance(value, str):
        _fail(f"type:{name}")
    if len(value) < min_length or (max_length is not None and len(value) > max_length):
        _fail(f"range:{name}")
    if allowed is not None and value not in allowed:
        _fail(f"value:{name}")
    return value


def _optional_string(
    message: Mapping[str, object],
    name: str,
    *,
    max_length: int,
) -> str | None:
    if name not in message:
        return None
    return _string(message, name, max_length=max_length)


def _integer(
    message: Mapping[str, object],
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = _required(message, name)
    if type(value) is not int:
        _fail(f"type:{name}")
    if minimum is not None and value < minimum:
        _fail(f"range:{name}")
    if maximum is not None and value > maximum:
        _fail(f"range:{name}")
    return value


def _optional_integer(
    message: Mapping[str, object],
    name: str,
    *,
    minimum: int,
    maximum: int,
    default: int | None = None,
) -> int | None:
    if name not in message:
        return default
    return _integer(message, name, minimum=minimum, maximum=maximum)


def _number(message: Mapping[str, object], name: str) -> float:
    value = _required(message, name)
    if type(value) not in {int, float} or not math.isfinite(value):
        _fail(f"type:{name}")
    return float(value)


def _boolean(message: Mapping[str, object], name: str) -> bool:
    value = _required(message, name)
    if type(value) is not bool:
        _fail(f"type:{name}")
    return value


def _seq(message: Mapping[str, object]) -> int:
    return _integer(message, "seq", minimum=1, maximum=MAX_SEQUENCE)


def _asset(message: Mapping[str, object], name: str) -> str:
    value = _string(message, name, max_length=32)
    if ASSET_NAME.fullmatch(value) is None:
        _fail(f"value:{name}")
    return value


def _validate_capabilities(caps: object) -> None:
    if not isinstance(caps, Mapping):
        _fail("type:capabilities")
    for name in ("motion", "speaker", "microphone", "camera"):
        _boolean(caps, name)
    for name in ("profile", "power", "storage", "display", "wake", "calibration"):
        if name in caps:
            _boolean(caps, name)
    if "reasons" in caps:
        reasons = caps["reasons"]
        if not isinstance(reasons, Mapping) or len(reasons) > 16:
            _fail("type:capabilities.reasons")
        for name, reason in reasons.items():
            if not isinstance(name, str) or len(name) > 32 or not isinstance(reason, str) or len(reason) > 160:
                _fail("value:capabilities.reasons")
    if "commands" in caps:
        _validate_body_commands(caps["commands"])


def _validate_body_commands(commands: object) -> None:
    if not isinstance(commands, list) or len(commands) > 64:
        _fail("type:capabilities.commands")
    if any(not isinstance(name, str) or not name or len(name) > 32 for name in commands):
        _fail("value:capabilities.commands")
    if len(set(commands)) != len(commands):
        _fail("value:capabilities.commands.duplicate")


def _validate_hello(message: Mapping[str, object]) -> None:
    if "seq" in message:
        _fail("unexpected:seq")
    if _integer(message, "ver", minimum=PROTOCOL_VERSION, maximum=PROTOCOL_VERSION) != PROTOCOL_VERSION:
        _fail("value:ver")
    _string(message, "fw", max_length=32)
    _string(message, "id", max_length=64)
    _string(message, "auth", max_length=MAX_AUTH_CHARS)
    if "features" in message:
        features = message["features"]
        if not isinstance(features, list):
            _fail("type:features")
        if len(features) > MAX_FEATURES:
            _fail("range:features")
        seen: set[str] = set()
        for feature in features:
            if not isinstance(feature, str):
                _fail("type:features")
            if len(feature) > MAX_FEATURE_CHARS or FEATURE_NAME.fullmatch(feature) is None:
                _fail("value:features")
            if feature in seen:
                _fail("value:features.duplicate")
            seen.add(feature)
    if COMMAND_DEADLINE_FEATURE in message.get("features", []):
        _integer(message, "clock_ms", minimum=0, maximum=MAX_MONOTONIC_MS)
    if BODY_CAPABILITIES_FEATURE in message.get("features", []):
        _string(message, "model", max_length=32)
        _validate_capabilities(_required(message, "capabilities"))
    if BODY_COMMANDS_FEATURE in message.get("features", []):
        if BODY_CAPABILITIES_FEATURE not in message.get("features", []):
            _fail("missing:body_capabilities_v1")
        _validate_body_commands(message["capabilities"].get("commands"))


def _validate_err(message: Mapping[str, object]) -> None:
    if "seq" in message:
        _fail("unexpected:seq")
    _string(message, "code", allowed=frozenset({"auth", "ver"}))


def _validate_welcome(message: Mapping[str, object]) -> None:
    if "seq" in message:
        _fail("unexpected:seq")
    _integer(message, "ver", minimum=PROTOCOL_VERSION, maximum=PROTOCOL_VERSION)
    _integer(message, "epoch", minimum=0, maximum=MAX_BINARY_COUNTER)
    _string(message, "profile", allowed=PROFILES)
    if COMMAND_DEADLINE_FEATURE in message:
        _boolean(message, COMMAND_DEADLINE_FEATURE)
    if "external_speech" in message:
        _boolean(message, "external_speech")
        _optional_integer(message, "external_speech_ms", minimum=0, maximum=2147483647)


def validate_walk_controls(message: Mapping[str, object]) -> None:
    """A negotiated extension: speed percent OR stride percent and rate multiplier."""
    auto = "speed" in message
    manual = "stride" in message or "rate" in message
    if auto and manual:
        _fail("value:walk.controls.mixed")
    if manual and not ("stride" in message and "rate" in message):
        _fail("value:walk.controls.incomplete")
    if any(k in message for k in ("speed_percent", "stride_percent", "motion_rate")):
        _fail("value:walk.controls.use_speed_stride_rate")
    for name, lo, hi in (("speed", 0, 100 if message.get("gait") in {"crawl", "crab"} else 200), ("stride", 1, 100), ("rate", .25, 3)):
        if name in message:
            value = message[name]
            if type(value) not in (int, float) or not math.isfinite(value):
                _fail("type:walk." + name)
            if not lo <= value <= hi:
                _fail("range:walk." + name)
    if "forward" in message or "turn" in message or "lateral" in message:
        for name in ("forward", "turn"):
            value = message.get(name)
            if type(value) not in (int, float) or not math.isfinite(value):
                _fail("type:walk." + name)
            if not -100 <= value <= 100:
                _fail("range:walk." + name)
    if "lateral" in message:
        value = message["lateral"]
        if type(value) not in (int, float) or not math.isfinite(value):
            _fail("type:walk.lateral")
        if not -100 <= value <= 100:
            _fail("range:walk.lateral")
    if "gait" in message:
        _string(message, "gait", allowed=frozenset({"walk", "crawl", "run", "crab"}))
    if message.get("dir") in {"side_l", "side_r"} and message.get("gait") != "crab":
        _fail("value:walk.direction.gait")
    if "update" in message:
        _integer(message, "update", minimum=1, maximum=MAX_SEQUENCE)
        if not (auto or manual):
            _fail("value:walk.update.controls_required")
    source = message.get("source", "native")
    if source not in ("native", "host"):
        _fail("value:walk.source")
    if source == "host":
        if message.get("steps") != 0:
            _fail("value:walk.host_continuous")
        _finite_column(message, "twist", 3)
        if "update" in message and any(key in message for key in ("geometry", "reference_cd")):
            _fail("value:walk.fixed_reference")
        if "update" not in message:
            geometry = _string(message, "geometry")
            if not 1 <= len(geometry.encode("utf-8")) <= 95:
                _fail("range:geometry")
            _finite_column(message, "reference_cd", 12)
    elif any(key in message for key in ("geometry", "reference_cd", "twist")):
        _fail("value:walk.host_fields")


def _finite_column(message, name, count):
    values = message.get(name)
    if not isinstance(values, list) or len(values) != count or any(
            type(value) not in (int, float) or not math.isfinite(value) for value in values):
        _fail("invalid:" + name)


def _validate_walk_target(message):
    _seq(message)
    _integer(message, "walk", minimum=1, maximum=MAX_SEQUENCE)
    _integer(message, "sample", minimum=1, maximum=2**32-1)
    geometry = _string(message, "geometry")
    if not 1 <= len(geometry.encode("utf-8")) <= 95:
        _fail("range:geometry")
    _finite_column(message, "feet_mm", 12)


def _validate_intent(message: Mapping[str, object]) -> None:
    _seq(message)
    name = _string(message, "name", allowed=INTENT_NAMES)
    if "playback_rate" in message:
        if name not in {"sit", "stand", "emote"}:
            _fail("value:playback_rate.named_motion_required")
        _motion_rate(message, "playback_rate")
    if name == "look":
        _integer(message, "yaw", minimum=-90, maximum=90)
        _integer(message, "pitch", minimum=-45, maximum=45)
        _optional_integer(message, "ms", minimum=100, maximum=5000, default=400)
    elif name == "walk":
        _string(message, "dir", allowed=WALK_DIRECTIONS)
        _integer(message, "steps", minimum=0, maximum=10)
        validate_walk_controls(message)
    elif name == "emote":
        _asset(message, "asset")
    elif name == "face":
        if "release" in message:
            _boolean(message, "release")
        has_theme = any(key in message for key in ("style", "hue_deg", "tint_all"))
        if message.get("release") is True:
            if has_theme or "save" in message:
                _fail("unexpected:face_theme")
            if "expr" in message:
                _asset(message, "expr")
            _asset(message, "token")
        else:
            if "expr" in message:
                _asset(message, "expr")
            elif not has_theme or any(
                key in message for key in ("token", "if_token", "background", "timeout_ms")
            ):
                _fail("missing:expr")
            if "token" in message:
                _asset(message, "token")
        if "if_token" in message:
            _asset(message, "if_token")
        if "background" in message:
            _boolean(message, "background")
        if "timeout_ms" in message:
            _integer(message, "timeout_ms", minimum=0, maximum=0xFFFFFFFF)
        if "style" in message:
            _string(message, "style", allowed=FACE_STYLES)
        if "hue_deg" in message:
            hue_val = message["hue_deg"]
            if isinstance(hue_val, str):
                if hue_val != "auto":
                    _fail("value:hue_deg")
            else:
                _integer(message, "hue_deg", minimum=-1, maximum=359)
        if "tint_all" in message:
            _boolean(message, "tint_all")
        if "save" in message:
            if not has_theme:
                _fail("unexpected:save")
            _boolean(message, "save")
    elif name == "say":
        _asset(message, "asset")


def _validate_stop(message: Mapping[str, object]) -> None:
    _seq(message)
    if "detach" in message:
        _boolean(message, "detach")


def _validate_motion_plan(message: Mapping[str, object]) -> None:
    _seq(message)
    _integer(
        message,
        "map",
        minimum=MOTION_PLAN_JOINT_MAP,
        maximum=MOTION_PLAN_V2_JOINT_MAP,
    )
    v2 = message["map"] == MOTION_PLAN_V2_JOINT_MAP
    target_control = False
    if "control" in message:
        _string(message, "control", allowed=frozenset({"targets", "trajectory"}))
        if message["control"] == "trajectory":
            if not v2:
                _fail("value:control")
            _string(message,"trajectory",max_length=32)
            _string(message,"end",allowed=frozenset({"hold"}))
            return
        target_control = True
    signed_targets = v2 or target_control
    frames = _required(message, "frames")
    if not isinstance(frames, list):
        _fail("type:frames")
    if not 1 <= len(frames) <= MOTION_PLAN_MAX_FRAMES:
        _fail("range:frames")
    total_duration_ms = 0
    for frame in frames:
        if not isinstance(frame, list) or len(frame) != 2:
            _fail("type:frames.frame")
        duration_ms, targets = frame
        if type(duration_ms) is not int:
            _fail("type:frames.duration")
        if not (1 if signed_targets else MOTION_PLAN_MIN_FRAME_MS) <= duration_ms <= ((1 << 32) - 1 if signed_targets else MOTION_PLAN_MAX_FRAME_MS):
            _fail("range:frames.duration")
        total_duration_ms += duration_ms
        if not signed_targets and total_duration_ms > MOTION_PLAN_MAX_TOTAL_MS:
            _fail("range:frames.total_duration")
        if not isinstance(targets, list) or len(targets) != (MOTION_PLAN_V2_JOINTS if v2 else MOTION_PLAN_JOINTS):
            _fail("range:frames.targets")
        for target in targets:
            if type(target) is not int:
                _fail("type:frames.target")
            if not (-(1 << 31) if signed_targets else 0) <= target <= ((1 << 31) - 1 if signed_targets else MOTION_PLAN_MAX_CENTIDEGREES):
                _fail("range:frames.target")
    _string(message, "end", allowed=frozenset({"hold", "stand", "neutral"}))


def _int_list(
    message: Mapping[str, object],
    name: str,
    *,
    exact_len: int | None = None,
    min_len: int = 1,
    max_len: int = 240,
    minimum: int = -32000,
    maximum: int = 32000,
) -> list[int]:
    arr = _required(message, name)
    if not isinstance(arr, list):
        _fail(f"type:{name}")
    if exact_len is not None and len(arr) != exact_len:
        _fail(f"range:{name}")
    if not (min_len <= len(arr) <= max_len):
        _fail(f"range:{name}")
    for item in arr:
        if type(item) is not int:
            _fail(f"type:{name}")
        if not (minimum <= item <= maximum):
            _fail(f"range:{name}")
    return arr


def _validate_pose_program(message: Mapping[str, object]) -> None:
    _seq(message)
    segments = _required(message, "segments")
    if not isinstance(segments, list):
        _fail("type:segments")
    if not (1 <= len(segments) <= POSE_PROGRAM_MAX_SEGMENTS):
        _fail("range:segments")
    total_knots = 0
    for seg in segments:
        if not isinstance(seg, Mapping):
            _fail("type:segments.segment")
        kind = _string(seg, "k", allowed=frozenset({"pose", "spline", "osc", "hold"}))
        if kind == "pose":
            _int_list(seg, "q_cd", exact_len=MOTION_PLAN_V2_JOINTS)
            _integer(seg, "sup", minimum=1, maximum=15)
            _integer(seg, "spd", minimum=10, maximum=100)
            _integer(seg, "dur_ms", minimum=20, maximum=30000)
            if "stand" in seg:
                _boolean(seg, "stand")
            if "from_nonstand" in seg:
                _boolean(seg, "from_nonstand")
        elif kind == "spline":
            _integer(seg, "spd", minimum=10, maximum=100)
            dur_ms = _integer(seg, "dur_ms", minimum=20, maximum=30000)
            if "settle" in seg:
                _boolean(seg, "settle")
            if "stand" in seg:
                _boolean(seg, "stand")
            t_ms = _int_list(seg, "t_ms", min_len=2, max_len=POSE_PROGRAM_MAX_KNOTS, minimum=0, maximum=30000)
            k_cnt = len(t_ms)
            total_knots += k_cnt
            if total_knots > POSE_PROGRAM_MAX_KNOTS:
                _fail("range:segments.knots")
            _int_list(seg, "sup", exact_len=k_cnt, minimum=1, maximum=15)
            _int_list(seg, "q_cd", exact_len=k_cnt * MOTION_PLAN_V2_JOINTS)
            _int_list(seg, "m_dps_x10", exact_len=k_cnt * MOTION_PLAN_V2_JOINTS)
            if t_ms[0] != 0 or t_ms[-1] != dur_ms or any(t_ms[i] <= t_ms[i - 1] for i in range(1, k_cnt)):
                _fail("value:segments.t_ms")
        elif kind == "osc":
            _int_list(seg, "base_cd", exact_len=MOTION_PLAN_V2_JOINTS)
            _int_list(seg, "end_cd", exact_len=MOTION_PLAN_V2_JOINTS)
            _int_list(seg, "amp_cd", exact_len=MOTION_PLAN_V2_JOINTS)
            _integer(seg, "mask", minimum=1, maximum=4095)
            _integer(seg, "hz_milli", minimum=100, maximum=6000)
            _integer(seg, "cycles_x100", minimum=10, maximum=5000)
            _integer(seg, "sup", minimum=1, maximum=15)
            _integer(seg, "spd", minimum=10, maximum=100)
            _integer(seg, "dur_ms", minimum=20, maximum=30000)
        elif kind == "hold":
            _integer(seg, "dur_ms", minimum=20, maximum=30000)


def _validate_tts(message: Mapping[str, object]) -> None:
    _seq(message)
    _string(message, "op", allowed=frozenset({"start", "end", "cancel"}))


def _validate_cam(message: Mapping[str, object]) -> None:
    _seq(message)
    _boolean(message, "on")
    _integer(message, "fps", minimum=0, maximum=15)
    _string(message, "res", allowed=CAMERA_STREAM_RESOLUTIONS)
    if "snapshot_res" in message:
        _string(message, "snapshot_res", allowed=CAMERA_SNAPSHOT_RESOLUTIONS)
    if "max_exposure_us" in message:
        _integer(message, "max_exposure_us", minimum=0, maximum=0xFFFFFFFF)
    if any(key in message for key in ("exposure_us", "gain_x16", "jpeg_quality")):
        exposure = _integer(message, "exposure_us", minimum=0, maximum=1000000)
        gain = _integer(message, "gain_x16", minimum=0, maximum=1023)
        _integer(message, "jpeg_quality", minimum=1, maximum=100)
        if (exposure and exposure < 100) or (gain and gain < 16):
            _fail("range:camera_controls")


def _validate_snap(message: Mapping[str, object]) -> None:
    _seq(message)


def _audio_gain(message: Mapping[str, object]) -> None:
    gain = _integer(message, "gain_db", minimum=0, maximum=42)
    if gain % 6:
        _fail("range:gain_db")


def _unit_level(message: Mapping[str, object], name: str) -> None:
    if not 0 <= _number(message, name) <= 1:
        _fail(f"range:{name}")


def _validate_mic(message: Mapping[str, object]) -> None:
    _seq(message)
    _boolean(message, "on")
    _string(message, "gate", allowed=MIC_GATES)
    if "gain_db" in message:
        _audio_gain(message)
    _speech_settings(message)


def _speech_settings(message: Mapping[str, object]) -> None:
    _optional_integer(message, "vad_mode", minimum=0, maximum=4)
    for name in ("silence_ms", "max_recording_ms"):
        if name in message:
            if _integer(message, name, minimum=20, maximum=15000) % 20:
                _fail(f"range:{name}")


def _validate_speaker(message: Mapping[str, object]) -> None:
    _seq(message)
    _integer(message, "volume_percent", minimum=0, maximum=100)


def _validate_wake(message: Mapping[str, object]) -> None:
    _seq(message)
    _boolean(message, "enabled")
    _asset(message, "model")
    if "threshold" in message:
        _unit_level(message, "threshold")


def _validate_profile(message: Mapping[str, object]) -> None:
    _seq(message)
    _string(message, "name", allowed=PROFILES)


def _validate_state(message: Mapping[str, object]) -> None:
    _seq(message)
    name = _string(message, "name", allowed=frozenset({"idle", "doze", "sleep"}))
    if name == "sleep":
        _integer(message, "sleep_s", minimum=60, maximum=86400)


def _validate_ping_or_pong(message: Mapping[str, object]) -> None:
    if "seq" in message:
        _fail("unexpected:seq")
    _optional_integer(message, "clock_ms", minimum=0, maximum=MAX_MONOTONIC_MS)
    if "external_speech" in message:
        _boolean(message, "external_speech")
        _optional_integer(message, "external_speech_ms", minimum=0, maximum=2147483647)
    if "audio" in message:
        audio = message["audio"]
        if not isinstance(audio, Mapping):
            _fail("type:audio")
        _boolean(audio, "on")
        _boolean(audio, "listening")
        _boolean(audio, "wake_enabled")
        for name in ("capturing", "speaker_busy", "external_speech"):
            if name in audio:
                _boolean(audio, name)
        _string(audio, "gate", allowed=MIC_GATES)
        _audio_gain(audio)
        _optional_integer(audio, "speaker_volume_percent", minimum=0, maximum=100)
        _speech_settings(audio)
        for name in ("rms", "peak", "wake_threshold"):
            _unit_level(audio, name)


def _calibration_joint(message: Mapping[str, object]) -> None:
    _integer(message, "id", minimum=0, maximum=11)
    _integer(message, "channel", minimum=-1, maximum=11)
    _integer(message, "home_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
    _boolean(message, "invert")
    if ("home_cd" in message) != ("us_per_degree" in message):
        _fail("missing:us_per_degree" if "home_cd" in message else "missing:home_cd")
    if "home_cd" in message:
        _integer(message, "home_cd", minimum=-36000, maximum=36000)
        scale = _number(message, "us_per_degree")
        if not 0 < scale <= 100:
            _fail("range:us_per_degree")


def _validate_calibration(message: Mapping[str, object]) -> None:
    _seq(message)
    operation = _string(message, "op", allowed=frozenset({"get", "set", "move", "home", "save"}))
    if operation != "set" and ("home_cd" in message or "us_per_degree" in message):
        _fail("unexpected:calibration.mapping")
    if operation == "set":
        _calibration_joint(message)
    elif operation == "move":
        _integer(message, "id", minimum=0, maximum=11)
        _integer(message, "pulse_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
    elif operation == "home":
        _optional_integer(message, "id", minimum=0, maximum=11)
    elif "id" in message:
        _fail("unexpected:id")


def _validate_calibration_status(message: Mapping[str, object]) -> None:
    _seq(message)
    dirty, saved = _boolean(message, "dirty"), _boolean(message, "saved")
    if dirty and saved:
        _fail("value:calibration.saved")
    _boolean(message, "ready")
    _optional_string(message, "reason", max_length=160)
    if ("pulse_min_us" in message) != ("pulse_max_us" in message):
        _fail("missing:pulse_max_us" if "pulse_min_us" in message else "missing:pulse_min_us")
    if "pulse_min_us" in message:
        minimum = _integer(message, "pulse_min_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
        maximum = _integer(message, "pulse_max_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
        if minimum > maximum:
            _fail("range:calibration.pulse_bounds")
    for flag in ("profile_confirmed", "shaft_travel_measured"):
        if flag in message:
            _boolean(message, flag)
    _optional_string(message, "servo_profile_id", max_length=96)
    _optional_integer(message, "recommended_reference_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
    if "provisional_us_per_degree" in message:
        value = _number(message, "provisional_us_per_degree")
        if not 0 < value <= 100:
            _fail("range:provisional_us_per_degree")
    joints = _required(message, "joints")
    if not isinstance(joints, list) or len(joints) not in (MOTION_PLAN_JOINTS, MOTION_PLAN_V2_JOINTS):
        _fail("range:calibration.joints")
    seen_ids: set[int] = set()
    channels: set[int] = set()
    for joint in joints:
        if not isinstance(joint, Mapping):
            _fail("type:calibration.joint")
        _calibration_joint(joint)
        if "recommended_home_us" in joint:
            _integer(joint, "recommended_home_us", minimum=1, maximum=MAX_CALIBRATION_PULSE_US)
        if "recommended_home_cd" in joint:
            _integer(joint, "recommended_home_cd", minimum=-36000, maximum=36000)
        _integer(joint, "pulse_us", minimum=0, maximum=MAX_CALIBRATION_PULSE_US)
        if joint["id"] in seen_ids or (joint["channel"] >= 0 and joint["channel"] in channels):
            _fail("value:calibration.duplicate")
        seen_ids.add(joint["id"])
        channels.add(joint["channel"])


def _motion_rate(message: Mapping[str, object], key: str = "rate") -> None:
    if _number(message, key) <= 0:
        _fail("range:" + key)


def _balance_tuning(message: Mapping[str, object]) -> None:
    for key in BALANCE_TUNING_FIELDS:
        value = _number(message, key)
        if key in {"strength", "damping"} and value < 0:
            _fail("range:" + key)


def _validate_balance(message: Mapping[str, object]) -> None:
    _seq(message)
    operation = _string(message, "op", allowed=frozenset({"get", "save", "calibrate_gyro", "walking"}))
    if operation == "walking":
        _boolean(message, "enabled")
        if BALANCE_TUNING_FIELDS.intersection(message):
            _fail("walking does not change self-leveling")
    elif operation == "save":
        _boolean(message, "enabled")
        if BALANCE_TUNING_FIELDS.intersection(message):
            _balance_tuning(message)
    elif {"enabled", *BALANCE_TUNING_FIELDS}.intersection(message):
        _fail("unexpected enabled setting")


def _validate_balance_status(message: Mapping[str, object]) -> None:
    _seq(message)
    for key in ("enabled", "saved", "active"):
        _boolean(message, key)
    for key in ("walking_enabled", "walking_saved"):
        if key in message:
            _boolean(message, key)
    if (BALANCE_TUNING_FIELDS | {"tuning_saved"}).intersection(message):
        _balance_tuning(message)
        _boolean(message, "tuning_saved")


def _validate_motion_speed(message: Mapping[str, object]) -> None:
    _seq(message)
    operation = _string(message, "op", allowed=frozenset({"get", "save"}))
    fields = {"rate", "joint_speed_limit_deg_s"}.intersection(message)
    if operation == "save":
        if len(fields) != 1:
            _fail("save requires one speed setting")
        _motion_rate(message, next(iter(fields)))
    elif fields:
        _fail("unexpected speed setting")


def _validate_motion_speed_status(message: Mapping[str, object]) -> None:
    _seq(message)
    _motion_rate(message)
    _boolean(message, "saved")
    if "joint_speed_limit_deg_s" in message:
        _motion_rate(message, "joint_speed_limit_deg_s")
        _boolean(message, "joint_speed_limit_saved")


def _settings_text(message: Mapping[str, object], name: str, maximum: int, minimum: int = 0) -> str:
    value = _string(message, name, min_length=minimum, max_length=maximum)
    if "\x00" in value or len(value.encode("utf-8")) > maximum:
        _fail(f"range:{name}")
    return value


def _wifi_password(value: str, *, raw_key: bool = False) -> None:
    if not value:
        return
    if raw_key and len(value) == 64 and all(c in "0123456789abcdefABCDEF" for c in value):
        return
    if not (8 <= len(value) <= 63 and all(32 <= ord(c) <= 126 for c in value)):
        _fail("Wi-Fi requires 8–63 ASCII characters, a 64-digit hex key, or an empty password for an open network")


def _settings_endpoint(message: Mapping[str, object]) -> None:
    endpoint = _settings_text(message, "endpoint", 255, 0)
    if endpoint and not re.fullmatch(r"wss?://[^/@?#\s]+/robot", endpoint):
        _fail("endpoint must be empty for LAN discovery, ws://host:port/robot, or wss://host/robot")


def _validate_robot_settings(message: Mapping[str, object]) -> None:
    _seq(message)
    op = _string(message, "op", allowed=frozenset({"get", "network", "remove", "security", "apply"}))
    allowed = {"t", "seq", "epoch", "deadline_ms", "op"}
    if op != "get":
        allowed.add("revision")
        _integer(message, "revision", minimum=0, maximum=2**32-1)
    if op in {"network", "remove"}:
        allowed.add("index")
        _integer(message, "index", minimum=0, maximum=3)
    if op == "network":
        allowed.update({"ssid", "endpoint", "wifi_password"})
        _settings_text(message, "ssid", 32, 1)
        _settings_endpoint(message)
        if "wifi_password" in message:
            _wifi_password(_settings_text(message, "wifi_password", 64), raw_key=True)
    if op == "security":
        allowed.update({"robot_token", "setup_password"})
        if not {"robot_token", "setup_password"} & message.keys():
            _fail("select a credential to change")
        if "robot_token" in message:
            _settings_text(message, "robot_token", 128, 1)
        if "setup_password" in message:
            _wifi_password(_settings_text(message, "setup_password", 63))
    if set(message) - allowed:
        _fail("unexpected robot settings fields")


def _validate_robot_settings_status(message: Mapping[str, object]) -> None:
    _seq(message)
    _integer(message, "revision", minimum=0, maximum=2**32-1)
    _integer(message, "active_index", minimum=-1, maximum=3)
    _boolean(message, "pending_restart")
    _boolean(message, "setup_open")
    networks = message.get("networks")
    if not isinstance(networks, list) or len(networks) > 4:
        _fail("invalid networks")
    indices = set()
    for profile in networks:
        if not isinstance(profile, dict) or set(profile) != {"index", "ssid", "endpoint", "open"}:
            _fail("invalid network profile")
        index = _integer(profile, "index", minimum=0, maximum=3)
        if index in indices:
            _fail("duplicate network slot")
        indices.add(index)
        _settings_text(profile, "ssid", 32, 1)
        _settings_endpoint(profile)
        _boolean(profile, "open")
    if set(message) != {"t", "seq", "revision", "active_index", "pending_restart", "setup_open", "networks"}:
        _fail("unexpected settings readback fields")


def _validate_storage(message: Mapping[str, object]) -> None:
    _seq(message)
    _string(message, "op", allowed=frozenset({"get", "retry", "clear"}))


def _validate_storage_status(message: Mapping[str, object]) -> None:
    _seq(message)
    _boolean(message, "available")
    _boolean(message, "mounted")
    _boolean(message, "busy")
    total = _integer(message, "total_bytes", minimum=0, maximum=MAX_MONOTONIC_MS)
    _integer(message, "free_bytes", minimum=0, maximum=total)
    _integer(message, "dropped_records", minimum=0, maximum=MAX_MONOTONIC_MS)
    _string(message, "error", min_length=0, max_length=160)


def _validate_mode(message: Mapping[str, object]) -> None:
    _seq(message)
    _string(message, "name", allowed=frozenset({"calibrate", "normal"}))


def _validate_servo(message: Mapping[str, object]) -> None:
    _seq(message)
    _integer(message, "id", minimum=0, maximum=7)
    _number(message, "deg")
    _integer(message, "ms", minimum=0, maximum=5000)


def _validate_limits(message: Mapping[str, object]) -> None:
    _seq(message)
    _integer(message, "id", minimum=0, maximum=7)
    minimum = _number(message, "min")
    maximum = _number(message, "max")
    center = _number(message, "center")
    _boolean(message, "invert")
    if minimum > maximum or center < minimum or center > maximum:
        _fail("range:limits")


def _validate_pose_save(message: Mapping[str, object]) -> None:
    _seq(message)
    _asset(message, "name")
    servos = _required(message, "servos")
    if not isinstance(servos, list) or not 1 <= len(servos) <= 8:
        _fail("type:servos")
    seen: set[int] = set()
    for entry in servos:
        if not isinstance(entry, list) or len(entry) != 2:
            _fail("type:servos")
        servo_id, degrees = entry
        if type(servo_id) is not int or not 0 <= servo_id <= 7:
            _fail("range:servos.id")
        if type(degrees) not in {int, float} or not math.isfinite(degrees):
            _fail("type:servos.deg")
        if servo_id in seen:
            _fail("value:servos.duplicate")
        seen.add(servo_id)


def _validate_cal_save(message: Mapping[str, object]) -> None:
    _seq(message)


def _validate_ack(message: Mapping[str, object]) -> None:
    _seq(message)
    _optional_integer(message, "sleep_s", minimum=60, maximum=86400)


def _validate_nak(message: Mapping[str, object]) -> None:
    code = _string(message, "code", allowed=NAK_CODES)
    if "seq" in message:
        _seq(message)
    elif code != "malformed":
        _fail("missing:seq")
    _optional_string(message, "msg", max_length=160)


def _validate_done(message: Mapping[str, object]) -> None:
    _seq(message)
    if "position_verified" in message:
        _boolean(message, "position_verified")
    _optional_integer(message, "target_adjusted_joints", minimum=0, maximum=4095)


def _validate_cancelled(message: Mapping[str, object]) -> None:
    _seq(message)
    _string(message, "code", allowed=CANCEL_CODES)


def _validate_status(message: Mapping[str, object]) -> None:
    if "capabilities" in message:
        _validate_capabilities(message["capabilities"])
    _number(message, "vbat")
    _integer(message, "rssi", minimum=-127, maximum=0)
    _string(message, "state", allowed=BODY_STATES)
    _integer(message, "uptime", minimum=0)
    _integer(message, "heap", minimum=0)
    _boolean(message, "sd")
    if "camera_ready" in message:
        _boolean(message, "camera_ready")
    _integer(message, "cam_drops", minimum=0)
    _integer(message, "spk_underruns", minimum=0)
    _integer(message, "mic_drops", minimum=0)
    if "wake_enabled" in message:
        _boolean(message, "wake_enabled")
    if "wake_model" in message:
        _asset(message, "wake_model")
    if "wake_ready" in message:
        _boolean(message, "wake_ready")
    if "mode" in message:
        _string(message, "mode", allowed=frozenset({"normal", "calibrate"}))
    for field in ("output_ready", "output_armed", "calibration_dirty", "calibration_saved",
                  "power_monitor_ready", "microphone_ready", "speaker_ready", "display_ready",
                  "face_tint_all", "face_style_saved"):
        if field in message:
            _boolean(message, field)
    if "face" in message:
        _asset(message, "face")
    if "face_style" in message:
        _string(message, "face_style", allowed=FACE_STYLES)
    if "face_hue" in message:
        _integer(message, "face_hue", minimum=-1, maximum=359)
    _optional_integer(message, "output_fault", minimum=0, maximum=255)


def _validate_event(message: Mapping[str, object]) -> None:
    name = _string(message, "name", allowed=EVENT_NAMES)
    if name == "servo_feedback":
        data = message.get("data")
        if not isinstance(data, dict):
            _fail("missing:servo_feedback.data")
        for key in ("enabled", "usable", "supply_voltage_available"):
            _boolean(data, key)
        for key in ("calibrated_mask", "unavailable_mask", "clipped_mask",
                    "below_calibration_mask", "above_calibration_mask"):
            _integer(data, key, minimum=0, maximum=4095)
        for key in ("scan", "clock_us"):
            _integer(data, key, minimum=0, maximum=2**64-1)
        _string(data, "adc_error")
        volts = data.get("signal_millivolts")
        if not isinstance(volts, list) or len(volts) != 12 or any(
                value is not None and (type(value) is not int or value < 0) for value in volts):
            _fail("invalid:servo_feedback.signal_millivolts")
    if name in {"servo_stall", "idle_rest"}:
        _string(message, "event_id")
        _integer(message, "clock_us", minimum=0, maximum=2**64-1)
        _integer(message, "seq", minimum=0, maximum=MAX_SEQUENCE)
    if name == "servo_stall":
        _integer(message, "joint_mask", minimum=1, maximum=4095)
        _boolean(message, "outputs_released")
    if name == "imu":
        data = message.get("data")
        if not isinstance(data, dict):
            _fail("missing:imu.data")
        for key in ("timestamp_us", "age_us", "boot_id"):
            _integer(data, key, minimum=0, maximum=2**64-1)
        for key in ("available", "fresh", "startup", "calibration_applied"):
            _boolean(data, key)
        for key, count in (("orientation_wxyz", 4), ("acceleration_m_s2", 3), ("angular_rate_rad_s", 3)):
            values = data.get(key)
            if not isinstance(values, list) or len(values) != count or any(
                type(v) not in (int, float) or not math.isfinite(v) for v in values):
                _fail(f"invalid:imu.{key}")
        if "joint_feedback" in data:
            feedback = data["joint_feedback"]
            if not isinstance(feedback, dict):
                _fail("invalid:imu.joint_feedback")
            joint_map = _integer(feedback, "map", minimum=MOTION_PLAN_JOINT_MAP, maximum=MOTION_PLAN_V2_JOINT_MAP)
            expected_joints = MOTION_PLAN_V2_JOINTS if joint_map == MOTION_PLAN_V2_JOINT_MAP else MOTION_PLAN_JOINTS
            mask_max = (1 << expected_joints) - 1
            _boolean(feedback, "enabled")
            for key in ("device_us", "scan", "scan_us", "revision"):
                _integer(feedback, key, minimum=0, maximum=2**64-1)
            for key in ("usable_mask", "commanded_mask", "stalled_joints", "calibrated_mask",
                        "unavailable_mask", "clipped_mask", "below_calibration_mask", "above_calibration_mask"):
                _integer(feedback, key, minimum=0, maximum=mask_max)
            samples = feedback.get("sampled_us")
            if not isinstance(samples, list) or len(samples) != expected_joints or any(
                    type(value) is not int or not 0 <= value <= feedback["device_us"] for value in samples):
                _fail("invalid:imu.joint_feedback.sampled_us")
            for key,maximum in (("raw_adc",4095),("signal_millivolts",None)):
                if key not in feedback:continue
                values=feedback[key]
                if not isinstance(values,list) or len(values)!=expected_joints or any(
                        value is not None and (type(value) is not int or value<0 or
                            (maximum is not None and value>maximum)) for value in values):
                    _fail(f"invalid:imu.joint_feedback.{key}")
            for key in ("filtered_model_deg", "velocity_deg_s", "commanded_model_deg"):
                values = feedback.get(key)
                mask = feedback["commanded_mask" if key == "commanded_model_deg" else "usable_mask"]
                if not isinstance(values, list) or len(values) != expected_joints:
                    _fail(f"invalid:imu.joint_feedback.{key}")
                for index, value in enumerate(values):
                    if mask & (1 << index):
                        if type(value) not in (int, float) or not math.isfinite(value):
                            _fail(f"invalid:imu.joint_feedback.{key}")
                    elif value is not None and (key == "commanded_model_deg" or
                            type(value) not in (int,float) or not math.isfinite(value)):
                        _fail(f"invalid:imu.joint_feedback.{key}")
    if "origin_id" in message:
        if name not in {"vad_open", "vad_close"}:
            _fail("unexpected:origin_id")
        _integer(message, "origin_id", minimum=0, maximum=MAX_BINARY_COUNTER)
    if name in {"room_chat", "assistant_text", "user_transcript"}:
        _string(message, "text", max_length=2000)
    if name == "bridge_status":
        for key in ("ai_connected", "ai_selected", "ai_fenced", "freestyle_ready"):
            _boolean(message, key)
    if name == "sim_command":
        _string(message, "req_id", max_length=80)
        target = _string(message, "target", allowed=SIM_ROUTER_TARGETS)
        op = _string(message, "op", max_length=24)
        if "text" in message and message["text"] is not None:
            _string(message, "text", min_length=0, max_length=2000)
        if "dsl" in message and message["dsl"] is not None:
            _string(message, "dsl", max_length=2000)
        if "intent" in message and message["intent"] is not None:
            if not isinstance(message["intent"], Mapping) or len(message["intent"]) > 24:
                _fail("type:sim_command.intent")
        if "params" in message and message["params"] is not None:
            if not isinstance(message["params"], Mapping) or len(message["params"]) > 24:
                _fail("type:sim_command.params")
        if target == "fence" and op == "set":
            _boolean(message, "ai_fenced")
        elif "ai_fenced" in message and message["ai_fenced"] is not None:
            _boolean(message, "ai_fenced")
    if name == "sim_command_result":
        _string(message, "req_id", max_length=80)
        _string(message, "target", allowed=SIM_ROUTER_TARGETS)
        _string(message, "status", allowed=SIM_ROUTER_STATUSES)
        _string(message, "message", max_length=2000)
        if "job_id" in message and message["job_id"] is not None:
            _string(message, "job_id", max_length=80)
        if "provider" in message and message["provider"] is not None:
            _string(message, "provider", max_length=64)
        if "dsl" in message and message["dsl"] is not None:
            _string(message, "dsl", max_length=2000)
        if "elapsed_ms" in message and message["elapsed_ms"] is not None:
            elapsed = _number(message, "elapsed_ms")
            if elapsed < 0:
                _fail("range:elapsed_ms")
        if "ai_fenced" in message and message["ai_fenced"] is not None:
            _boolean(message, "ai_fenced")
        if "seq" in message and message["seq"] is not None:
            _integer(message, "seq", minimum=1, maximum=MAX_SEQUENCE)


def _validate_cam_meta(message: Mapping[str, object]) -> None:
    _string(message, "res", allowed=CAMERA_RESOLUTIONS)
    _integer(message, "fps", minimum=0, maximum=15)
    _integer(message, "counter_base", minimum=0, maximum=MAX_BINARY_COUNTER)
    if "frame_completed_us" in message:
        _integer(message, "frame_completed_us", minimum=1, maximum=(1 << 63) - 1)
    if "boot_id" in message:
        _integer(message, "boot_id", minimum=0, maximum=MAX_BINARY_COUNTER)
    has_origin = "origin" in message
    has_origin_id = "origin_id" in message
    if has_origin != has_origin_id:
        _fail("missing:camera_origin_pair")
    if has_origin:
        origin = _string(message, "origin", allowed=CAMERA_ORIGINS)
        minimum = 0 if origin == "audio" else 1
        maximum = MAX_BINARY_COUNTER if origin == "audio" else MAX_SEQUENCE
        _integer(message, "origin_id", minimum=minimum, maximum=maximum)


VALIDATORS: dict[str, Callable[[Mapping[str, object]], None]] = {
    "hello": _validate_hello,
    "err": _validate_err,
    "welcome": _validate_welcome,
    "intent": _validate_intent,
    "walk_target": _validate_walk_target,
    "pose_program": _validate_pose_program,
    "stop": _validate_stop,
    "motion_plan": _validate_motion_plan,
    "tts": _validate_tts,
    "cam": _validate_cam,
    "snap": _validate_snap,
    "mic": _validate_mic,
    "speaker": _validate_speaker,
    "wake": _validate_wake,
    "profile": _validate_profile,
    "state": _validate_state,
    "ping": _validate_ping_or_pong,
    "mode": _validate_mode,
    "servo": _validate_servo,
    "limits": _validate_limits,
    "pose_save": _validate_pose_save,
    "cal_save": _validate_cal_save,
    "calibration": _validate_calibration,
    "calibration_status": _validate_calibration_status,
    "balance": _validate_balance,
    "balance_status": _validate_balance_status,
    "motion_speed": _validate_motion_speed,
    "motion_speed_status": _validate_motion_speed_status,
    "robot_settings": _validate_robot_settings,
    "robot_settings_status": _validate_robot_settings_status,
    "storage": _validate_storage,
    "storage_status": _validate_storage_status,
    "ack": _validate_ack,
    "nak": _validate_nak,
    "done": _validate_done,
    "cancelled": _validate_cancelled,
    "status": _validate_status,
    "event": _validate_event,
    "cam_meta": _validate_cam_meta,
    "pong": _validate_ping_or_pong,
}


def validate_control_message(message: object) -> None:
    if not isinstance(message, Mapping):
        _fail("type:message")
    message_type = _string(message, "t", max_length=24)
    validator = VALIDATORS.get(message_type)
    if validator is None:
        _fail("value:t")
    if "playback_rate" in message and message_type != "intent":
        _fail("value:playback_rate.named_motion_required")
    validator(message)
    # Negotiated extensions are also typed when present on an older message.
    _optional_integer(message, "epoch", minimum=0, maximum=MAX_BINARY_COUNTER)
    _optional_integer(message, "deadline_ms", minimum=0, maximum=MAX_MONOTONIC_MS)


def validate_binary_frame(frame: bytes) -> BinaryFrame:
    try:
        return decode_binary_frame(frame)
    except BinaryFrameError as error:
        _fail(error.reason)
