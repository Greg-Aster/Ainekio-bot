"""Virtual-robot standalone text router (`sim_router_v1`) for Body Control.

Handles direct `@freestyle`, `@body`, and `@fence` commands arriving over
authenticated virtual `/robot` sessions (`ainekio-v2-sim`, etc.) as well as
fallback `@freestyle` / `/fs` / `@body` prefixes arriving via `room_chat`,
without requiring MetaHuman / Ainekio OS or cross-origin `:8791` cookies.
"""
from __future__ import annotations

import asyncio
import importlib.util
import math
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from protocol.control_v1 import (
    CRAB_GAIT_FEATURE,
    LOCOMOTION_FEATURE,
    NEURAL_POSE_FEATURE,
    ROOM_CHAT_FEATURE,
    RUN_GAIT_FEATURE,
    SIM_ROUTER_FEATURE,
    WALK_LATERAL_FEATURE,
    WALK_STEERING_FEATURE,
)
from websockets.exceptions import ConnectionClosed

if TYPE_CHECKING:
    from gateway.server.service import GatewayConnection, GatewayService

FREESTYLE_ROOT = Path(__file__).resolve().parents[2] / "experiments" / "freestyle"

_PREFIX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("freestyle", re.compile(r"^(?:@freestyle|@fs|/freestyle|/fs)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)),
    ("body", re.compile(r"^(?:@body|/body)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)),
    ("ainekio", re.compile(r"^(?:@ainekio|@ai|/ainekio|/ai)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)),
    ("room", re.compile(r"^(?:@room|/room|/r)(?:\s+|$)(.*)$", re.IGNORECASE | re.DOTALL)),
)

_DSL_STATEMENT_HEADS = frozenset(
    {
        "face",
        "stance",
        "crouch",
        "lean",
        "knead",
        "paw",
        "stir",
        "stomp",
        "tap",
        "wave",
        "scratch",
        "groove",
        "bow",
        "stretch",
        "arch",
        "hold",
    }
)

_BODY_INTENT_PRESETS: dict[str, str] = {
    "stand": "stand",
    "upright": "stand",
    "sit": "sit",
    "crouch": "crouch",
    "lay": "lay_down",
    "lay_down": "lay_down",
    "lie": "lay_down",
    "lie_down": "lay_down",
    "rest": "rest",
    "orient": "orient",
    "look": "orient",
    "tilt": "head_tilt",
    "head_tilt": "head_tilt",
    "nod": "nod",
    "perk": "perk_up",
    "perk_up": "perk_up",
    "wave": "wave",
    "bow": "bow",
    "stretch": "stretch",
    "shrug": "shrug",
}

_INTENT_KV_ALIASES: dict[str, str] = {
    "yaw": "yaw_deg",
    "yaw_deg": "yaw_deg",
    "pitch": "pitch_deg",
    "pitch_deg": "pitch_deg",
    "roll": "roll_deg",
    "roll_deg": "roll_deg",
    "dx": "dx_mm",
    "dx_mm": "dx_mm",
    "dy": "dy_mm",
    "dy_mm": "dy_mm",
    "dz": "dz_mm",
    "dz_mm": "dz_mm",
    "wid": "stance_width_deg",
    "width": "stance_width_deg",
    "stance_width_deg": "stance_width_deg",
    "cycles": "cycles",
    "n": "cycles",
    "hold": "hold_s",
    "hold_s": "hold_s",
    "spd": "speed_pct",
    "speed": "speed_pct",
    "speed_pct": "speed_pct",
    "side": "side",
    "face": "face",
}


def parse_routed_text_prefix(raw_text: str) -> tuple[str | None, str]:
    """Extract an explicit leading `@freestyle`/`/fs`, `@body`, `@ainekio`, or `@room` prefix."""
    stripped = raw_text.strip()
    for target, pattern in _PREFIX_PATTERNS:
        match = pattern.match(stripped)
        if match is not None:
            return target, match.group(1).strip()
    return None, stripped


def _load_freestyle_goals_module() -> Any | None:
    package = "ainekio_freestyle_experiment"
    if package in sys.modules:
        try:
            from importlib import import_module
            return import_module(f"{package}.neural_pose.goals")
        except Exception:
            pass
    try:
        from experiments.freestyle.neural_pose import goals
        return goals
    except Exception:
        init_py = FREESTYLE_ROOT / "__init__.py"
        if not init_py.is_file():
            return None
        try:
            spec = importlib.util.spec_from_file_location(
                package,
                init_py,
                submodule_search_locations=[str(FREESTYLE_ROOT)],
            )
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[package] = mod
            spec.loader.exec_module(mod)
            from importlib import import_module
            return import_module(f"{package}.neural_pose.goals")
        except Exception:
            return None


def detect_freestyle_dsl_candidate(raw_text: str) -> str | None:
    """Return canonical `freestyle-dsl-v1` text if `raw_text` is an explicit `dsl:` or valid raw DSL program."""
    trimmed = raw_text.strip()
    if not trimmed:
        return None
    goals = _load_freestyle_goals_module()
    if trimmed.lower().startswith("dsl:"):
        body = trimmed[4:].strip()
        if not body:
            raise ValueError("dsl: prefix requires at least one freestyle-dsl-v1 statement")
        if goals is not None and hasattr(goals, "validate_freestyle_dsl"):
            return str(goals.validate_freestyle_dsl(body))
        return body

    # Auto-detect unprefixed raw `freestyle-dsl-v1` only when every statement starts with a valid DSL head
    # and either contains `;` / `\n` / `key=val` or is an exact valid DSL statement (e.g. `knead n=2`, `face happy; bow`).
    clauses = [part.strip() for part in re.split(r"[;\n]+", trimmed) if part.strip()]
    if not clauses:
        return None
    has_dsl_structure = len(clauses) > 1 or "=" in trimmed
    first_tokens = [clause.split()[0].lower() for clause in clauses if clause.split()]
    if len(first_tokens) != len(clauses) or any(tok not in _DSL_STATEMENT_HEADS for tok in first_tokens):
        return None
    # Single word like "bow" or "stretch" without args or semicolons is also valid DSL, and <2ms DSL
    # compilation produces the exact deterministic manifold macro without hitting :8794!
    if not has_dsl_structure and len(clauses[0].split()) > 2:
        # e.g. "wave hello to everyone in the room" -> natural language prompt for :8794, NOT raw DSL!
        return None
    if goals is not None and hasattr(goals, "validate_freestyle_dsl"):
        try:
            return str(goals.validate_freestyle_dsl(trimmed))
        except ValueError:
            return None
    return None


def summarize_generation_metadata(gen: Mapping[str, object] | None) -> dict[str, object]:
    if not isinstance(gen, Mapping):
        return {}
    generator_info = gen.get("generator")
    gen_map = generator_info if isinstance(generator_info, Mapping) else {}
    raw_provider = gen_map.get("provider") or gen_map.get("model_alias")
    provider = str(raw_provider).strip()[:64] if isinstance(raw_provider, str) and raw_provider.strip() else "freestyle-generator"
    dsl = gen.get("dsl")
    clean_dsl = dsl.strip()[:2000] if isinstance(dsl, str) and dsl.strip() else None
    elapsed_s = gen.get("elapsed_s")
    elapsed_ms = (
        round(float(elapsed_s) * 1000.0, 2)
        if isinstance(elapsed_s, (int, float)) and not isinstance(elapsed_s, bool) and math.isfinite(float(elapsed_s)) and float(elapsed_s) >= 0
        else None
    )
    return {
        "provider": provider,
        **({"dsl": clean_dsl} if clean_dsl else {}),
        **({"elapsed_ms": elapsed_ms} if elapsed_ms is not None else {}),
    }


async def send_sim_event(connection: "GatewayConnection", payload: Mapping[str, object]) -> None:
    if connection.websocket.closed:
        return
    if SIM_ROUTER_FEATURE not in connection.features:
        # Fallback for legacy `room_chat_v1`-only clients
        if payload.get("name") == "sim_command_result" and ROOM_CHAT_FEATURE in connection.features:
            msg = payload.get("message")
            if isinstance(msg, str) and msg.strip():
                try:
                    await connection.send_control(
                        {
                            "t": "event",
                            "name": "assistant_text",
                            "source": "system",
                            "text": msg.strip()[:2000],
                        }
                    )
                except (ConnectionClosed, OSError):
                    pass
        return
    try:
        await connection.send_control(payload)
    except (ConnectionClosed, OSError):
        pass


def _parse_intent_tokens(tokens: list[str], preset: str | None = None) -> dict[str, object]:
    intent: dict[str, object] = {}
    if preset:
        intent["preset"] = preset
    for tok in tokens:
        if "=" not in tok:
            if tok in ("left", "fl", "rl") and "side" not in intent:
                intent["side"] = "left"
                continue
            if tok in ("right", "fr", "rr") and "side" not in intent:
                intent["side"] = "right"
                continue
            raise ValueError(f"Unrecognized @body parameter '{tok}' (expected key=value such as yaw=20 pitch=-10)")
        raw_k, raw_v = tok.split("=", 1)
        canonical = _INTENT_KV_ALIASES.get(raw_k.strip().lower())
        if canonical is None:
            raise ValueError(f"Unknown @body parameter '{raw_k}'")
        val_str = raw_v.strip()
        if canonical in ("side", "face"):
            if canonical == "side":
                low_v = val_str.lower()
                intent["side"] = "left" if low_v in ("l", "left", "fl", "rl") else ("right" if low_v in ("r", "right", "fr", "rr") else low_v)
            else:
                intent["face"] = val_str.lower()
        elif canonical == "cycles":
            intent["cycles"] = int(val_str)
        else:
            num = float(val_str)
            if not math.isfinite(num):
                raise ValueError(f"Invalid numeric value for '{raw_k}'")
            intent[canonical] = num
    return intent


def parse_body_text_command(raw_text: str) -> tuple[str, dict[str, Any]]:
    """Parse a compact `@body` text command into `(op, params)`."""
    clean = raw_text.strip()
    if not clean:
        raise ValueError("Provide a @body command (e.g. stand, sit, crouch, walk fwd 100, face happy, stop)")
    tokens = clean.split()
    head = tokens[0].lower()
    rest = [t.lower() for t in tokens[1:]]

    if head in ("stop", "halt", "freeze", "hold"):
        return "stop", {"detach": False}
    if head in ("release", "detach", "limp", "relax"):
        return "release", {"detach": True}
    if head in ("face", "expr", "expression"):
        if not rest:
            raise ValueError("Usage: @body face <expression> (e.g. happy, curious, default)")
        return "face", {"expr": rest[0]}

    if head in ("walk", "run", "crab", "turn", "strafe"):
        gait = "crab" if head in ("crab", "strafe") else ("run" if head == "run" else "walk")
        direction = "turn_l" if head == "turn" else ("side_l" if gait == "crab" else "fwd")
        speed = 130 if head == "run" else 100
        for tok in rest:
            if tok in ("fwd", "forward", "ahead", "+x"):
                direction = "fwd"
            elif tok in ("back", "backward", "reverse", "rev", "-x"):
                direction = "back"
            elif tok in ("left", "turn_l", "ccw", "l"):
                direction = "side_l" if gait == "crab" else "turn_l"
            elif tok in ("right", "turn_r", "cw", "r"):
                direction = "side_r" if gait == "crab" else "turn_r"
            elif tok in ("side_l", "strafe_l"):
                gait = "crab"
                direction = "side_l"
            elif tok in ("side_r", "strafe_r"):
                gait = "crab"
                direction = "side_r"
            elif tok in ("stop", "0"):
                return "stop", {"detach": False}
            else:
                cleaned_num = tok.rstrip("%")
                if cleaned_num.startswith("spd=") or cleaned_num.startswith("speed="):
                    cleaned_num = cleaned_num.split("=", 1)[1].rstrip("%")
                spd_val = int(round(float(cleaned_num)))
                max_spd = 100 if gait == "crab" else 200
                speed = max(10, min(max_spd, spd_val))
        forward = 100 if direction == "fwd" else (-100 if direction == "back" else 0)
        turn = 100 if direction == "turn_l" else (-100 if direction == "turn_r" else 0)
        lateral = 100 if direction == "side_l" else (-100 if direction == "side_r" else 0)
        return "walk", {
            "gait": gait,
            "dir": direction,
            "speed": speed,
            "forward": forward,
            "turn": turn,
            "lateral": lateral,
        }

    if head == "neutral":
        return "native_intent", {"name": "neutral"}

    if head in _BODY_INTENT_PRESETS:
        preset = _BODY_INTENT_PRESETS[head]
        intent = _parse_intent_tokens(rest, preset=preset)
        return "pose_intent", {"intent": intent, "label": clean}

    if "=" in head:
        intent = _parse_intent_tokens([t.lower() for t in tokens], preset="orient")
        return "pose_intent", {"intent": intent, "label": clean}

    # Allow single-word emote/clip names (e.g. dance, shake)
    if len(tokens) == 1 and re.fullmatch(r"[a-z0-9_]{1,32}", head):
        return "native_intent", {"name": "emote", "asset": head}

    raise ValueError(
        f"Unknown @body command '{head}'. Try stand, sit, crouch, lay_down, bow, wave, stretch, "
        "orient yaw=20, walk fwd 100, crab left, face happy, stop, or use @freestyle for natural language."
    )


async def _cancel_active_freestyle_for_robot(service: "GatewayService", robot_id: str) -> str | None:
    cancel_fn = service.freestyle_cancel
    bridge_owner = getattr(cancel_fn, "__self__", None) if cancel_fn is not None else None
    active_map = getattr(bridge_owner, "active", None)
    job_id = active_map.get(robot_id) if isinstance(active_map, Mapping) else None
    if isinstance(job_id, str) and job_id and callable(cancel_fn):
        try:
            await cancel_fn(job_id)
            return job_id
        except Exception:
            return None
    return None


async def execute_freestyle_sim_command(
    service: "GatewayService",
    connection: "GatewayConnection",
    *,
    req_id: str,
    op: str,
    raw_text: str,
    explicit_dsl: str | None = None,
    explicit_intent: Mapping[str, object] | None = None,
) -> None:
    robot_id = connection.robot_id
    if op == "cancel" or raw_text.strip().lower() in ("stop", "cancel", "halt"):
        cancelled_job = await _cancel_active_freestyle_for_robot(service, robot_id)
        seq: int | None = None
        try:
            seq = await service.estop(robot_id=robot_id, detach=False)
        except Exception:
            pass
        await send_sim_event(
            connection,
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": req_id,
                "target": "freestyle",
                "status": "cancelled",
                "message": "Cancelled active Freestyle motion (standing hold)." if cancelled_job else "Stopped motion (standing hold).",
                **({"job_id": cancelled_job} if cancelled_job else {}),
                **({"seq": seq} if type(seq) is int and seq >= 1 else {}),
            },
        )
        return

    if service.freestyle_motion is None or service.freestyle_result is None:
        await send_sim_event(
            connection,
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": req_id,
                "target": "freestyle",
                "status": "error",
                "message": "Freestyle coordinator is not loaded on Body Control.",
            },
        )
        return

    try:
        dsl = explicit_dsl.strip() if isinstance(explicit_dsl, str) and explicit_dsl.strip() else None
        intent = dict(explicit_intent) if isinstance(explicit_intent, Mapping) else None
        prompt_text = raw_text.strip()
        if dsl is None and intent is None:
            dsl = detect_freestyle_dsl_candidate(prompt_text)
        if not prompt_text and dsl is None and intent is None:
            raise ValueError("Provide a Freestyle motion description or dsl: program.")

        is_nl_generation = dsl is None and intent is None
        if is_nl_generation:
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "freestyle",
                    "status": "accepted",
                    "message": f"Generating Freestyle choreography for \"{prompt_text[:120]}\"...",
                },
            )

        submission = await service.request_motion(
            prompt_text,
            robot_id=robot_id,
            dsl=dsl,
            intent=intent,
        )
        job_id = str(submission["jobId"])

        # Poll briefly for generation completion so the user sees the compiled DSL & <2ms/LLM timing
        # immediately while the physical gesture executes over 1-6 seconds.
        bridge_owner = getattr(service.freestyle_motion, "__self__", None)
        jobs_map = getattr(bridge_owner, "jobs", None)
        tasks_map = getattr(bridge_owner, "tasks", None)
        announced_executing = False
        if isinstance(jobs_map, Mapping):
            for _ in range(150):
                job = jobs_map.get(job_id)
                task = tasks_map.get(job_id) if isinstance(tasks_map, Mapping) else None
                if isinstance(job, Mapping) and job.get("programs"):
                    meta = summarize_generation_metadata(job["programs"][-1])
                    dsl_preview = meta.get("dsl") or prompt_text
                    ms_part = f" · {meta['elapsed_ms']} ms" if "elapsed_ms" in meta else ""
                    prov_part = f"{meta.get('provider', 'freestyle')}{ms_part}"
                    await send_sim_event(
                        connection,
                        {
                            "t": "event",
                            "name": "sim_command_result",
                            "req_id": req_id,
                            "target": "freestyle",
                            "status": "executing",
                            "job_id": job_id,
                            "message": f"Executing ({prov_part}): {dsl_preview}"[:2000],
                            **meta,
                        },
                    )
                    announced_executing = True
                    break
                if task is not None and task.done():
                    break
                await asyncio.sleep(0.02)

        final = await service.freestyle_result(job_id)
        meta = summarize_generation_metadata(final.get("latest_generation") if isinstance(final, Mapping) else None)
        state = str(final.get("state") or "completed")
        if state in ("completed", "completed_section", "generated"):
            dsl_summary = meta.get("dsl") or prompt_text
            ms_part = f" ({meta['elapsed_ms']} ms)" if "elapsed_ms" in meta else ""
            msg = (
                f"Completed Freestyle motion{ms_part}."
                if announced_executing
                else f"Completed ({meta.get('provider', 'freestyle')}{ms_part}): {dsl_summary}"
            )
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "freestyle",
                    "status": "completed",
                    "job_id": job_id,
                    "message": msg[:2000],
                    **meta,
                },
            )
        elif state in ("cancelled", "superseded", "paused", "released"):
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "freestyle",
                    "status": "cancelled",
                    "job_id": job_id,
                    "message": f"Freestyle motion {state}.",
                    **meta,
                },
            )
        else:
            err_detail = str(final.get("error") or f"Freestyle ended in state '{state}'")
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "freestyle",
                    "status": "error",
                    "job_id": job_id,
                    "message": f"Freestyle error: {err_detail}"[:2000],
                    **meta,
                },
            )
    except Exception as error:
        await send_sim_event(
            connection,
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": req_id,
                "target": "freestyle",
                "status": "error",
                "message": f"Freestyle error: {error}"[:2000],
            },
        )


