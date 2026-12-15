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
	PROTOCOL_BIN_CAMERA_JPEG,
	decodeRobotBinaryFrame,
	decodeUplinkBinaryFrame,
	encodeUplinkBinaryFrame,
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

test("Uplink binary frame codec round-trips raw camera and speech payloads", () => {
	const ch = crypto.randomUUID();
	const payload = new Uint8Array([1, 2, 3, 254, 255]);
	const encoded = encodeUplinkBinaryFrame(ch, payload);
	const decoded = decodeUplinkBinaryFrame(encoded);
	assert.ok(decoded);
	assert.equal(decoded.channelId, ch);
	assert.deepEqual(Array.from(decoded.payload), [1, 2, 3, 254, 255]);
});

test("protocol-v1 binary camera frame decoder extracts type, LE counter, and JPEG bytes", () => {
	const jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0xff, 0xd9]);
	const raw = new Uint8Array(5 + jpeg.byteLength);
	const view = new DataView(raw.buffer);
	view.setUint8(0, PROTOCOL_BIN_CAMERA_JPEG);
	view.setUint32(1, 42, true);
	raw.set(jpeg, 5);

	const parsed = decodeRobotBinaryFrame(raw);
	assert.ok(parsed);
	assert.equal(parsed.frameType, PROTOCOL_BIN_CAMERA_JPEG);
	assert.equal(parsed.counter, 42);
	assert.deepEqual(Array.from(parsed.payload), Array.from(jpeg));
});

test("constantTimeEqualStrings handles equal, different-value, and different-length inputs", () => {
	assert.equal(constantTimeEqualStrings("secret-token-1", "secret-token-1"), true);
	assert.equal(constantTimeEqualStrings("secret-token-1", "secret-token-2"), false);
	assert.equal(constantTimeEqualStrings("short", "much-longer-secret"), false);
});
