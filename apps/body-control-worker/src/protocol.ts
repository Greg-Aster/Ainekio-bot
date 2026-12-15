/**
 * Wire protocol shared between Cloudflare BodyControlHub Durable Object
 * and the optional Ainekio OS Brain Compute Uplink (`Master/gateway/cloud_uplink.py`).
 */

export const UPLINK_BINARY_MAGIC = 0xb1;
export const UPLINK_CHANNEL_ID_BYTES = 36; // Standard UUID string ASCII bytes
export const UPLINK_BINARY_HEADER_BYTES = 1 + UPLINK_CHANNEL_ID_BYTES;

export const PROTOCOL_VERSION = 1;
export const PROTOCOL_BIN_MIC_PCM = 1;
export const PROTOCOL_BIN_CAMERA_JPEG = 2;
export const PROTOCOL_BIN_SPEAKER_PCM = 3;

export interface PasswordVerifierRecord {
	readonly schema_version?: number;
	readonly algorithm: "pbkdf2-sha256";
	readonly iterations: number;
	readonly salt: string; // base64 (32 bytes)
	readonly verifier: string; // base64 (32 bytes)
}

export interface SimulationSettingsRecord {
	readonly model: string;
	readonly level: string;
	readonly mp: "solo" | "host" | "join";
	readonly room: string;
	readonly room_key: string;
	readonly name: string;
	readonly auto_standby: boolean;
	readonly standby_resume_delay_s: number;
}

export type UplinkInboundMessage =
	| {
			readonly op: "uplink.hello";
			readonly version: 1;
			readonly token: string;
			readonly gateway_instance: string;
			readonly auth_verifier?: PasswordVerifierRecord;
			readonly robot_tokens?: Readonly<Record<string, string>>;
			readonly simulation?: Partial<SimulationSettingsRecord>;
	  }
	| {
			readonly op: "uplink.sync";
			readonly auth_verifier?: PasswordVerifierRecord;
			readonly robot_tokens?: Readonly<Record<string, string>>;
			readonly simulation?: Partial<SimulationSettingsRecord>;
	  }
	| {
			readonly op: "uplink.ping";
			readonly ts?: number;
	  }
	| {
			readonly op: "ws.text";
			readonly ch: string;
			readonly data: string;
	  }
	| {
			readonly op: "ws.close";
			readonly ch: string;
			readonly code?: number;
			readonly reason?: string;
	  }
	| {
			readonly op: "http.res";
			readonly id: string;
			readonly status: number;
			readonly headers: Readonly<Record<string, string>>;
			readonly body_b64?: string;
			readonly body_text?: string;
	  };

export type UplinkOutboundMessage =
	| {
			readonly op: "uplink.welcome";
			readonly version: 1;
			readonly public_origin: string;
	  }
	| {
			readonly op: "uplink.pong";
			readonly ts?: number;
	  }
	| {
			readonly op: "ws.open";
			readonly ch: string;
			readonly path: "/robot" | "/environment";
			readonly remote: string;
	  }
	| {
			readonly op: "ws.text";
			readonly ch: string;
			readonly data: string;
	  }
	| {
			readonly op: "ws.close";
			readonly ch: string;
			readonly code?: number;
			readonly reason?: string;
	  }
	| {
			readonly op: "http.req";
			readonly id: string;
			readonly method: string;
			readonly path: string;
			readonly headers: Readonly<Record<string, string>>;
			readonly body_b64?: string;
	  };

const asciiEncoder = new TextEncoder();
const asciiDecoder = new TextDecoder("ascii");

export function encodeUplinkBinaryFrame(
	channelId: string,
	payload: Uint8Array,
): Uint8Array {
	if (channelId.length !== UPLINK_CHANNEL_ID_BYTES) {
		throw new Error(`Invalid channelId length: ${channelId.length}`);
	}
	const out = new Uint8Array(UPLINK_BINARY_HEADER_BYTES + payload.byteLength);
	out[0] = UPLINK_BINARY_MAGIC;
	out.set(asciiEncoder.encode(channelId), 1);
	out.set(payload, UPLINK_BINARY_HEADER_BYTES);
	return out;
}

export function decodeUplinkBinaryFrame(buffer: ArrayBuffer | Uint8Array):
	| {
			readonly channelId: string;
			readonly payload: Uint8Array;
	  }
	| undefined {
	const bytes =
		buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
	if (
		bytes.byteLength < UPLINK_BINARY_HEADER_BYTES ||
		bytes[0] !== UPLINK_BINARY_MAGIC
	) {
		return undefined;
	}
	const channelId = asciiDecoder.decode(
		bytes.subarray(1, UPLINK_BINARY_HEADER_BYTES),
	);
	const payload = bytes.subarray(UPLINK_BINARY_HEADER_BYTES);
	return { channelId, payload };
}

export function decodeRobotBinaryFrame(buffer: ArrayBuffer | Uint8Array):
	| {
			readonly frameType: number;
			readonly counter: number;
			readonly payload: Uint8Array;
	  }
	| undefined {
	const bytes =
		buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
	if (bytes.byteLength < 5) {
		return undefined;
	}
	const view = new DataView(
		bytes.buffer,
		bytes.byteOffset,
		bytes.byteLength,
	);
	return {
		frameType: view.getUint8(0),
		counter: view.getUint32(1, true),
		payload: bytes.subarray(5),
	};
}
