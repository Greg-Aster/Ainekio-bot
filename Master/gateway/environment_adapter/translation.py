from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from gateway.body_capabilities import CRAB_DIRECTIONS
from protocol.control_v1 import ProtocolValidationError, validate_walk_controls

LOCOMOTION_GAIT_COMMANDS = frozenset({"walk", "backward", "left", "right", "crawl", "run", *CRAB_DIRECTIONS})
PARAMETERIZED_MOTION_PRESETS = frozenset(
    {
        "stand",
        "sit",
        "crouch",
        "lay_down",
        "rest",
        "orient",
        "head_tilt",
        "nod",
        "perk_up",
        "wave",
        "bow",
        "stretch",
        "shrug",
    }
)
REQUEST_MOTION_INTENT_FIELDS = frozenset(
    {
        "preset",
        "yaw_deg",
        "pitch_deg",
        "roll_deg",
        "dx_mm",
        "dy_mm",
        "dz_mm",
        "stance_width_deg",
        "side",
        "cycles",
        "hold_s",
        "speed_pct",
        "face",
    }
)


def _validate_request_motion_dsl(raw_dsl: str) -> str:
    repo_root = str(Path(__file__).resolve().parents[3])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from experiments.freestyle.neural_pose.goals import validate_freestyle_dsl

    try:
        return validate_freestyle_dsl(raw_dsl)
    except ValueError as exc:
        raise ProtocolValidationError("syntax:dsl") from exc


@dataclass(frozen=True)
class BridgeAction:
    kind: str
    name: str | None = None
    params: dict[str, object] = field(default_factory=dict)


def translate_environment_action(action: Mapping[str, object], *, model: str | None = None) -> BridgeAction | None:
    try:
        return _translate_environment_action(action, model=model)
    except ProtocolValidationError:
        return None


def _translate_environment_action(action: Mapping[str, object], *, model: str | None = None) -> BridgeAction | None:
    if "continuous" in action and type(action["continuous"]) is not bool:
        raise ProtocolValidationError("type:continuous")
    if "detach" in action and type(action["detach"]) is not bool:
        raise ProtocolValidationError("type:detach")
    action_type = _normalized(action.get("type"))
    if action_type == "requestmotion":
        return _translate_request_motion(action)
    if action_type == "faceexpression":
        expression = action.get("expression")
        if action.get("displayRelease") is not True and (not isinstance(expression, str) or not expression.strip()):
            return None
        params = {"expr": expression.strip()} if isinstance(expression, str) and expression.strip() else {}
        for source, target in (("displayToken", "token"), ("displayIfToken", "if_token"), ("displayTimeoutMs", "timeout_ms"),
                               ("displayBackground", "background"), ("displayRelease", "release")):
            if source in action and action[source] is not None:
                params[target] = action[source]
        return BridgeAction("intent", "face", params)
    if action_type == "captureimage":
        return BridgeAction("snapshot", "captureImage")
    if action_type == "sendtext":
        text = action.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        return BridgeAction("text", params={"text": text})
    if action_type in {"stop", "release"}:
        detach = action_type == "release" or action.get("detach") is True
        return BridgeAction("stop", "release", {"detach": True}) if detach else BridgeAction("stop")
    if action_type == "move":
        return _translate_move(action, model=model)
    return None