async def execute_body_sim_command(
    service: "GatewayService",
    connection: "GatewayConnection",
    *,
    req_id: str,
    op: str,
    raw_text: str,
    params: Mapping[str, object] | None = None,
) -> None:
    robot_id = connection.robot_id
    try:
        resolved_op = op
        resolved_params: dict[str, Any] = dict(params) if isinstance(params, Mapping) else {}
        if op in ("text", "submit", "auto") or (not resolved_params and raw_text.strip()):
            resolved_op, resolved_params = parse_body_text_command(raw_text)

        if resolved_op in ("stop", "release"):
            detach = resolved_op == "release" or bool(resolved_params.get("detach") is True)
            await _cancel_active_freestyle_for_robot(service, robot_id)
            seq = await service.estop(robot_id=robot_id, detach=detach)
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "body",
                    "status": "completed",
                    "seq": seq,
                    "message": "Released servo outputs (limp)." if detach else "Stopped motion (standing hold).",
                },
            )
            return

        if resolved_op == "face":
            expr = str(resolved_params.get("expr") or "default").strip().lower()
            face_params: dict[str, object] = {"expr": expr}
            if expr != "default":
                face_params["timeout_ms"] = int(resolved_params.get("timeout_ms") or 6000)
            seq = await service.queue_intent("face", face_params, robot_id=robot_id)
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "body",
                    "status": "completed",
                    "seq": seq,
                    "message": f"Face expression -> {expr}",
                },
            )
            return

        if resolved_op == "walk":
            await _cancel_active_freestyle_for_robot(service, robot_id)
            gait = str(resolved_params.get("gait") or "walk")
            if gait == "crab" and CRAB_GAIT_FEATURE not in connection.features:
                raise ValueError("Connected body does not advertise crab_gait_v1")
            speed = int(resolved_params.get("speed") or 100)
            if (gait == "run" or speed > 100) and RUN_GAIT_FEATURE not in connection.features:
                speed = min(100, speed)
                if gait == "run":
                    gait = "walk"
            walk_params: dict[str, object] = {
                "dir": str(resolved_params.get("dir") or "fwd"),
                "steps": 0,
                "gait": gait,
                "speed": speed,
            }
            if LOCOMOTION_FEATURE in connection.features and WALK_STEERING_FEATURE in connection.features:
                walk_params["forward"] = int(resolved_params.get("forward") or 0)
                walk_params["turn"] = int(resolved_params.get("turn") or 0)
                if gait == "crab" and WALK_LATERAL_FEATURE in connection.features:
                    walk_params["lateral"] = int(resolved_params.get("lateral") or 0)
            seq = await service.queue_intent("walk", walk_params, robot_id=robot_id)
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "body",
                    "status": "completed",
                    "seq": seq,
                    "message": f"Body walk -> {gait} {walk_params['dir']} ({speed}%)",
                },
            )
            return

        if resolved_op == "pose_intent":
            intent = dict(resolved_params.get("intent") or {})
            label = str(resolved_params.get("label") or intent.get("preset") or "pose")
            if (
                connection.model == "v2-12servo"
                and NEURAL_POSE_FEATURE in connection.features
                and service.freestyle_motion is not None
                and service.freestyle_result is not None
            ):
                submission = await service.request_motion(label, robot_id=robot_id, intent=intent)
                job_id = str(submission["jobId"])
                final = await service.freestyle_result(job_id)
                meta = summarize_generation_metadata(
                    final.get("latest_generation") if isinstance(final, Mapping) else None
                )
                if str(final.get("state")) in ("completed", "completed_section"):
                    ms_part = f" ({meta['elapsed_ms']} ms)" if "elapsed_ms" in meta else ""
                    await send_sim_event(
                        connection,
                        {
                            "t": "event",
                            "name": "sim_command_result",
                            "req_id": req_id,
                            "target": "body",
                            "status": "completed",
                            "job_id": job_id,
                            "message": f"Body pose -> {label}{ms_part}",
                            **meta,
                        },
                    )
                else:
                    raise ValueError(str(final.get("error") or f"Pose ended in state {final.get('state')}"))
                return

            # Fallback for V1/V3 or when Freestyle is unloaded
            preset = str(intent.get("preset") or "stand")
            await _cancel_active_freestyle_for_robot(service, robot_id)
            if preset in ("stand", "sit", "neutral"):
                seq = await service.queue_intent(preset, None, robot_id=robot_id)
            else:
                asset = "lay" if preset in ("lay_down", "rest") else preset
                seq = await service.queue_intent("emote", {"asset": asset}, robot_id=robot_id)
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "body",
                    "status": "completed",
                    "seq": seq,
                    "message": f"Body intent -> {preset}",
                },
            )
            return

        if resolved_op == "native_intent":
            await _cancel_active_freestyle_for_robot(service, robot_id)
            intent_name = str(resolved_params.get("name") or "stand")
            intent_extra = {k: v for k, v in resolved_params.items() if k != "name"}
            seq = await service.queue_intent(intent_name, intent_extra or None, robot_id=robot_id)
            label = str(intent_extra.get("asset") or intent_name)
            await send_sim_event(
                connection,
                {
                    "t": "event",
                    "name": "sim_command_result",
                    "req_id": req_id,
                    "target": "body",
                    "status": "completed",
                    "seq": seq,
                    "message": f"Body intent -> {label}",
                },
            )
            return

        raise ValueError(f"Unsupported @body operation '{resolved_op}'")
    except Exception as error:
        await send_sim_event(
            connection,
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": req_id,
                "target": "body",
                "status": "error",
                "message": f"Body command error: {error}"[:2000],
            },
        )


