/**
 * Wire protocol and pure codecs for the Cloudflare BodyControlHub Durable Object:
 * - `/robot` protocol-v1 binary frames (`0x01` mic PCM, `0x02` camera JPEG, `0x03` camera chunk, `0x10` speaker PCM)
 * - `/environment` binary speech (`AIKSPK01`) and audio utterance (`AIKAUD01` WAV) envelopes
 * - `/environment` action translation, locomotion goal validation, and IMU quaternion yaw measurement
 */

export const PROTOCOL_VERSION = 1;
export const MAX_SEQUENCE = 0x7fffffff;

export const PROTOCOL_BIN_MIC_PCM = 0x01;
export const PROTOCOL_BIN_CAMERA_JPEG = 0x02;
export const PROTOCOL_BIN_CAMERA_CHUNK = 0x03;
export const PROTOCOL_BIN_SPEAKER_PCM = 0x10;

export const PCM_SAMPLE_RATE_HZ = 16_000;
export const PCM_FRAME_BYTES = 640; // 20 ms mono 16-bit PCM
export const PCM_FRAME_MS = 20;
export const CONTROL_STALE_MS = 4_000;
export const MAX_WALK_UPDATE_VALIDITY_MS = 2_000;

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

export interface FaceCatalogEntry {
	readonly name: string;
	readonly label: string;
	readonly group: string;
}

export const FACE_EXPRESSION_CATALOG: readonly FaceCatalogEntry[] = [
	{ name: "default", label: "Default", group: "Expressions" },
	{ name: "idle", label: "Idle", group: "Expressions" },
	{ name: "stand", label: "Stand", group: "Expressions" },
	{ name: "neutral", label: "Neutral", group: "Expressions" },
	{ name: "idle_blink", label: "Idle blink", group: "Expressions" },
	{ name: "happy", label: "Happy", group: "Expressions" },
	{ name: "talk_happy", label: "Talk happy", group: "Speaking" },
	{ name: "sad", label: "Sad", group: "Expressions" },
	{ name: "talk_sad", label: "Talk sad", group: "Speaking" },
	{ name: "angry", label: "Angry", group: "Expressions" },
	{ name: "talk_angry", label: "Talk angry", group: "Speaking" },
	{ name: "surprised", label: "Surprised", group: "Expressions" },
	{ name: "talk_surprised", label: "Talk surprised", group: "Speaking" },
	{ name: "sleepy", label: "Sleepy", group: "Expressions" },
	{ name: "talk_sleepy", label: "Talk sleepy", group: "Speaking" },
	{ name: "love", label: "Love", group: "Expressions" },
	{ name: "talk_love", label: "Talk love", group: "Speaking" },
	{ name: "excited", label: "Excited", group: "Expressions" },
	{ name: "talk_excited", label: "Talk excited", group: "Speaking" },
	{ name: "confused", label: "Confused", group: "Expressions" },
	{ name: "talk_confused", label: "Talk confused", group: "Speaking" },
	{ name: "thinking", label: "Thinking", group: "Expressions" },
	{ name: "talk_thinking", label: "Talk thinking", group: "Speaking" },
	{ name: "bored", label: "Bored", group: "Expressions" },
	{ name: "listening", label: "Listening", group: "Expressions" },
	{ name: "curious", label: "Curious", group: "Expressions" },
	{ name: "walk", label: "Walk", group: "Motion faces" },
	{ name: "walk_slow", label: "Walk slow", group: "Motion faces" },
	{ name: "run", label: "Run", group: "Motion faces" },
	{ name: "crawl", label: "Crawl", group: "Motion faces" },
	{ name: "crab", label: "Crab", group: "Motion faces" },
	{ name: "rest", label: "Rest", group: "Motion faces" },
	{ name: "lay_down", label: "Lay down", group: "Motion faces" },
	{ name: "crouch", label: "Crouch", group: "Motion faces" },
	{ name: "sit", label: "Sit", group: "Motion faces" },
	{ name: "swim", label: "Swim", group: "Motion faces" },
	{ name: "dance", label: "Dance", group: "Motion faces" },
	{ name: "wave", label: "Wave", group: "Motion faces" },
	{ name: "point", label: "Point", group: "Motion faces" },
	{ name: "cute", label: "Cute", group: "Motion faces" },
	{ name: "pushup", label: "Pushup", group: "Motion faces" },
	{ name: "freaky", label: "Freaky", group: "Motion faces" },
	{ name: "bow", label: "Bow", group: "Motion faces" },
	{ name: "worm", label: "Worm", group: "Motion faces" },
	{ name: "shake", label: "Shake", group: "Motion faces" },
	{ name: "shrug", label: "Shrug", group: "Motion faces" },
	{ name: "dead", label: "Dead", group: "Motion faces" },
	{ name: "nod", label: "Nod", group: "Motion faces" },
	{ name: "celebrate", label: "Celebrate", group: "Motion faces" },
	{ name: "stretch", label: "Stretch", group: "Motion faces" },
	{ name: "macarena", label: "Macarena", group: "Motion faces" },
	{ name: "salsa", label: "Salsa", group: "Motion faces" },
	{ name: "surprised_motion", label: "Surprised motion", group: "Motion faces" },
	{ name: "sad_motion", label: "Sad motion", group: "Motion faces" },
	{ name: "turn_left_90", label: "Turn left 90", group: "Motion faces" },
	{ name: "turn_right_90", label: "Turn right 90", group: "Motion faces" },
	{ name: "number_one", label: "Number one", group: "Motion faces" },
	{ name: "number_two", label: "Number two", group: "Motion faces" },
	{ name: "upright", label: "Upright", group: "Motion faces" },
];

