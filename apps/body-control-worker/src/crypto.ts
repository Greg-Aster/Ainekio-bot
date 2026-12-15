import { pbkdf2 } from "@noble/hashes/pbkdf2";
import { sha256 } from "@noble/hashes/sha2";
import type { PasswordVerifierRecord } from "./protocol.js";

const utf8Encoder = new TextEncoder();

export function constantTimeEqualBytes(a: Uint8Array, b: Uint8Array): boolean {
	if (a.byteLength !== b.byteLength) {
		return false;
	}
	let diff = 0;
	for (let i = 0; i < a.byteLength; i += 1) {
		diff |= (a[i] ?? 0) ^ (b[i] ?? 0);
	}
	return diff === 0;
}

export function constantTimeEqualStrings(a: string, b: string): boolean {
	const aBytes = utf8Encoder.encode(a);
	const bBytes = utf8Encoder.encode(b);
	if (aBytes.byteLength !== bBytes.byteLength) {
		constantTimeEqualBytes(aBytes, aBytes);
		return false;
	}
	return constantTimeEqualBytes(aBytes, bBytes);
}

export function base64ToBytes(b64: string): Uint8Array {
	const binary = atob(b64);
	const out = new Uint8Array(binary.length);
	for (let i = 0; i < binary.length; i += 1) {
		out[i] = binary.charCodeAt(i);
	}
	return out;
}

export function bytesToBase64(bytes: Uint8Array): string {
	let binary = "";
	const chunkSize = 0x8000;
	for (let i = 0; i < bytes.byteLength; i += chunkSize) {
		const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.byteLength));
		binary += String.fromCharCode(...slice);
	}
	return btoa(binary);
}

export function randomUrlSafeToken(byteLength = 32): string {
	const bytes = new Uint8Array(byteLength);
	crypto.getRandomValues(bytes);
	return bytesToBase64(bytes)
		.replace(/\+/g, "-")
		.replace(/\//g, "_")
		.replace(/=+$/g, "");
}

async function derivePbkdf2Sha256Bytes(
	password: string,
	salt: Uint8Array,
	iterations: number,
): Promise<Uint8Array> {
	const passBytes = utf8Encoder.encode(password);
	try {
		const keyMaterial = await crypto.subtle.importKey(
			"raw",
			passBytes,
			"PBKDF2",
			false,
			["deriveBits"],
		);
		const bits = await crypto.subtle.deriveBits(
			{
				name: "PBKDF2",
				hash: "SHA-256",
				salt,
				iterations,
			},
			keyMaterial,
			256,
		);
		return new Uint8Array(bits);
	} catch {
		// Fallback if workerd caps WebCrypto PBKDF2 at 100,000 iterations
		return pbkdf2(sha256, passBytes, salt, {
			c: iterations,
			dkLen: 32,
		});
	}
}

export async function verifyPasswordPbkdf2Sha256(
	password: string,
	record: PasswordVerifierRecord,
): Promise<boolean> {
	if (
		record.algorithm !== "pbkdf2-sha256" ||
		!Number.isInteger(record.iterations) ||
		record.iterations < 10_000 ||
		record.iterations > 1_000_000
	) {
		return false;
	}
	let salt: Uint8Array;
	let expected: Uint8Array;
	try {
		salt = base64ToBytes(record.salt);
		expected = base64ToBytes(record.verifier);
	} catch {
		return false;
	}
	if (salt.byteLength !== 32 || expected.byteLength !== 32) {
		return false;
	}
	const derived = await derivePbkdf2Sha256Bytes(
		password,
		salt,
		record.iterations,
	);
	return constantTimeEqualBytes(derived, expected);
}

export async function createPasswordVerifierRecord(
	password: string,
	iterations = 100_000,
): Promise<PasswordVerifierRecord> {
	const salt = new Uint8Array(32);
	crypto.getRandomValues(salt);
	const derived = await derivePbkdf2Sha256Bytes(password, salt, iterations);
	return {
		schema_version: 1,
		algorithm: "pbkdf2-sha256",
		iterations,
		salt: bytesToBase64(salt),
		verifier: bytesToBase64(derived),
	};
}
