from __future__ import annotations

import json
import math
import re
import unittest
from pathlib import Path
from typing import Any

from protocol.binary_helpers import (
    AUDIO_PAYLOAD_BYTES,
    CAMERA_CHUNK_FRAME_TYPE,
    CAMERA_JPEG_FRAME_TYPE,
    HEADER_BYTES,
    MAX_BINARY_COUNTER,
    MAX_JPEG_BYTES,
    MIC_PCM_FRAME_TYPE,
    SPEAKER_PCM_FRAME_TYPE,
    BinaryFrameError,
    decode_binary_frame,
    encode_binary_frame,
)
from protocol.control_v1 import (
    MAX_SEQUENCE,
    MOTION_PLAN_JOINTS,
    MOTION_PLAN_MAX_CENTIDEGREES,
    MOTION_PLAN_MAX_FRAMES,
    MOTION_PLAN_JOINT_MAP,
    PROTOCOL_VERSION,
    VALIDATORS,
    validate_control_message,
)


SOFTWARE_ROOT = Path(__file__).resolve().parents[2]
PROTOCOL_ROOT = SOFTWARE_ROOT / "protocol"
SCHEMA_ROOT = PROTOCOL_ROOT / "schemas"
FIXTURE_ROOT = PROTOCOL_ROOT / "fixtures"


class SchemaMismatch(AssertionError):
    pass


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _same_json_value(left: object, right: object) -> bool:
    if type(left) is not type(right) and isinstance(left, (bool, int)) and isinstance(right, (bool, int)):
        return False
    return left == right


def _resolve(root: dict[str, Any], reference: str) -> object:
    if not reference.startswith("#/"):
        raise SchemaMismatch(f"unsupported reference: {reference}")
    value: object = root
    for segment in reference[2:].split("/"):
        if not isinstance(value, dict) or segment not in value:
            raise SchemaMismatch(f"unresolved reference: {reference}")
        value = value[segment]
    return value