export const V2_JOINT_CONTRACT = {
	version: 2,
	units: "signed_model_degrees",
	joints: [
		{ id: 0, label: "rear_left_shoulder" },
		{ id: 1, label: "rear_left_carrier" },
		{ id: 2, label: "rear_left_crank" },
		{ id: 3, label: "rear_right_shoulder" },
		{ id: 4, label: "rear_right_carrier" },
		{ id: 5, label: "rear_right_crank" },
		{ id: 6, label: "front_left_shoulder" },
		{ id: 7, label: "front_left_carrier" },
		{ id: 8, label: "front_left_crank" },
		{ id: 9, label: "front_right_shoulder" },
		{ id: 10, label: "front_right_carrier" },
		{ id: 11, label: "front_right_crank" },
	],
} as const;

export const CRAB_DIRECTIONS: Readonly<Record<string, string>> = {
	crab: "side_l",
	crab_right: "side_r",
	crab_forward: "fwd",
	crab_backward: "back",
	crab_turn_left: "turn_l",
	crab_turn_right: "turn_r",
};

const LOCOMOTION_GAIT_COMMANDS = new Set([
	"walk",
	"backward",
	"left",
	"right",
	"crawl",
	"run",
	...Object.keys(CRAB_DIRECTIONS),
]);

const utf8Encoder = new TextEncoder();
const utf8Decoder = new TextDecoder("utf-8", {
	fatal: true,
	ignoreBOM: false,
});
const asciiDecoder = new TextDecoder("ascii");

