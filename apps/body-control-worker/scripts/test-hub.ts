import assert from "node:assert/strict";
import crypto from "node:crypto";
import test from "node:test";
import {
	bytesToBase64,
	constantTimeEqualStrings,
	createPasswordVerifierRecord,
	verifyPasswordPbkdf2Sha256,
} from "../src/crypto.js";
import {
	MAX_SEQUENCE,
	PCM_FRAME_BYTES,
	PROTOCOL_BIN_CAMERA_JPEG,
	PROTOCOL_BIN_SPEAKER_PCM,
	computeImuYawMeasurement,
	decodeRobotBinaryFrame,
	encodeAudioUtterancePacket,
	encodeRobotBinaryFrame,
	matchDirectPostureOrEmote,
	parseRobotSpeechPacket,
	translateEnvironmentAction,
	validLocomotionGoal,
} from "../src/protocol.js";

test("PBKDF2-SHA256 240,000-iteration verifier matches Python hashlib.pbkdf2_hmac", async () => {
	const password = "correct-horse-battery-staple";
	const salt = crypto.randomBytes(32);
	const expected = crypto.pbkdf2Sync(password, salt, 240_000, 32, "sha256");
	const record = {
		schema_version: 1,
		algorithm: "pbkdf2-sha256" as const,
		iterations: 240_000,
		salt: bytesToBase64(new Uint8Array(salt)),
		verifier: bytesToBase64(new Uint8Array(expected)),
	};
	assert.equal(await verifyPasswordPbkdf2Sha256(password, record), true);
	assert.equal(
		await verifyPasswordPbkdf2Sha256("wrong-password", record),
		false,
	);

	const generated = await createPasswordVerifierRecord(
		"new-operator-secret-1234",
	);
	assert.equal(
		await verifyPasswordPbkdf2Sha256("new-operator-secret-1234", generated),
		true,
	);
	assert.equal(await verifyPasswordPbkdf2Sha256("other", generated), false);
});

test("protocol-v1 binary frame codec round-trips camera JPEG (0x02) and speaker PCM (0x10)", () => {
	assert.equal(MAX_SEQUENCE, 0x7fffffff);
	assert.ok(MAX_SEQUENCE > 0, "MAX_SEQUENCE must not overflow to negative 32-bit signed int");
	assert.equal(PROTOCOL_BIN_CAMERA_JPEG, 0x02);
	assert.equal(PROTOCOL_BIN_SPEAKER_PCM, 0x10);

	const jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0xff, 0xd9]);
	const raw = encodeRobotBinaryFrame(PROTOCOL_BIN_CAMERA_JPEG, 42, jpeg);

	const parsed = decodeRobotBinaryFrame(raw);
	assert.ok(parsed);
	assert.equal(parsed.frameType, PROTOCOL_BIN_CAMERA_JPEG);
	assert.equal(parsed.counter, 42);
	assert.deepEqual(Array.from(parsed.payload), Array.from(jpeg));

	const pcm = new Uint8Array(PCM_FRAME_BYTES).fill(7);
	const spk = decodeRobotBinaryFrame(
		encodeRobotBinaryFrame(PROTOCOL_BIN_SPEAKER_PCM, 99, pcm),
	);
	assert.ok(spk);
	assert.equal(spk.frameType, 0x10);
	assert.equal(spk.counter, 99);
	assert.equal(spk.payload.byteLength, PCM_FRAME_BYTES);
});

test("AIKSPK01 speech packet parser validates MetaHuman speech transport frames", () => {
	const pcm = new Uint8Array(PCM_FRAME_BYTES * 2).fill(0x11);
	const meta = Buffer.from(
		JSON.stringify({
			type: "audio.speech",
			version: 1,
			sessionId: "ainekio-01",
			actionId: "speak-action-123",
			speechId: "speech-456",
			format: "pcm_s16le",
			sampleRateHz: 16000,
			channels: 1,
			frameBytes: 640,
			durationMs: 40,
			pcmBytes: pcm.byteLength,
			text: "Hello from Cloudflare edge!",
		}),
		"utf8",
	);
	const headerLen = Buffer.allocUnsafe(4);
	headerLen.writeUInt32LE(meta.length, 0);
	const packet = Buffer.concat([
		Buffer.from("AIKSPK01", "ascii"),
		headerLen,
		meta,
		Buffer.from(pcm),
	]);

	const parsed = parseRobotSpeechPacket(packet, "ainekio-01");
	assert.equal(parsed.actionId, "speak-action-123");
	assert.equal(parsed.speechId, "speech-456");
	assert.equal(parsed.durationMs, 40);
	assert.equal(parsed.text, "Hello from Cloudflare edge!");
	assert.equal(parsed.pcm.byteLength, PCM_FRAME_BYTES * 2);

	assert.throws(() => parseRobotSpeechPacket(packet, "wrong-session"));
});