def _translate_request_motion(action: Mapping[str, object]) -> BridgeAction | None:
    raw_desc = action.get("description")
    if raw_desc is not None and not isinstance(raw_desc, str):
        raise ProtocolValidationError("type:description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""

    raw_dsl = action.get("dsl")
    canonical_dsl: str | None = None
    if raw_dsl is not None:
        if not isinstance(raw_dsl, str):
            raise ProtocolValidationError("type:dsl")
        if raw_dsl.strip():
            canonical_dsl = _validate_request_motion_dsl(raw_dsl)

    raw_intent: dict[str, object] = {}
    nested = action.get("intent")
    if nested is not None:
        if not isinstance(nested, Mapping):
            raise ProtocolValidationError("type:intent")
        unknown_nested = set(nested) - REQUEST_MOTION_INTENT_FIELDS
        if unknown_nested:
            raise ProtocolValidationError("unknown:intent")
        raw_intent.update(nested)
    for key in REQUEST_MOTION_INTENT_FIELDS:
        if key in action and action[key] is not None:
            raw_intent[key] = action[key]

    intent: dict[str, object] = {}
    if raw_intent:
        if raw_intent.get("preset") is not None:
            if not isinstance(raw_intent["preset"], str):
                raise ProtocolValidationError("type:preset")
            preset = raw_intent["preset"].strip().lower().replace("-", "_").replace(" ", "_")
            if preset:
                if preset not in PARAMETERIZED_MOTION_PRESETS:
                    raise ProtocolValidationError("enum:preset")
                intent["preset"] = preset
        for num_key in (
            "yaw_deg",
            "pitch_deg",
            "roll_deg",
            "dx_mm",
            "dy_mm",
            "dz_mm",
            "stance_width_deg",
            "hold_s",
            "speed_pct",
        ):
            if raw_intent.get(num_key) is not None:
                val = raw_intent[num_key]
                if type(val) not in (int, float) or not math.isfinite(float(val)):
                    raise ProtocolValidationError(f"type:{num_key}")
                fval = float(val)
                if num_key == "hold_s" and not (0.0 <= fval <= 10.0):
                    raise ProtocolValidationError("range:hold_s")
                if num_key == "speed_pct" and not (10.0 <= fval <= 100.0):
                    raise ProtocolValidationError("range:speed_pct")
                intent[num_key] = fval
        if raw_intent.get("cycles") is not None:
            cval = raw_intent["cycles"]
            if type(cval) is not int or not (1 <= cval <= 6):
                raise ProtocolValidationError("range:cycles")
            intent["cycles"] = int(cval)
        if raw_intent.get("side") is not None:
            if not isinstance(raw_intent["side"], str):
                raise ProtocolValidationError("type:side")
            side = raw_intent["side"].strip().lower()
            if side:
                if side not in ("left", "right"):
                    raise ProtocolValidationError("enum:side")
                intent["side"] = side
        if raw_intent.get("face") is not None:
            if not isinstance(raw_intent["face"], str) or not raw_intent["face"].strip():
                raise ProtocolValidationError("type:face")
            intent["face"] = raw_intent["face"].strip()

    has_structured = "preset" in intent or any(
        k in intent
        for k in ("yaw_deg", "pitch_deg", "roll_deg", "dx_mm", "dy_mm", "dz_mm", "stance_width_deg")
    )
    if canonical_dsl is not None:
        if not description:
            preview = "; ".join(canonical_dsl.splitlines()[:3])
            description = f"dsl ({preview})"
        params_out: dict[str, object] = {"description": description, "dsl": canonical_dsl}
        if has_structured:
            params_out["intent"] = intent
        return BridgeAction("request_motion", "requestMotion", params_out)

    if not has_structured:
        if raw_intent:
            # Modifier-only fields without preset/attitude nor free-form description are invalid when description empty
            if not description:
                return None
        elif not description:
            return None
        return BridgeAction("request_motion", "requestMotion", {"description": description})

    if not description:
        preset_label = str(intent.get("preset") or "orient")
        parts = [
            f"{label}={float(intent[k]):.1f}"
            for k, label in (
                ("yaw_deg", "yaw"),
                ("pitch_deg", "pitch"),
                ("roll_deg", "roll"),
                ("dx_mm", "dx"),
                ("dy_mm", "dy"),
                ("dz_mm", "dz"),
                ("stance_width_deg", "wid"),
            )
            if k in intent
        ]
        if "side" in intent:
            parts.append(f"side={intent['side']}")
        if "cycles" in intent:
            parts.append(f"cycles={intent['cycles']}")
        description = f"{preset_label} ({', '.join(parts)})" if parts else preset_label

    return BridgeAction("request_motion", "requestMotion", {"description": description, "intent": intent})


def _translate_move(action: Mapping[str, object], *, model: str | None = None) -> BridgeAction | None:
    goal = action.get("locomotionGoal")
    if model in ("v2-12servo", "v3-12servo") and action.get("gait") == "crab" and isinstance(goal, Mapping) and goal.get("kind") == "distance":
        direction = {"forward": "fwd", "back": "back", "left": "side_l", "right": "side_r"}.get(goal.get("direction"))
        return BridgeAction("intent", "walk", _walk_params(action, direction)) if direction else None
    direction = _normalized(action.get("direction") or "forward")
    if direction in {"left", "turnleft", "right", "turnright"}:
        side = "left" if direction in {"left", "turnleft"} else "right"
        return _translate_turn(action, side, model=model)
    directions = {
        "forward": "fwd",
        "ahead": "fwd",
        "up": "fwd",
        "back": "back",
        "backward": "back",
        "down": "back",
    }
    wire_direction = directions.get(direction)
    if wire_direction is None:
        return None
    return BridgeAction(
        "intent",
        "walk",
        _walk_params(action, wire_direction),
    )


def _translate_turn(action: Mapping[str, object], side: str, *, model: str | None) -> BridgeAction | None:
    goal = action.get("locomotionGoal")
    if isinstance(goal, Mapping) and goal.get("kind") == "relativeTurn":
        degrees = goal.get("degrees")
        if type(degrees) in {int, float} and ((side == "right" and degrees > 0) or (side == "left" and degrees < 0)):
            return None
    if model in ("v2-12servo", "v3-12servo"):
        # Bare V2/V3 turns are ongoing; an explicit cycle count remains available.
        action = {**action, "continuous": action.get("continuous", "units" not in action)}
    return BridgeAction("intent", "walk", _walk_params(action, "turn_l" if side == "left" else "turn_r"))


def _walk_params(action: Mapping[str, object], direction: str) -> dict[str, object]:
    if "continuous" in action and type(action["continuous"]) is not bool:
        raise ProtocolValidationError("type:continuous")
    params = {"dir": direction, "steps": 0 if action.get("continuous") else _bounded_steps(action.get("units"))}
    for key in ("speed", "stride", "rate", "forward", "turn", "lateral", "update", "gait", "speed_percent", "stride_percent", "motion_rate"):
        if key in action:
            params[key] = action[key]
    validate_walk_controls(params)
    return params


def _normalized(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")


def _bounded_steps(value: object) -> int:
    if type(value) not in {int, float}:
        return 1
    return max(1, min(10, int(value)))


def is_locomotion_translation(action: BridgeAction) -> bool:
    return action.kind == "intent" and action.name == "walk"


def locomotion_commands(commands: list[str], model: str | None = None) -> list[str]:
    del model
    return [command for command in commands if command in LOCOMOTION_GAIT_COMMANDS]


def valid_locomotion_goal(goal: object) -> bool:
    """Validate the same goal payload admitted by Core; never choose its meaning."""
    from datetime import datetime
    number = lambda value: type(value) in (int, float) and math.isfinite(value)
    positive = lambda value: number(value) and value > 0
    text = lambda value: isinstance(value, str) and bool(value.strip())
    if not isinstance(goal, Mapping):
        return False
    kind = goal.get("kind")
    if kind == "distance":
        return goal.get("direction") in ("forward", "back", "left", "right") and positive(goal.get("metres")) and positive(goal.get("tolerance")) and goal["tolerance"] < goal["metres"]
    if kind == "relativeTurn":
        return number(goal.get("degrees")) and goal.get("degrees") != 0 and positive(goal.get("tolerance")) and goal["tolerance"] < abs(goal["degrees"])
    if kind == "visual":
        return text(goal.get("target")) and text(goal.get("completionCriteria"))
    if kind not in ("approach", "follow"):
        return False
    target, proximity = goal.get("target"), goal.get("proximity")
    if not isinstance(target, Mapping) or not isinstance(proximity, Mapping) or not text(target.get("frameId")):
        return False
    try:
        datetime.fromisoformat(target.get("frameTimestamp"))
    except (ValueError, TypeError):
        return False
    box = target.get("box")
    if not isinstance(box, Mapping) or not all(number(box.get(key)) and 0 <= box[key] <= 1 for key in ("x", "y", "width", "height")):
        return False
    if box["width"] <= 0 or box["height"] <= 0 or box["x"] + box["width"] > 1.000001 or box["y"] + box["height"] > 1.000001:
        return False
    if not positive(proximity.get("tolerance")):
        return False
    if proximity.get("kind") == "metric":
        point = target.get("groundContact")
        if not positive(proximity.get("metres")) or not isinstance(point, Mapping) or not all(number(point.get(key)) and 0 <= point[key] <= 1 for key in ("x", "y")):
            return False
    elif proximity.get("kind") != "imageRelative" or not positive(proximity.get("boxHeight")) or proximity["boxHeight"] > 1:
        return False
    return kind != "follow" or text(goal.get("endingCondition"))