export function encodeRobotBinaryFrame(
	frameType: number,
	counter: number,
	payload: Uint8Array,
): Uint8Array {
	const out = new Uint8Array(5 + payload.byteLength);
	const view = new DataView(out.buffer);
	view.setUint8(0, frameType & 0xff);
	view.setUint32(1, counter >>> 0, true);
	out.set(payload, 5);
	return out;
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

// =========================================================================
// Binary Speech (`AIKSPK01`) & Audio Utterance (`AIKAUD01`) Codecs
// =========================================================================

const SPEECH_MAGIC = "AIKSPK01";
const SPEECH_HEADER_BYTES = 8 + 4;
const MAX_SPEECH_METADATA_BYTES = 4 * 1024;
const IDENTIFIER_RE = /^[a-zA-Z0-9_-]{1,160}$/;

export interface ParsedRobotSpeechMessage {
	readonly sessionId: string;
	readonly actionId: string;
	readonly speechId: string;
	readonly durationMs: number;
	readonly pcm: Uint8Array;
	readonly text?: string;
}

export function parseRobotSpeechPacket(
	raw: ArrayBuffer | Uint8Array,
	expectedSessionId: string,
): ParsedRobotSpeechMessage {
	const bytes = raw instanceof Uint8Array ? raw : new Uint8Array(raw);
	if (
		bytes.byteLength < SPEECH_HEADER_BYTES ||
		asciiDecoder.decode(bytes.subarray(0, 8)) !== SPEECH_MAGIC
	) {
		throw new Error("invalid robot speech frame");
	}
	const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
	const metadataBytes = view.getUint32(8, true);
	if (metadataBytes < 2 || metadataBytes > MAX_SPEECH_METADATA_BYTES) {
		throw new Error("invalid robot speech metadata size");
	}
	const metadataEnd = SPEECH_HEADER_BYTES + metadataBytes;
	if (metadataEnd > bytes.byteLength) {
		throw new Error("truncated robot speech metadata");
	}
	let metadata: Record<string, unknown>;
	try {
		const parsed = JSON.parse(
			utf8Decoder.decode(bytes.subarray(SPEECH_HEADER_BYTES, metadataEnd)),
		) as unknown;
		if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
			throw new Error("robot speech metadata must be an object");
		}
		metadata = parsed as Record<string, unknown>;
	} catch {
		throw new Error("invalid robot speech metadata");
	}

	const sessionId = metadata.sessionId;
	const actionId = metadata.actionId;
	const speechId = metadata.speechId;
	const durationMs = metadata.durationMs;
	const pcm = bytes.subarray(metadataEnd);
	if (
		metadata.type !== "audio.speech" ||
		metadata.version !== 1 ||
		sessionId !== expectedSessionId ||
		typeof actionId !== "string" ||
		!IDENTIFIER_RE.test(actionId) ||
		typeof speechId !== "string" ||
		!IDENTIFIER_RE.test(speechId) ||
		metadata.format !== "pcm_s16le" ||
		metadata.sampleRateHz !== PCM_SAMPLE_RATE_HZ ||
		metadata.channels !== 1 ||
		metadata.frameBytes !== PCM_FRAME_BYTES ||
		typeof durationMs !== "number" ||
		!Number.isInteger(durationMs) ||
		durationMs <= 0 ||
		metadata.pcmBytes !== pcm.byteLength ||
		pcm.byteLength === 0 ||
		pcm.byteLength % PCM_FRAME_BYTES !== 0
	) {
		throw new Error("unsupported robot speech payload");
	}
	const rawText = metadata.text;
	if (
		rawText !== undefined &&
		rawText !== null &&
		(typeof rawText !== "string" || rawText.length > 2000)
	) {
		throw new Error("invalid robot speech text metadata");
	}
	const trimmedText =
		typeof rawText === "string" && rawText.trim() ? rawText.trim() : undefined;
	return {
		sessionId,
		actionId,
		speechId,
		durationMs,
		pcm,
		...(trimmedText ? { text: trimmedText } : {}),
	};
}

export interface AudioUtteranceEnvelopeInput {
	readonly sessionId: string;
	readonly utteranceId: string;
	readonly robotId: string;
	readonly epoch: number;
	readonly startedAt: string;
	readonly endedAt: string;
	readonly firstCounter: number;
	readonly lastCounter: number;
	readonly frameCount: number;
	readonly missingFrames: number;
	readonly wakeTriggered: boolean;
	readonly truncated: boolean;
	readonly pcmData: Uint8Array;
}

export function encodePcm16MonoWav(pcmData: Uint8Array): Uint8Array {
	const wav = new Uint8Array(44 + pcmData.byteLength);
	const view = new DataView(wav.buffer);
	wav.set(utf8Encoder.encode("RIFF"), 0);
	view.setUint32(4, 36 + pcmData.byteLength, true);
	wav.set(utf8Encoder.encode("WAVEfmt "), 8);
	view.setUint32(16, 16, true); // fmt chunk size
	view.setUint16(20, 1, true); // PCM format
	view.setUint16(22, 1, true); // 1 channel
	view.setUint32(24, PCM_SAMPLE_RATE_HZ, true);
	view.setUint32(28, PCM_SAMPLE_RATE_HZ * 2, true); // byte rate
	view.setUint16(32, 2, true); // block align
	view.setUint16(34, 16, true); // bits per sample
	wav.set(utf8Encoder.encode("data"), 36);
	view.setUint32(40, pcmData.byteLength, true);
	wav.set(pcmData, 44);
	return wav;
}