test("AIKAUD01 audio utterance encoder emits valid RIFF WAV envelope", () => {
	const pcm = new Uint8Array(PCM_FRAME_BYTES * 3);
	const now = new Date().toISOString();
	const encoded = encodeAudioUtterancePacket({
		sessionId: "ainekio-01",
		utteranceId: "utt-1",
		robotId: "ainekio-v2-sim",
		epoch: 2,
		startedAt: now,
		endedAt: now,
		firstCounter: 10,
		lastCounter: 12,
		frameCount: 3,
		missingFrames: 0,
		wakeTriggered: true,
		truncated: false,
		pcmData: pcm,
	});
	const buf = Buffer.from(encoded);
	assert.equal(buf.toString("ascii", 0, 8), "AIKAUD01");
	const metaLen = buf.readUInt32LE(8);
	const meta = JSON.parse(buf.toString("utf8", 12, 12 + metaLen)) as Record<
		string,
		unknown
	>;
	assert.equal(meta.type, "audio.utterance");
	assert.equal(meta.durationMs, 60);
	assert.equal(meta.wakeTriggered, true);
	const wav = buf.subarray(12 + metaLen);
	assert.equal(wav.toString("ascii", 0, 4), "RIFF");
	assert.equal(wav.toString("ascii", 8, 12), "WAVE");
	assert.equal(wav.readUInt32LE(4) + 8, wav.length);
	assert.equal(wav.readUInt32LE(40), pcm.byteLength);
});

test("translateEnvironmentAction & validLocomotionGoal match gateway translation.py", () => {
	const goal = {
		kind: "distance",
		direction: "forward",
		metres: 1.2,
		tolerance: 0.15,
	};
	assert.equal(validLocomotionGoal(goal), true);
	assert.equal(
		validLocomotionGoal({ ...goal, tolerance: 1.5 }),
		false,
	);

	const move = translateEnvironmentAction(
		{
			type: "move",
			direction: "forward",
			continuous: true,
			speed: 85,
			forward: 80,
			turn: -15,
			locomotionGoal: goal,
		},
		"v2-12servo",
	);
	assert.ok(move);
	assert.equal(move.kind, "intent");
	assert.equal(move.name, "walk");
	assert.equal(move.params.dir, "fwd");
	assert.equal(move.params.steps, 0);
	assert.equal(move.params.speed, 85);
	assert.equal(move.params.turn, -15);

	const face = translateEnvironmentAction({
		type: "faceExpression",
		expression: "curious",
		displayBackground: true,
	});
	assert.deepEqual(face, {
		kind: "intent",
		name: "face",
		params: { expr: "curious", background: true },
	});

	const stop = translateEnvironmentAction({ type: "stop", detach: true });
	assert.deepEqual(stop, {
		kind: "stop",
		name: "release",
		params: { detach: true },
	});

	assert.deepEqual(
		matchDirectPostureOrEmote("sit down quietly", ["stand", "sit", "wave"]),
		{ name: "sit", params: {} },
	);
	assert.deepEqual(
		matchDirectPostureOrEmote("do a friendly wave", ["stand", "sit", "wave"]),
		{ name: "emote", params: { asset: "wave" } },
	);
});

test("computeImuYawMeasurement unwraps continuous yaw across +/-180 deg boundary", () => {
	const nowMs = Date.now();
	const tsIso = new Date(nowMs - 100).toISOString();
	// +170 deg around Z: [cos(85°), 0, 0, sin(85°)]
	const a1 = (170 * Math.PI) / 180;
	const r1 = computeImuYawMeasurement({
		sessionId: "ainekio-01",
		gatewayInstance: "deadbeef",
		robotId: "ainekio-v2-sim",
		epoch: 1,
		imu: {
			available: true,
			fresh: true,
			frame: "body_nominal",
			boot_id: "boot-1",
			timestamp_us: 1000,
			received_at: tsIso,
			orientation_wxyz: [Math.cos(a1 / 2), 0, 0, Math.sin(a1 / 2)],
		},
		previous: undefined,
		nowMs,
	});
	assert.equal(r1.measurement.available, true);
	assert.ok(Math.abs((r1.measurement.degrees as number) - 170) < 1e-6);

	// Turn +20 deg across boundary to -170 deg -> unwrapped should be +190 deg!
	const a2 = (-170 * Math.PI) / 180;
	const r2 = computeImuYawMeasurement({
		sessionId: "ainekio-01",
		gatewayInstance: "deadbeef",
		robotId: "ainekio-v2-sim",
		epoch: 1,
		imu: {
			available: true,
			fresh: true,
			frame: "body_nominal",
			boot_id: "boot-1",
			timestamp_us: 2000,
			received_at: tsIso,
			orientation_wxyz: [Math.cos(a2 / 2), 0, 0, Math.sin(a2 / 2)],
		},
		previous: r1.nextState,
		nowMs,
	});
	assert.equal(r2.measurement.available, true);
	assert.ok(Math.abs((r2.measurement.degrees as number) - 190) < 1e-6);
});

test("constantTimeEqualStrings handles equal, different-value, and different-length inputs", () => {
	assert.equal(constantTimeEqualStrings("secret-token-1", "secret-token-1"), true);
	assert.equal(constantTimeEqualStrings("secret-token-1", "secret-token-2"), false);
	assert.equal(constantTimeEqualStrings("short", "much-longer-secret"), false);
});