async def handle_sim_command(
    service: "GatewayService",
    connection: "GatewayConnection",
    message: Mapping[str, object],
) -> None:
    req_id = str(message.get("req_id") or f"sim-{uuid4().hex[:12]}")[:80]
    target = str(message.get("target") or "")
    op = str(message.get("op") or "submit")
    raw_text = str(message.get("text") or "")

    if target == "fence":
        if op == "set":
            desired = bool(message.get("ai_fenced"))
            await service.set_robot_fenced(connection.robot_id, desired)
        fenced = service.is_robot_fenced(connection.robot_id)
        await send_sim_event(
            connection,
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": req_id,
                "target": "fence",
                "status": "completed",
                "ai_fenced": fenced,
                "message": (
                    "Standalone lock enabled — Ainekio OS commands & sensing muted for this simulator."
                    if fenced
                    else "Standalone lock released — Ainekio OS unmuted for this simulator."
                ),
            },
        )
        return

    if target == "freestyle":
        explicit_dsl = message.get("dsl") if isinstance(message.get("dsl"), str) else None
        explicit_intent = message.get("intent") if isinstance(message.get("intent"), Mapping) else None
        await execute_freestyle_sim_command(
            service,
            connection,
            req_id=req_id,
            op=op,
            raw_text=raw_text,
            explicit_dsl=explicit_dsl,
            explicit_intent=explicit_intent,
        )
        return

    if target == "body":
        params = message.get("params") if isinstance(message.get("params"), Mapping) else None
        await execute_body_sim_command(
            service,
            connection,
            req_id=req_id,
            op=op,
            raw_text=raw_text,
            params=params,
        )