export function encodeAudioUtterancePacket(
	input: AudioUtteranceEnvelopeInput,
): Uint8Array {
	const totalFrames = input.frameCount + input.missingFrames;
	const durationMs = totalFrames * PCM_FRAME_MS;
	const wav = encodePcm16MonoWav(input.pcmData);
	const metadataJson = JSON.stringify({
		type: "audio.utterance",
		version: 1,
		sessionId: input.sessionId,
		utteranceId: input.utteranceId,
		robotId: input.robotId,
		epoch: input.epoch,
		startedAt: input.startedAt,
		endedAt: input.endedAt,
		firstCounter: input.firstCounter,
		lastCounter: input.lastCounter,
		frameCount: input.frameCount,
		missingFrames: input.missingFrames,
		durationMs,
		wakeTriggered: input.wakeTriggered,
		truncated: input.truncated,
		format: "wav",
		sampleRateHz: 16000,
		channels: 1,
		bitsPerSample: 16,
	});
	const metaBytes = utf8Encoder.encode(metadataJson);
	const magicBytes = utf8Encoder.encode("AIKAUD01");
	const out = new Uint8Array(8 + 4 + metaBytes.byteLength + wav.byteLength);
	out.set(magicBytes, 0);
	new DataView(out.buffer).setUint32(8, metaBytes.byteLength, true);
	out.set(metaBytes, 12);
	out.set(wav, 12 + metaBytes.byteLength);
	return out;
}

// =========================================================================
// Action Translation & Locomotion Goal Validation (`translation.py` parity)
// =========================================================================