def assert_matches_schema(instance: object, schema: object, root: dict[str, Any]) -> None:
    if schema is True:
        return
    if schema is False:
        raise SchemaMismatch("forbidden value")
    if not isinstance(schema, dict):
        raise SchemaMismatch("schema node is not an object")

    if "$ref" in schema:
        assert_matches_schema(instance, _resolve(root, schema["$ref"]), root)

    for condition in schema.get("allOf", []):
        assert_matches_schema(instance, condition, root)
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                assert_matches_schema(instance, option, root)
            except SchemaMismatch:
                continue
            break
        else:
            raise SchemaMismatch("anyOf matched no alternatives")
    if "if" in schema:
        try:
            assert_matches_schema(instance, schema["if"], root)
        except SchemaMismatch:
            branch = "else"
        else:
            branch = "then"
        if branch in schema:
            assert_matches_schema(instance, schema[branch], root)

    if "oneOf" in schema:
        matches = 0
        for option in schema["oneOf"]:
            try:
                assert_matches_schema(instance, option, root)
            except SchemaMismatch:
                continue
            matches += 1
        if matches != 1:
            raise SchemaMismatch(f"oneOf matched {matches} alternatives")

    expected_type = schema.get("type")
    if expected_type == "object" and not isinstance(instance, dict):
        raise SchemaMismatch("expected object")
    if expected_type == "array" and not isinstance(instance, list):
        raise SchemaMismatch("expected array")
    if expected_type == "string" and not isinstance(instance, str):
        raise SchemaMismatch("expected string")
    if expected_type == "boolean" and type(instance) is not bool:
        raise SchemaMismatch("expected boolean")
    if expected_type == "integer" and type(instance) is not int:
        raise SchemaMismatch("expected integer")
    if expected_type == "number":
        if type(instance) not in {int, float} or not math.isfinite(instance):
            raise SchemaMismatch("expected finite number")

    if "const" in schema and not _same_json_value(instance, schema["const"]):
        raise SchemaMismatch("const mismatch")
    if "enum" in schema and not any(_same_json_value(instance, value) for value in schema["enum"]):
        raise SchemaMismatch("enum mismatch")

    if type(instance) in {int, float}:
        if "minimum" in schema and instance < schema["minimum"]:
            raise SchemaMismatch("below minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            raise SchemaMismatch("above maximum")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            raise SchemaMismatch("not above exclusive minimum")
        if "multipleOf" in schema and instance % schema["multipleOf"]:
            raise SchemaMismatch("not a multiple of the required step")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise SchemaMismatch("string too short")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            raise SchemaMismatch("string too long")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            raise SchemaMismatch("pattern mismatch")

    if isinstance(instance, dict):
        for name, dependencies in schema.get("dependentRequired", {}).items():
            if name in instance and any(dependency not in instance for dependency in dependencies):
                raise SchemaMismatch(f"missing dependency for: {name}")
        for name in schema.get("required", []):
            if name not in instance:
                raise SchemaMismatch(f"missing property: {name}")
        for name, property_schema in schema.get("properties", {}).items():
            if name in instance:
                assert_matches_schema(instance[name], property_schema, root)

    if isinstance(instance, list):
        if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True) for item in instance}) != len(instance):
            raise SchemaMismatch("duplicate array item")
        if "contains" in schema:
            for item in instance:
                try:
                    assert_matches_schema(item, schema["contains"], root)
                except SchemaMismatch:
                    continue
                break
            else:
                raise SchemaMismatch("required array member absent")
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise SchemaMismatch("array too short")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise SchemaMismatch("array too long")

        prefix_items = schema.get("prefixItems", [])
        for index, item_schema in enumerate(prefix_items):
            if index < len(instance):
                assert_matches_schema(instance[index], item_schema, root)

        item_schema = schema.get("items")
        if item_schema is False and len(instance) > len(prefix_items):
            raise SchemaMismatch("additional array item")
        if isinstance(item_schema, dict):
            start = len(prefix_items) if prefix_items else 0
            for item in instance[start:]:
                assert_matches_schema(item, item_schema, root)

    for rule in schema.get("x-ainekio-rules", []):
        if rule == "ordered-limits":
            if not isinstance(instance, dict) or not instance["min"] <= instance["center"] <= instance["max"]:
                raise SchemaMismatch("unordered limits")
        elif rule == "unique-calibration-joints-and-channels":
            if not isinstance(instance, dict):
                raise SchemaMismatch("calibration is not an object")
            ids = [joint["id"] for joint in instance["joints"]]
            channels = [joint["channel"] for joint in instance["joints"] if joint["channel"] >= 0]
            if len(ids) != len(set(ids)) or len(channels) != len(set(channels)):
                raise SchemaMismatch("duplicate calibration joint or channel")
        elif rule == "saved-is-not-dirty":
            if not isinstance(instance, dict) or (instance["saved"] and instance["dirty"]):
                raise SchemaMismatch("saved calibration is dirty")
        elif rule == "ordered-pwm-pulse-bounds":
            if not isinstance(instance, dict) or ("pulse_min_us" in instance
                    and instance["pulse_min_us"] > instance["pulse_max_us"]):
                raise SchemaMismatch("unordered PWM pulse bounds")
        elif rule == "storage-free-does-not-exceed-total":
            if not isinstance(instance, dict) or instance["free_bytes"] > instance["total_bytes"]:
                raise SchemaMismatch("storage free bytes exceed total")
        elif rule == "unique-servo-ids":
            if not isinstance(instance, dict):
                raise SchemaMismatch("pose is not an object")
            servo_ids = [target[0] for target in instance["servos"]]
            if len(servo_ids) != len(set(servo_ids)):
                raise SchemaMismatch("duplicate servo id")
        elif rule == "unique-items":
            if not isinstance(instance, list) or len(instance) != len(set(instance)):
                raise SchemaMismatch("duplicate array item")
        elif rule == "motion-plan-total-duration":
            if not isinstance(instance, dict):
                raise SchemaMismatch("motion plan is not an object")
            frames = instance.get("frames")
            if not isinstance(frames, list) or any(
                not isinstance(frame, list) or not frame or type(frame[0]) is not int
                for frame in frames
            ):
                raise SchemaMismatch("motion plan frame duration is malformed")
            if sum(frame[0] for frame in frames) > 10000:
                raise SchemaMismatch("motion plan duration exceeds limit")
        elif rule == "host-walk-source":
            if instance.get("source", "native") == "host":
                if instance.get("steps") != 0 or "twist" not in instance:
                    raise SchemaMismatch("host Walk requires continuous task intent and SI twist")
                if "update" in instance:
                    if "reference_cd" in instance or "geometry" in instance:
                        raise SchemaMismatch("Walk reference is fixed at start")
                elif "geometry" not in instance or "reference_cd" not in instance:
                    raise SchemaMismatch("host Walk requires an explicit reference")
            elif any(key in instance for key in ("geometry", "reference_cd", "twist")):
                raise SchemaMismatch("host fields on native Walk")
        elif rule == "joint-feedback-validity-and-clock":
            if any(at > instance["device_us"] for at in instance["sampled_us"]):
                raise SchemaMismatch("joint acquisition is later than snapshot")
            for column in ("filtered_model_deg", "velocity_deg_s", "commanded_model_deg"):
                mask = instance["commanded_mask" if column == "commanded_model_deg" else "usable_mask"]
                if any((value is None and mask & (1 << index)) or
                       (column == "commanded_model_deg" and value is not None and not mask & (1 << index))
                       for index, value in enumerate(instance[column])):
                    raise SchemaMismatch("joint values disagree with validity mask")
        elif rule == "event-origin":
            if not isinstance(instance, dict):
                raise SchemaMismatch("event is not an object")
            if (
                "origin_id" in instance
                and instance.get("name") not in {"vad_open", "vad_close"}
            ):
                raise SchemaMismatch("event origin is only valid for VAD boundaries")
        elif rule == "camera-origin-pair":
            if not isinstance(instance, dict):
                raise SchemaMismatch("camera metadata is not an object")
            has_origin = "origin" in instance
            has_origin_id = "origin_id" in instance
            if has_origin != has_origin_id:
                raise SchemaMismatch("camera origin fields must be paired")
            if (
                instance.get("origin") in {"request", "action"}
                and not 1 <= instance.get("origin_id", 0) <= MAX_SEQUENCE
            ):
                raise SchemaMismatch("command camera origin is out of range")
        elif rule == "unique-network-slots":
            if not isinstance(instance, dict) or not isinstance(instance.get("networks"), list):
                raise SchemaMismatch("settings status networks is not a list")
            indices = [
                profile["index"]
                for profile in instance["networks"]
                if isinstance(profile, dict) and "index" in profile
            ]
            if len(indices) != len(set(indices)):
                raise SchemaMismatch("duplicate network slot")
        elif rule == "pose-program-knots":
            if not isinstance(instance, dict) or not isinstance(instance.get("segments"), list):
                raise SchemaMismatch("pose_program segments is not a list")
            total_knots = 0
            for seg in instance["segments"]:
                if isinstance(seg, dict) and seg.get("k") == "spline":
                    t_ms = seg.get("t_ms")
                    sup = seg.get("sup")
                    q_cd = seg.get("q_cd")
                    m_dps = seg.get("m_dps_x10")
                    dur = seg.get("dur_ms")
                    if not (isinstance(t_ms, list) and isinstance(sup, list) and isinstance(q_cd, list) and isinstance(m_dps, list)):
                        raise SchemaMismatch("spline arrays malformed")
                    k_cnt = len(t_ms)
                    total_knots += k_cnt
                    if total_knots > 20 or len(sup) != k_cnt or len(q_cd) != 12 * k_cnt or len(m_dps) != 12 * k_cnt:
                        raise SchemaMismatch("spline knot array lengths mismatch")
                    if t_ms[0] != 0 or t_ms[-1] != dur or any(t_ms[i] <= t_ms[i - 1] for i in range(1, k_cnt)):
                        raise SchemaMismatch("spline knot timestamps invalid")
        else:
            raise SchemaMismatch(f"unknown semantic rule: {rule}")


class ControlSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = load_json(SCHEMA_ROOT / "control-v1.schema.json")

    def test_feedback_health_and_unverified_completion(self) -> None:
        health = {"enabled": True, "usable": False, "scan": 1, "clock_us": 1000,
                  "calibrated_mask": 4095, "unavailable_mask": 4095, "clipped_mask": 0,
                  "below_calibration_mask": 0, "above_calibration_mask": 0,
                  "adc_error": "ESP_FAIL", "supply_voltage_available": False,
                  "signal_millivolts": [None]*12}
        for message in [{"t": "event", "name": "servo_feedback", "data": health},
                        {"t": "done", "seq": 7, "position_verified": False},
                        {"t": "done", "seq": 8, "position_verified": True},
                        {"t": "done", "seq": 9, "position_verified": False,
                         "target_adjusted_joints":48}]:
            validate_control_message(message)
            assert_matches_schema(message, self.schema, self.schema)
        invalid = {"t": "done", "seq": 7, "position_verified": "false"}
        with self.assertRaises(ValueError):
            validate_control_message(invalid)
        with self.assertRaises(SchemaMismatch):
            assert_matches_schema(invalid, self.schema, self.schema)

    def test_camera_motion_exposure_schema_and_runtime_agree(self) -> None:
        for filename, valid in (("control-valid-v1.json", True), ("control-invalid-v1.json", False)):
            cases = [case for case in load_json(FIXTURE_ROOT / filename)["cases"]
                     if case["name"].startswith("camera_motion_exposure_")]
            self.assertEqual(len(cases), 3 if valid else 4)
            for case in cases:
                with self.subTest(case=case["name"]):
                    if valid:
                        validate_control_message(case["message"])
                        assert_matches_schema(case["message"], self.schema, self.schema)
                    else:
                        with self.assertRaises(ValueError) as error:
                            validate_control_message(case["message"])
                        self.assertEqual(error.exception.reason, case["reason"])
                        with self.assertRaises(SchemaMismatch):
                            assert_matches_schema(case["message"], self.schema, self.schema)

    def test_camera_completion_clock_schema_and_runtime_agree(self) -> None:
        for filename, valid in (("control-valid-v1.json", True), ("control-invalid-v1.json", False)):
            cases = [case for case in load_json(FIXTURE_ROOT / filename)["cases"]
                     if isinstance(case["message"], dict) and case["message"].get("t") == "cam_meta"]
            self.assertTrue(cases)
            for case in cases:
                with self.subTest(case=case["name"]):
                    if valid:
                        validate_control_message(case["message"])
                        assert_matches_schema(case["message"], self.schema, self.schema)
                    else:
                        with self.assertRaises(ValueError) as error:
                            validate_control_message(case["message"])
                        self.assertEqual(error.exception.reason, case["reason"])
                        with self.assertRaises(SchemaMismatch):
                            assert_matches_schema(case["message"], self.schema, self.schema)

    def test_schema_covers_exactly_the_runtime_message_types(self) -> None:
        definitions = self.schema["$defs"]
        schema_types = {
            definition["x-ainekio-message-type"]
            for definition in definitions.values()
            if isinstance(definition, dict) and "x-ainekio-message-type" in definition
        }
        self.assertEqual(schema_types, set(VALIDATORS))

    def test_every_valid_fixture_matches_the_schema(self) -> None:
        fixture = load_json(FIXTURE_ROOT / "control-valid-v1.json")
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                assert_matches_schema(case["message"], self.schema, self.schema)

    def test_every_invalid_fixture_is_rejected_by_the_schema(self) -> None:
        fixture = load_json(FIXTURE_ROOT / "control-invalid-v1.json")
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                with self.assertRaises(SchemaMismatch):
                    assert_matches_schema(case["message"], self.schema, self.schema)

    def test_invalid_fixtures_cover_every_known_message_type(self) -> None:
        fixture = load_json(FIXTURE_ROOT / "control-invalid-v1.json")
        covered = {
            case["message"].get("t")
            for case in fixture["cases"]
            if isinstance(case["message"], dict) and case["message"].get("t") in VALIDATORS
        }
        self.assertEqual(covered, set(VALIDATORS))

    def test_maximum_frame_count_motion_plan_fits_control_limit(self) -> None:
        message = {
            "t": "motion_plan",
            "seq": MAX_SEQUENCE,
            "map": MOTION_PLAN_JOINT_MAP,
            "frames": [
                [312, [MOTION_PLAN_MAX_CENTIDEGREES] * MOTION_PLAN_JOINTS]
                for _ in range(MOTION_PLAN_MAX_FRAMES)
            ],
            "end": "neutral",
        }
        validate_control_message(message)
        encoded = json.dumps(message, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(encoded), 4096)

    def test_body_command_negotiation_matches_runtime_validation(self) -> None:
        from protocol.control_v1 import ProtocolValidationError

        caps = {"motion": False, "camera": False, "microphone": False, "speaker": False, "commands": ["walk", "stop"]}
        hello = {"t": "hello", "ver": 1, "fw": "test", "id": "p4", "auth": "REDACTED-TOKEN",
                 "features": ["body_capabilities_v1", "body_commands_v1"], "model": "v2-12servo", "capabilities": caps}
        assert_matches_schema(hello, self.schema, self.schema)
        validate_control_message(hello)
        invalid = [
            {**hello, "features": ["body_commands_v1"]},
            {key:value for key,value in hello.items() if key != "capabilities"},
            {**hello, "capabilities": {key:value for key,value in caps.items() if key != "commands"}},
        ]
        invalid.extend({**hello,"capabilities":{**caps,"commands":names}}
                       for names in (None,["walk","walk"],[""],[True],["x"*33],[str(i) for i in range(65)]))
        for message in invalid:
            with self.subTest(message=message):
                with self.assertRaises(SchemaMismatch):
                    assert_matches_schema(message, self.schema, self.schema)
                with self.assertRaises(ProtocolValidationError):
                    validate_control_message(message)

    def test_face_style_v1_schema_and_runtime_agree(self) -> None:
        from protocol.control_v1 import FACE_STYLES, FACE_STYLE_FEATURE, ProtocolValidationError

        hello = {
            "t": "hello",
            "ver": 1,
            "fw": "0.9.0",
            "id": "p4",
            "auth": "REDACTED-TOKEN",
            "features": ["face_feedback_v1", FACE_STYLE_FEATURE],
        }
        validate_control_message(hello)
        assert_matches_schema(hello, self.schema, self.schema)

        for style in FACE_STYLES:
            for msg in (
                {"t": "intent", "seq": 1, "name": "face", "style": style},
                {"t": "intent", "seq": 2, "name": "face", "expr": "happy", "style": style, "hue_deg": 180, "tint_all": True, "save": False},
                {"t": "intent", "seq": 3, "name": "face", "hue_deg": "auto", "tint_all": False},
                {"t": "status", "vbat": 8.0, "rssi": -40, "state": "idle", "uptime": 5, "heap": 1000,
                 "sd": False, "cam_drops": 0, "spk_underruns": 0, "mic_drops": 0,
                 "face": "default", "face_style": style, "face_hue": 38, "face_tint_all": True, "face_style_saved": True},
            ):
                validate_control_message(msg)
                assert_matches_schema(msg, self.schema, self.schema)

        for bad in (
            {"t": "intent", "seq": 1, "name": "face"},
            {"t": "intent", "seq": 1, "name": "face", "hue_deg": -2},
            {"t": "intent", "seq": 1, "name": "face", "hue_deg": True},
            {"t": "intent", "seq": 1, "name": "face", "tint_all": "yes"},
            {"t": "status", "vbat": 8.0, "rssi": -40, "state": "idle", "uptime": 5, "heap": 1000,
             "sd": False, "cam_drops": 0, "spk_underruns": 0, "mic_drops": 0, "face_hue": 360},
            {"t": "status", "vbat": 8.0, "rssi": -40, "state": "idle", "uptime": 5, "heap": 1000,
             "sd": False, "cam_drops": 0, "spk_underruns": 0, "mic_drops": 0, "face_style": "unknown"},
        ):
            with self.assertRaises(ProtocolValidationError):
                validate_control_message(bad)
            with self.assertRaises(SchemaMismatch):
                assert_matches_schema(bad, self.schema, self.schema)

    def test_sim_router_v1_schema_and_runtime_agree(self) -> None:
        from protocol.control_v1 import ROOM_CHAT_FEATURE, SIM_ROUTER_FEATURE, ProtocolValidationError

        hello = {
            "t": "hello",
            "ver": 1,
            "fw": "virtual-v2",
            "id": "ainekio-v2-sim",
            "auth": "REDACTED-TOKEN",
            "features": [ROOM_CHAT_FEATURE, SIM_ROUTER_FEATURE],
        }
        validate_control_message(hello)
        assert_matches_schema(hello, self.schema, self.schema)

        for msg in (
            {
                "t": "event",
                "name": "bridge_status",
                "ai_connected": False,
                "ai_selected": False,
                "ai_fenced": True,
                "freestyle_ready": True,
            },
            {
                "t": "event",
                "name": "sim_command",
                "req_id": "req-1",
                "target": "freestyle",
                "op": "submit",
                "text": "make biscuits",
                "dsl": "face happy; knead amp=18 n=2",
            },
            {
                "t": "event",
                "name": "sim_command",
                "req_id": "req-2",
                "target": "fence",
                "op": "set",
                "ai_fenced": True,
            },
            {
                "t": "event",
                "name": "sim_command_result",
                "req_id": "req-1",
                "target": "freestyle",
                "status": "executing",
                "message": "Executing Freestyle motion.",
                "provider": "pose-manifold",
                "dsl": "face happy; knead amp=18 n=2",
                "elapsed_ms": 0.42,
                "seq": 12,
            },
        ):
            validate_control_message(msg)
            assert_matches_schema(msg, self.schema, self.schema)

        for bad in (
            {"t": "event", "name": "bridge_status", "ai_connected": True},
            {"t": "event", "name": "sim_command", "req_id": "r1", "target": "unknown", "op": "submit"},
            {"t": "event", "name": "sim_command", "req_id": "r1", "target": "fence", "op": "set"},
            {"t": "event", "name": "sim_command_result", "req_id": "r1", "target": "freestyle", "status": "completed", "message": "ok", "elapsed_ms": -1},
        ):
            with self.assertRaises(ProtocolValidationError):
                validate_control_message(bad)
            with self.assertRaises(SchemaMismatch):
                assert_matches_schema(bad, self.schema, self.schema)


class BinaryContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = load_json(SCHEMA_ROOT / "binary-v1.json")

    def test_manifest_matches_helper_constants(self) -> None:
        self.assertEqual(self.contract["protocol"], PROTOCOL_VERSION)
        self.assertEqual(self.contract["headerBytes"], HEADER_BYTES)
        self.assertEqual(self.contract["header"][1]["wrapsAt"] - 1, MAX_BINARY_COUNTER)

        frame_types = {entry["id"]: entry for entry in self.contract["frameTypes"]}
        self.assertEqual(
            set(frame_types),
            {
                MIC_PCM_FRAME_TYPE,
                CAMERA_JPEG_FRAME_TYPE,
                CAMERA_CHUNK_FRAME_TYPE,
                SPEAKER_PCM_FRAME_TYPE,
            },
        )
        self.assertEqual(frame_types[MIC_PCM_FRAME_TYPE]["payload"]["exactBytes"], AUDIO_PAYLOAD_BYTES)
        self.assertEqual(frame_types[SPEAKER_PCM_FRAME_TYPE]["payload"]["exactBytes"], AUDIO_PAYLOAD_BYTES)
        self.assertEqual(frame_types[CAMERA_JPEG_FRAME_TYPE]["payload"]["maximumBytes"], MAX_JPEG_BYTES)
        self.assertEqual(frame_types[CAMERA_CHUNK_FRAME_TYPE]["payload"]["headerBytes"], 8)
        self.assertEqual(frame_types[CAMERA_CHUNK_FRAME_TYPE]["payload"]["imageMaximumBytes"], MAX_JPEG_BYTES)

    def test_known_frames_round_trip(self) -> None:
        cases = [
            (MIC_PCM_FRAME_TYPE, 0, bytes(AUDIO_PAYLOAD_BYTES)),
            (CAMERA_JPEG_FRAME_TYPE, 1042, b"\xff\xd8\xff\xd9"),
            (CAMERA_CHUNK_FRAME_TYPE, 42, bytes.fromhex("0600000000000000ffd8")),
            (SPEAKER_PCM_FRAME_TYPE, MAX_BINARY_COUNTER, bytes(AUDIO_PAYLOAD_BYTES)),
        ]
        for frame_type, counter, payload in cases:
            with self.subTest(frame_type=frame_type, counter=counter):
                encoded = encode_binary_frame(frame_type, counter, payload)
                decoded = decode_binary_frame(encoded)
                self.assertEqual(decoded.frame_type, frame_type)
                self.assertEqual(decoded.counter, counter)
                self.assertEqual(decoded.payload_size, len(payload))
                self.assertTrue(decoded.known_type)

    def test_unknown_frame_round_trip_remains_classifiable(self) -> None:
        decoded = decode_binary_frame(encode_binary_frame(0x7F, 3, b"\x01\x02"))
        self.assertFalse(decoded.known_type)
        self.assertEqual(decoded.payload_size, 2)

    def test_encoder_rejects_invalid_known_payload(self) -> None:
        with self.assertRaises(BinaryFrameError) as raised:
            encode_binary_frame(MIC_PCM_FRAME_TYPE, 1, bytes(AUDIO_PAYLOAD_BYTES - 1))
        self.assertEqual(raised.exception.reason, "length:audio")


if __name__ == "__main__":
    unittest.main()