export interface TranslatedBridgeAction {
	readonly kind: "intent" | "stop" | "snapshot" | "text" | "request_motion";
	readonly name?: string;
	readonly params: Record<string, unknown>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
	return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isFiniteNumber(value: unknown): value is number {
	return typeof value === "number" && Number.isFinite(value);
}

function isPositiveNumber(value: unknown): value is number {
	return isFiniteNumber(value) && value > 0;
}

function isNonEmptyString(value: unknown): value is string {
	return typeof value === "string" && value.trim().length > 0;
}

function normalizeToken(value: unknown): string {
	if (typeof value !== "string") return "";
	return value
		.trim()
		.toLowerCase()
		.replace(/[-_\s]/g, "");
}

function boundedSteps(value: unknown): number {
	if (!isFiniteNumber(value)) return 1;
	return Math.max(1, Math.min(10, Math.trunc(value)));
}

export function locomotionCommandsForBody(
	supportedCommands: readonly string[],
): string[] {
	return supportedCommands.filter((cmd) => LOCOMOTION_GAIT_COMMANDS.has(cmd));
}

export function validLocomotionGoal(goal: unknown): boolean {
	if (!isRecord(goal)) return false;
	const kind = goal.kind;
	if (kind === "distance") {
		return (
			(goal.direction === "forward" ||
				goal.direction === "back" ||
				goal.direction === "left" ||
				goal.direction === "right") &&
			isPositiveNumber(goal.metres) &&
			isPositiveNumber(goal.tolerance) &&
			goal.tolerance < goal.metres
		);
	}
	if (kind === "relativeTurn") {
		return (
			isFiniteNumber(goal.degrees) &&
			goal.degrees !== 0 &&
			isPositiveNumber(goal.tolerance) &&
			goal.tolerance < Math.abs(goal.degrees)
		);
	}
	if (kind === "visual") {
		return (
			isNonEmptyString(goal.target) && isNonEmptyString(goal.completionCriteria)
		);
	}
	if (kind !== "approach" && kind !== "follow") {
		return false;
	}
	const target = goal.target;
	const proximity = goal.proximity;
	if (
		!isRecord(target) ||
		!isRecord(proximity) ||
		!isNonEmptyString(target.frameId)
	) {
		return false;
	}
	if (
		typeof target.frameTimestamp !== "string" ||
		!Number.isFinite(Date.parse(target.frameTimestamp))
	) {
		return false;
	}
	const box = target.box;
	if (!isRecord(box)) return false;
	const x = box.x;
	const y = box.y;
	const width = box.width;
	const height = box.height;
	if (
		!isFiniteNumber(x) ||
		!isFiniteNumber(y) ||
		!isFiniteNumber(width) ||
		!isFiniteNumber(height) ||
		x < 0 ||
		x > 1 ||
		y < 0 ||
		y > 1 ||
		width <= 0 ||
		width > 1 ||
		height <= 0 ||
		height > 1 ||
		x + width > 1.000001 ||
		y + height > 1.000001
	) {
		return false;
	}
	if (!isPositiveNumber(proximity.tolerance)) {
		return false;
	}
	if (proximity.kind === "metric") {
		const point = target.groundContact;
		if (
			!isPositiveNumber(proximity.metres) ||
			!isRecord(point) ||
			!isFiniteNumber(point.x) ||
			!isFiniteNumber(point.y) ||
			point.x < 0 ||
			point.x > 1 ||
			point.y < 0 ||
			point.y > 1
		) {
			return false;
		}
	} else if (
		proximity.kind !== "imageRelative" ||
		!isPositiveNumber(proximity.boxHeight) ||
		proximity.boxHeight > 1
	) {
		return false;
	}
	return kind !== "follow" || isNonEmptyString(goal.endingCondition);
}

export function validateWalkControls(params: Record<string, unknown>): boolean {
	for (const key of [
		"speed",
		"stride",
		"rate",
		"speed_percent",
		"stride_percent",
		"motion_rate",
	]) {
		if (key in params && params[key] !== undefined) {
			const v = params[key];
			if (!isFiniteNumber(v) || v < 0 || v > 250) {
				return false;
			}
		}
	}
	for (const key of ["forward", "turn", "lateral"]) {
		if (key in params && params[key] !== undefined) {
			const v = params[key];
			if (!isFiniteNumber(v) || v < -100 || v > 100) {
				return false;
			}
		}
	}
	if ("gait" in params && params.gait !== undefined) {
		if (
			params.gait !== "walk" &&
			params.gait !== "crawl" &&
			params.gait !== "run" &&
			params.gait !== "crab"
		) {
			return false;
		}
	}
	return true;
}

function buildWalkParams(
	action: Record<string, unknown>,
	dir: string,
): Record<string, unknown> | null {
	if ("continuous" in action && typeof action.continuous !== "boolean") {
		return null;
	}
	const params: Record<string, unknown> = {
		dir,
		steps: action.continuous === true ? 0 : boundedSteps(action.units),
	};
	for (const key of [
		"speed",
		"stride",
		"rate",
		"forward",
		"turn",
		"lateral",
		"update",
		"gait",
		"speed_percent",
		"stride_percent",
		"motion_rate",
	]) {
		if (key in action && action[key] !== undefined) {
			params[key] = action[key];
		}
	}
	if (!validateWalkControls(params)) {
		return null;
	}
	return params;
}

export function translateEnvironmentAction(
	action: Record<string, unknown>,
	model?: string | null,
): TranslatedBridgeAction | null {
	if ("continuous" in action && typeof action.continuous !== "boolean") {
		return null;
	}
	if ("detach" in action && typeof action.detach !== "boolean") {
		return null;
	}
	const actionType = normalizeToken(action.type);

	if (actionType === "requestmotion") {
		if (!isNonEmptyString(action.description)) return null;
		return {
			kind: "request_motion",
			name: "requestMotion",
			params: { description: action.description.trim() },
		};
	}

	if (actionType === "faceexpression") {
		const expr =
			typeof action.expression === "string" ? action.expression.trim() : "";
		if (action.displayRelease !== true && !expr) {
			return null;
		}
		const params: Record<string, unknown> = expr ? { expr } : {};
		const fieldMap: ReadonlyArray<readonly [string, string]> = [
			["displayToken", "token"],
			["displayIfToken", "if_token"],
			["displayTimeoutMs", "timeout_ms"],
			["displayBackground", "background"],
			["displayRelease", "release"],
		];
		for (const [src, dst] of fieldMap) {
			if (src in action && action[src] !== undefined && action[src] !== null) {
				params[dst] = action[src];
			}
		}
		return { kind: "intent", name: "face", params };
	}

	if (actionType === "captureimage") {
		return { kind: "snapshot", name: "captureImage", params: {} };
	}

	if (actionType === "sendtext") {
		if (!isNonEmptyString(action.text)) return null;
		return { kind: "text", name: "sendText", params: { text: action.text } };
	}

	if (actionType === "stop" || actionType === "release") {
		const detach = actionType === "release" || action.detach === true;
		return detach
			? { kind: "stop", name: "release", params: { detach: true } }
			: { kind: "stop", name: "stop", params: {} };
	}

	if (actionType === "move") {
		const goal = action.locomotionGoal;
		const isV2 = model === "v2-12servo" || model === "v3-12servo";
		if (
			isV2 &&
			action.gait === "crab" &&
			isRecord(goal) &&
			goal.kind === "distance"
		) {
			const crabDirMap: Record<string, string> = {
				forward: "fwd",
				back: "back",
				left: "side_l",
				right: "side_r",
			};
			const crabDir =
				typeof goal.direction === "string" ? crabDirMap[goal.direction] : "";
			if (!crabDir) return null;
			const params = buildWalkParams(action, crabDir);
			return params ? { kind: "intent", name: "walk", params } : null;
		}

		const direction = normalizeToken(action.direction ?? "forward");
		if (
			direction === "left" ||
			direction === "turnleft" ||
			direction === "right" ||
			direction === "turnright"
		) {
			const side =
				direction === "left" || direction === "turnleft" ? "left" : "right";
			if (
				isRecord(goal) &&
				goal.kind === "relativeTurn" &&
				isFiniteNumber(goal.degrees)
			) {
				if (
					(side === "right" && goal.degrees > 0) ||
					(side === "left" && goal.degrees < 0)
				) {
					return null;
				}
			}
			const nextAction = isV2
				? {
						...action,
						continuous:
							typeof action.continuous === "boolean"
								? action.continuous
								: !("units" in action),
					}
				: action;
			const params = buildWalkParams(
				nextAction,
				side === "left" ? "turn_l" : "turn_r",
			);
			return params ? { kind: "intent", name: "walk", params } : null;
		}

		const dirMap: Record<string, string> = {
			forward: "fwd",
			ahead: "fwd",
			up: "fwd",
			back: "back",
			backward: "back",
			down: "back",
		};
		const wireDir = dirMap[direction];
		if (!wireDir) return null;
		const params = buildWalkParams(action, wireDir);
		return params ? { kind: "intent", name: "walk", params } : null;
	}

	return null;
}

/**
 * Maps a natural-language `requestMotion` description to a direct body intent
 * when running without a local Python Freestyle trajectory synthesizer.
 */
export function matchDirectPostureOrEmote(
	description: string,
	supportedCommands: readonly string[],
): { readonly name: string; readonly params: Record<string, unknown> } | null {
	const lower = description.trim().toLowerCase();
	if (!lower) return null;
	const supported = new Set(supportedCommands.map((c) => c.toLowerCase()));
	const has = (cmd: string) => supported.size === 0 || supported.has(cmd);

	if (/\b(stand(\s+up)?|get\s+up|upright)\b/.test(lower)) {
		if (supported.has("upright") && /\bupright\b/.test(lower)) {
			return { name: "emote", params: { asset: "upright" } };
		}
		return { name: "stand", params: {} };
	}
	if (/\bneutral\b/.test(lower)) {
		return { name: "neutral", params: {} };
	}
	if (/\bsit(\s+down)?\b/.test(lower) && has("sit")) {
		return { name: "sit", params: {} };
	}
	if (/\b(lay(\s+down)?|lie\s+down|rest)\b/.test(lower)) {
		if (supported.has("lay_down")) {
			return { name: "emote", params: { asset: "lay_down" } };
		}
		if (supported.has("lay")) {
			return { name: "lay", params: {} };
		}
	}
	const emoteCandidates: ReadonlyArray<readonly [RegExp, string]> = [
		[/\bcrouch\b/, "crouch"],
		[/\bbow\b/, "bow"],
		[/\bstretch\b/, "stretch"],
		[/\bwave\b/, "wave"],
		[/\bdance\b/, "dance"],
		[/\bshake\b/, "shake"],
		[/\bnod\b/, "nod"],
		[/\bshrug\b/, "shrug"],
		[/\bcelebrate\b/, "celebrate"],
	];
	for (const [pattern, asset] of emoteCandidates) {
		if (pattern.test(lower) && has(asset)) {
			return { name: "emote", params: { asset } };
		}
	}
	return null;
}

// =========================================================================
// IMU Quaternion Yaw Unwrapping (`_yaw_measurement` parity)
// =========================================================================

export interface UnwrappedYawState {
	readonly key: string;
	readonly heading: number;
	readonly degrees: number;
	readonly timestampUs: unknown;
	readonly referenceId: string;
	readonly expiresAtMs: number;
}

export function computeImuYawMeasurement(params: {
	readonly sessionId: string;
	readonly gatewayInstance: string;
	readonly robotId: string | null;
	readonly epoch: number | null;
	readonly connectionStale?: boolean;
	readonly imu: Record<string, unknown> | null | undefined;
	readonly previous: UnwrappedYawState | undefined;
	readonly nowMs?: number;
}): {
	readonly measurement: Record<string, unknown>;
	readonly nextState: UnwrappedYawState | undefined;
} {
	const nowMs = params.nowMs ?? Date.now();
	const base: Record<string, unknown> = {
		source: "body-imu",
		robotId: params.robotId,
		sessionId: params.sessionId,
		gatewayInstance: params.gatewayInstance,
		epoch: params.epoch,
		uncertaintyDegrees: null,
	};
	if (params.connectionStale) {
		return {
			measurement: {
				...base,
				available: false,
				reason: "body_connection_stale",
			},
			nextState: undefined,
		};
	}
	const imu = params.imu;
	if (!imu || !isRecord(imu)) {
		return {
			measurement: { ...base, available: false, reason: "imu_unavailable" },
			nextState: undefined,
		};
	}
	const receivedAt =
		typeof imu.received_at === "string" ? imu.received_at : undefined;
	const enrichedBase: Record<string, unknown> = {
		...base,
		observedAt: receivedAt ?? null,
		timestampUs: imu.timestamp_us ?? null,
		bootId: imu.boot_id ?? null,
		clock: "gateway-receipt",
		imu: { ...imu },
	};
	const observedMs = receivedAt ? Date.parse(receivedAt) : Number.NaN;
	if (!Number.isFinite(observedMs)) {
		return {
			measurement: {
				...enrichedBase,
				available: false,
				reason: "body_orientation_timestamp_unavailable",
			},
			nextState: undefined,
		};
	}
	const expiresAtMs = observedMs + CONTROL_STALE_MS;
	enrichedBase.expiresAt = new Date(expiresAtMs).toISOString();
	if (nowMs >= expiresAtMs) {
		return {
			measurement: {
				...enrichedBase,
				available: false,
				reason: "body_orientation_expired",
			},
			nextState: undefined,
		};
	}
	const q = imu.orientation_wxyz;
	if (
		imu.available !== true ||
		imu.fresh !== true ||
		imu.frame !== "body_nominal" ||
		!Array.isArray(q) ||
		q.length !== 4 ||
		!q.every(isFiniteNumber)
	) {
		return {
			measurement: {
				...enrichedBase,
				available: false,
				reason: "body_orientation_unavailable",
			},
			nextState: undefined,
		};
	}
	const [w, x, y, z] = q as [number, number, number, number];
	const heading =
		Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)) * (180 / Math.PI);
	const key = `${params.epoch ?? 0}:${String(imu.boot_id ?? "")}`;
	const prev = params.previous;
	let next: UnwrappedYawState;
	if (!prev || prev.key !== key || observedMs >= prev.expiresAtMs) {
		next = {
			key,
			heading,
			degrees: heading,
			timestampUs: imu.timestamp_us,
			referenceId: `${params.gatewayInstance}:${params.robotId}:${key}:${String(imu.timestamp_us ?? "")}`,
			expiresAtMs,
		};
	} else if (imu.timestamp_us !== prev.timestampUs) {
		const delta = ((((heading - prev.heading + 180) % 360) + 360) % 360) - 180;
		next = {
			...prev,
			degrees: prev.degrees + delta,
			heading,
			timestampUs: imu.timestamp_us,
			expiresAtMs,
		};
	} else {
		next = {
			...prev,
			expiresAtMs,
		};
	}
	return {
		measurement: {
			...enrichedBase,
			available: true,
			referenceId: next.referenceId,
			degrees: next.degrees,
		},
		nextState: next,
	};
}
