import {
	bytesToBase64,
	constantTimeEqualStrings,
	createPasswordVerifierRecord,
	randomUrlSafeToken,
	verifyPasswordPbkdf2Sha256,
} from "./crypto.js";
import {
	CONTROL_STALE_MS,
	CRAB_DIRECTIONS,
	FACE_EXPRESSION_CATALOG,
	MAX_SEQUENCE,
	MAX_WALK_UPDATE_VALIDITY_MS,
	PCM_FRAME_BYTES,
	PCM_FRAME_MS,
	PROTOCOL_BIN_CAMERA_CHUNK,
	PROTOCOL_BIN_CAMERA_JPEG,
	PROTOCOL_BIN_MIC_PCM,
	PROTOCOL_BIN_SPEAKER_PCM,
	PROTOCOL_VERSION,
	type PasswordVerifierRecord,
	type ParsedRobotSpeechMessage,
	type SimulationSettingsRecord,
	type UnwrappedYawState,
	V2_JOINT_CONTRACT,
	computeImuYawMeasurement,
	decodeRobotBinaryFrame,
	encodeAudioUtterancePacket,
	encodeRobotBinaryFrame,
	locomotionCommandsForBody,
	matchDirectPostureOrEmote,
	parseRobotSpeechPacket,
	translateEnvironmentAction,
	validLocomotionGoal,
	validateWalkControls,
} from "./protocol.js";

export interface WorkerEnv {
	ASSETS: Fetcher;
	BODY_CONTROL_HUB: DurableObjectNamespace;
	ENVIRONMENT_ADAPTER_TOKEN?: string;
	BOOTSTRAP_AUTH_VERIFIER_JSON?: string;
	BOOTSTRAP_ROBOT_TOKENS_JSON?: string;
	BOOTSTRAP_SIMULATION_JSON?: string;
}

interface StoredSession {
	readonly token: string;
	readonly csrf: string;
	expiresAt: number;
}

interface DispatchedRobotCommand {
	readonly seq: number;
	readonly ackPromise: Promise<Record<string, unknown>>;
	readonly terminalPromise: Promise<Record<string, unknown>>;
}

interface PendingRobotCommand {
	readonly seq: number;
	readonly command: Record<string, unknown>;
	readonly needsDone: boolean;
	acknowledged: boolean;
	readonly resolveAck: (msg: Record<string, unknown>) => void;
	readonly resolveTerminal: (msg: Record<string, unknown>) => void;
}

interface ActiveMicRecording {
	readonly utteranceId: string;
	readonly startedAt: string;
	readonly wakeTriggered: boolean;
	firstCounter: number | null;
	lastCounter: number | null;
	frameCount: number;
	missingFrames: number;
	chunks: Uint8Array[];
	flushTimer: ReturnType<typeof setTimeout>;
}

interface RobotConnection {
	readonly ws: WebSocket;
	robotId: string;
	epoch: number;
	authenticated: boolean;
	isVirtual: boolean;
	model: string;
	firmware: string;
	features: string[];
	capabilities: Record<string, unknown> | null;
	bodyClockMs: number | null;
	bodyClockReceivedAtMs: number;
	nextSeq: number;
	connectedAt: number;
	lastSeenAt: number;
	status: Record<string, unknown>;
	audioInput: Record<string, unknown> | null;
	cameraMetadata: Record<string, unknown> | null;
	cameraConfigured: boolean;
	cameraChunks: {
		counter: number;
		total: number;
		buffer: Uint8Array;
		offset: number;
	} | null;
	pending: Map<number, PendingRobotCommand>;
	completed: Map<number, Record<string, unknown>>;
	bodyCommandSequence: number | null;
	activeWalk: {
		seq: number;
		dir: string;
		gait: string;
		steps: number;
	} | null;
	activeSpeechSeq: number | null;
	speechCancel: (() => void) | null;
	micRecording: ActiveMicRecording | null;
	pingTimer: ReturnType<typeof setInterval> | null;
}

interface CachedCameraFrame {
	readonly robotId: string;
	readonly epoch: number;
	readonly counter: number;
	readonly jpeg: Uint8Array;
	readonly receivedAtMs: number;
	readonly timestampIso: string;
}

interface ActiveActionRecord {
	readonly actionId: string;
	readonly kind: "intent" | "stop" | "snapshot" | "speech";
	readonly commandName: string;
	readonly robotId: string;
	readonly epoch: number;
	readonly seq: number;
	readonly bodyLease: unknown;
	readonly sessionId: string;
	readonly interpretationBody?: readonly unknown[];
	walkRevision: number;
	walkUpdateSeq: number | null;
	walkUpdateInFlight: boolean;
	terminalFeedback: Record<string, unknown> | null;
}

interface PendingSettingsRpc {
	readonly resolve: (msg: Record<string, unknown>) => void;
	readonly reject: (err: Error) => void;
	readonly timer: ReturnType<typeof setTimeout>;
}

const SESSION_ID = "ainekio-01";
const ENVIRONMENT_ID = "ainekio";
const ADAPTER_ID = "ainekio-gateway";

const SESSION_COOKIE_NAME = "ainekio_bc_session";
const SESSION_TTL_MS = 24 * 60 * 60 * 1000;
const LOGIN_WINDOW_MS = 60_000;
const MAX_LOGIN_FAILURES_PER_WINDOW = 8;
const MAX_ACTION_AGE_MS = 2_000;
const SPEAKER_PREBUFFER_FRAMES = 5;
const MAX_UTTERANCE_FRAMES = 750; // 15s @ 20ms

const ALLOWED_WEB_ORIGINS = new Set([
	"https://body.ainek.io",
	"https://control.ainek.io",
	"https://simulator.ainek.io",
	"https://ainek.io",
	"https://www.ainek.io",
]);

function randomHexInstanceId(): string {
	const buf = new Uint8Array(4);
	crypto.getRandomValues(buf);
	return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
}

function isRecord(value: unknown): value is Record<string, unknown> {
	return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isAllowedOrigin(origin: string | null): string | null {
	if (!origin) {
		return null;
	}
	const normalized = origin.trim();
	if (ALLOWED_WEB_ORIGINS.has(normalized)) {
		return normalized;
	}
	try {
		const u = new URL(normalized);
		if (
			(u.protocol === "http:" || u.protocol === "https:") &&
			(u.hostname === "127.0.0.1" ||
				u.hostname === "localhost" ||
				u.hostname === "[::1]")
		) {
			return normalized;
		}
	} catch {
		return null;
	}
	return null;
}

function corsHeaders(request: Request): Record<string, string> {
	const origin = isAllowedOrigin(request.headers.get("Origin"));
	if (!origin) {
		return {};
	}
	return {
		"Access-Control-Allow-Origin": origin,
		"Access-Control-Allow-Credentials": "true",
		"Access-Control-Allow-Methods": "GET, POST, OPTIONS",
		"Access-Control-Allow-Headers":
			"Content-Type, Authorization, X-Ainekio-CSRF",
		"Access-Control-Expose-Headers": "X-Ainekio-Camera-Counter",
		Vary: "Origin",
	};
}

function parseCookieToken(cookieHeader: string | null): string | null {
	if (!cookieHeader) {
		return null;
	}
	for (const part of cookieHeader.split(";")) {
		const eq = part.indexOf("=");
		if (eq <= 0) continue;
		const k = part.slice(0, eq).trim();
		if (k === SESSION_COOKIE_NAME) {
			const val = part.slice(eq + 1).trim();
			return val || null;
		}
	}
	return null;
}

function isVirtualRobotIdentity(
	robotId: string,
	features: readonly string[],
	firmware: string,
): boolean {
	const id = robotId.toLowerCase();
	return (
		id.includes("-sim") ||
		id.endsWith("sim") ||
		id.includes("emulator") ||
		firmware.startsWith("virtual-") ||
		features.includes("virtual_body_v1") ||
		features.includes("room_chat_v1")
	);
}

function commandNeedsDone(command: Record<string, unknown>): boolean {
	const t = command.t;
	if (t === "intent" && command.name === "walk" && "update" in command) {
		return false;
	}
	return (
		t === "intent" ||
		t === "motion_plan" ||
		t === "snap" ||
		t === "calibration" ||
		t === "storage" ||
		t === "motion_speed" ||
		t === "robot_settings" ||
		t === "balance" ||
		(t === "state" && command.name === "sleep")
	);
}

function supportedBodyCommands(conn: RobotConnection): string[] {
	if (conn.capabilities && conn.capabilities.motion !== true) {
		return [];
	}
	if (conn.features.includes("body_commands_v1")) {
		const cmds = conn.capabilities?.commands;
		if (Array.isArray(cmds)) {
			return cmds.filter((c): c is string => typeof c === "string");
		}
		return [];
	}
	if (conn.model === "v1-8servo") {
		return ["stand", "neutral", "sit", "walk", "backward", "left", "right"];
	}
	return [
		"stand",
		"neutral",
		"sit",
		"walk",
		"backward",
		"left",
		"right",
		"crawl",
		"run",
		...Object.keys(CRAB_DIRECTIONS),
	];
}

const DEFAULT_SIMULATION_SETTINGS: SimulationSettingsRecord = {
	model: "v2",
	level: "v2_lab",
	mp: "host",
	room: "ainekio-world",
	room_key: "",
	name: "Ainekio",
	auto_standby: true,
	standby_resume_delay_s: 10,
};

export class BodyControlHub implements DurableObject {
	readonly #ctx: DurableObjectState;
	readonly #env: WorkerEnv;
	readonly #initPromise: Promise<void>;
	readonly #gatewayInstance = randomHexInstanceId();

	#authVerifier: PasswordVerifierRecord | null = null;
	#fastEdgeVerifier: PasswordVerifierRecord | null = null;
	#robotTokens: Record<string, string> = {};
	#robotEpochs: Record<string, number> = {};
	#simulation: SimulationSettingsRecord = { ...DEFAULT_SIMULATION_SETTINGS };
	#sessions = new Map<string, StoredSession>();
	#loginFailures = new Map<string, { count: number; windowStart: number }>();

	// Connected robots (`wss://body.ainek.io/robot`)
	#robots = new Map<string, RobotConnection>();
	#preferredRobotId: string | null = null;
	#cameraCache = new Map<string, CachedCameraFrame>();
	#cameraSettings: Record<
		string,
		{
			on: boolean;
			fps: number;
			resolution: string;
			snapshot_resolution?: string;
		}
	> = {};
	#yawState = new Map<string, UnwrappedYawState>();
	#pendingSnapWaiters = new Map<
		string,
		Array<(frame: CachedCameraFrame) => void>
	>();

	// Connected Ainekio OS Environment Bridge (`wss://body.ainek.io/environment`)
	#watchers = new Set<WebSocket>();
	#bridgeWs: WebSocket | null = null;
	#bridgeReady = false;
	#behaviorEnabled = true;
	#speechTarget: "robot" | "computer" = "robot";
	#lastAudioResult: Record<string, unknown> | null = null;
	#textStream: Array<{
		id: string;
		role: string;
		text: string;
		source?: string;
		timestamp: string;
	}> = [];
	#textStreamIds = new Set<string>();
	#lastAssistantBroadcast: { text: string; atMs: number } | null = null;
	#activeActions = new Map<string, ActiveActionRecord>();
	#bodyOwnerLeases = new Map<
		string,
		{ generation: number; executionId: string }
	>();
	#settingsRequests = new Map<string, PendingSettingsRpc>();
	#pendingTextObservations = new Map<string, string>();
	#auditLog: Array<Record<string, unknown>> = [];

	constructor(ctx: DurableObjectState, env: WorkerEnv) {
		this.#ctx = ctx;
		this.#env = env;
		this.#initPromise = this.#initializeStorage();
	}

	async #initializeStorage(): Promise<void> {
		const [
			storedAuth,
			storedFastAuth,
			storedTokens,
			storedEpochs,
			storedSim,
			storedSessions,
		] = await Promise.all([
			this.#ctx.storage.get<PasswordVerifierRecord>("auth_verifier"),
			this.#ctx.storage.get<PasswordVerifierRecord>("fast_edge_verifier"),
			this.#ctx.storage.get<Record<string, string>>("robot_tokens"),
			this.#ctx.storage.get<Record<string, number>>("robot_epochs"),
			this.#ctx.storage.get<SimulationSettingsRecord>("simulation"),
			this.#ctx.storage.get<Record<string, StoredSession>>("sessions"),
		]);
		if (storedFastAuth) {
			this.#fastEdgeVerifier = storedFastAuth;
		}

		if (storedAuth) {
			this.#authVerifier = storedAuth;
		} else if (this.#env.BOOTSTRAP_AUTH_VERIFIER_JSON) {
			try {
				const parsed = JSON.parse(
					this.#env.BOOTSTRAP_AUTH_VERIFIER_JSON,
				) as PasswordVerifierRecord;
				if (
					parsed.algorithm === "pbkdf2-sha256" &&
					parsed.salt &&
					parsed.verifier
				) {
					this.#authVerifier = parsed;
					await this.#ctx.storage.put("auth_verifier", parsed);
				}
			} catch {
				// Ignore malformed bootstrap JSON
			}
		}

		if (storedTokens && Object.keys(storedTokens).length > 0) {
			this.#robotTokens = { ...storedTokens };
		} else if (this.#env.BOOTSTRAP_ROBOT_TOKENS_JSON) {
			try {
				const parsed = JSON.parse(this.#env.BOOTSTRAP_ROBOT_TOKENS_JSON) as
					| { tokens?: Record<string, string> }
					| Record<string, string>;
				const map =
					parsed &&
					typeof parsed === "object" &&
					"tokens" in parsed &&
					parsed.tokens
						? (parsed.tokens as Record<string, string>)
						: (parsed as Record<string, string>);
				this.#robotTokens = { ...map };
				await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
			} catch {
				// Ignore malformed bootstrap JSON
			}
		}
		if (!this.#robotTokens["ainekio-v2-sim"]) {
			this.#robotTokens["ainekio-v2-sim"] = randomUrlSafeToken(32);
			await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
		}

		if (storedEpochs) {
			this.#robotEpochs = { ...storedEpochs };
		}

		if (storedSim && storedSim.room_key) {
			this.#simulation = { ...DEFAULT_SIMULATION_SETTINGS, ...storedSim };
		} else {
			let bootstrapSim: Partial<SimulationSettingsRecord> = {};
			if (this.#env.BOOTSTRAP_SIMULATION_JSON) {
				try {
					bootstrapSim = JSON.parse(
						this.#env.BOOTSTRAP_SIMULATION_JSON,
					) as Partial<SimulationSettingsRecord>;
				} catch {
					// Ignore
				}
			}
			this.#simulation = {
				...DEFAULT_SIMULATION_SETTINGS,
				...bootstrapSim,
				room_key: bootstrapSim.room_key || randomUrlSafeToken(18),
			};
			await this.#ctx.storage.put("simulation", this.#simulation);
		}

		const now = Date.now();
		if (storedSessions) {
			for (const [tok, sess] of Object.entries(storedSessions)) {
				if (sess && sess.expiresAt > now) {
					this.#sessions.set(tok, sess);
				}
			}
		}
	}

	async #persistSessions(): Promise<void> {
		const now = Date.now();
		const record: Record<string, StoredSession> = {};
		for (const [tok, sess] of this.#sessions) {
			if (sess.expiresAt > now) {
				record[tok] = sess;
			} else {
				this.#sessions.delete(tok);
			}
		}
		await this.#ctx.storage.put("sessions", record);
	}

	#recordAudit(event: string, extra?: Record<string, unknown>): void {
		this.#auditLog.push({
			timestamp: Date.now() / 1000,
			event,
			...(extra ?? {}),
		});
		if (this.#auditLog.length > 60) {
			this.#auditLog.splice(0, this.#auditLog.length - 60);
		}
	}

	#recordTextMessage(raw: {
		id?: string;
		text: string;
		role?: string;
		source?: string;
		timestamp?: string;
	}): {
		id: string;
		role: string;
		text: string;
		source?: string;
		timestamp: string;
	} | null {
		const clean = raw.text.trim();
		if (!clean) return null;
		const id = (raw.id && raw.id.trim()) || `mh-${crypto.randomUUID()}`;
		if (this.#textStreamIds.has(id)) return null;
		const role =
			raw.role === "user" || raw.role === "system" ? raw.role : "assistant";
		const entry = {
			id,
			role,
			text: clean.slice(0, 4000),
			...(raw.source ? { source: raw.source.slice(0, 64) } : {}),
			timestamp:
				raw.timestamp && raw.timestamp.trim()
					? raw.timestamp.trim()
					: new Date().toISOString(),
		};
		this.#textStreamIds.add(id);
		this.#textStream.push(entry);
		if (this.#textStream.length > 80) {
			const removed = this.#textStream.shift();
			if (removed) this.#textStreamIds.delete(removed.id);
		}
		return entry;
	}

	#emitAssistantText(
		raw: {
			id?: string;
			text: string;
			source?: string;
			timestamp?: string;
		},
		conn?: RobotConnection,
	): void {
		const clean = raw.text.trim();
		if (!clean) return;
		const now = Date.now();
		const isSystemNotice = raw.source === "system";
		if (
			!isSystemNotice &&
			this.#lastAssistantBroadcast &&
			this.#lastAssistantBroadcast.text === clean &&
			now - this.#lastAssistantBroadcast.atMs < 15_000
		) {
			return;
		}
		if (!isSystemNotice) {
			this.#lastAssistantBroadcast = { text: clean, atMs: now };
		}
		const recorded = this.#recordTextMessage({
			...(raw.id ? { id: raw.id } : {}),
			text: clean,
			role: isSystemNotice ? "system" : "assistant",
			...(raw.source ? { source: raw.source } : {}),
			...(raw.timestamp ? { timestamp: raw.timestamp } : {}),
		});
		const target =
			conn ??
			(() => {
				const activeId = this.#selectActiveRobotId();
				return activeId ? this.#robots.get(activeId) : undefined;
			})();
		if (
			recorded &&
			target?.authenticated &&
			(target.isVirtual || target.features.includes("room_chat_v1"))
		) {
			try {
				target.ws.send(
					JSON.stringify({
						t: "event",
						name: "assistant_text",
						text: recorded.text,
						...(raw.source ? { source: raw.source } : {}),
					}),
				);
			} catch {
				// Ignore
			}
		}
	}

	#ensureRobotCameraConfigured(conn: RobotConnection): void {
		if (!conn.authenticated || conn.cameraConfigured) return;
		if (conn.status.camera_ready !== true) return;
		if (
			conn.features.includes("command_deadline_v1") &&
			conn.bodyClockMs === null
		) {
			return;
		}
		conn.cameraConfigured = true;
		const saved = this.#cameraSettings[conn.robotId];
		const settings = saved ?? {
			on: true,
			fps: conn.isVirtual ? 1 : 2,
			resolution: "VGA",
			...(conn.features.includes("camera_profiles_v1")
				? { snapshot_resolution: "960P" }
				: {}),
		};
		this.#cameraSettings[conn.robotId] = settings;
		try {
			this.#dispatchRobotCommand(
				conn,
				{
					t: "cam",
					on: settings.on,
					fps: settings.fps,
					res: settings.resolution,
					...(settings.snapshot_resolution &&
					conn.features.includes("camera_profiles_v1")
						? { snapshot_res: settings.snapshot_resolution }
						: {}),
				},
				{ source: "manual" },
			);
		} catch {
			conn.cameraConfigured = false;
		}
	}

	async fetch(request: Request): Promise<Response> {
		await this.#initPromise;
		const url = new URL(request.url);
		const upgrade = request.headers.get("Upgrade")?.toLowerCase();

		if (upgrade === "websocket") {
			if (url.pathname === "/robot") {
				return this.#handleRobotUpgrade(request);
			}
			if (url.pathname === "/environment") {
				return this.#handleEnvironmentUpgrade(request);
			}
			return new Response("Unknown WebSocket endpoint", { status: 404 });
		}

		if (url.pathname.startsWith("/api/")) {
			return this.#handleApiRequest(request, url);
		}

		return new Response("Not Found", { status: 404 });
	}

	#jsonResponse(
		request: Request,
		status: number,
		payload: unknown,
		extraHeaders?: Record<string, string>,
	): Response {
		return new Response(JSON.stringify(payload), {
			status,
			headers: {
				"Content-Type": "application/json; charset=utf-8",
				"Cache-Control": "no-store",
				...corsHeaders(request),
				...(extraHeaders ?? {}),
			},
		});
	}

	#authenticateSession(request: Request): StoredSession | null {
		const authHeader = request.headers.get("Authorization") ?? "";
		let candidate: string | null = null;
		if (authHeader.startsWith("Bearer ")) {
			candidate = authHeader.slice("Bearer ".length).trim();
		}
		if (!candidate) {
			candidate = parseCookieToken(request.headers.get("Cookie"));
		}
		if (!candidate) {
			return null;
		}
		const session = this.#sessions.get(candidate);
		if (!session) {
			return null;
		}
		const now = Date.now();
		if (session.expiresAt <= now) {
			this.#sessions.delete(candidate);
			return null;
		}
		session.expiresAt = now + SESSION_TTL_MS;
		return session;
	}

	async #handleApiRequest(request: Request, url: URL): Promise<Response> {
		if (request.method === "OPTIONS") {
			return new Response(null, {
				status: 204,
				headers: corsHeaders(request),
			});
		}

		const rawOrigin = request.headers.get("Origin");
		if (request.method === "POST" && rawOrigin && !isAllowedOrigin(rawOrigin)) {
			return this.#jsonResponse(request, 403, { error: "origin_not_allowed" });
		}

		if (url.pathname === "/api/login" && request.method === "POST") {
			return this.#handleLogin(request);
		}

		const session = this.#authenticateSession(request);
		if (!session) {
			return this.#jsonResponse(request, 401, {
				error: "authentication_required",
			});
		}

		if (url.pathname === "/api/session" && request.method === "GET") {
			return this.#jsonResponse(request, 200, {
				ok: true,
				csrf: session.csrf,
				token: session.token,
				environment_connected: this.#isBridgeOpen(),
			});
		}

		if (request.method === "POST") {
			const csrf = request.headers.get("X-Ainekio-CSRF") ?? "";
			if (!csrf || !constantTimeEqualStrings(csrf, session.csrf)) {
				return this.#jsonResponse(request, 403, { error: "csrf_invalid" });
			}
		}

		if (url.pathname === "/api/logout" && request.method === "POST") {
			this.#sessions.delete(session.token);
			await this.#persistSessions();
			return this.#jsonResponse(
				request,
				200,
				{ ok: true },
				{
					"Set-Cookie": `${SESSION_COOKIE_NAME}=; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=0`,
				},
			);
		}

		if (url.pathname === "/api/settings/password" && request.method === "POST") {
			return this.#handlePasswordChange(request);
		}

		if (url.pathname === "/api/tokens/generate" && request.method === "POST") {
			return this.#handleTokenGenerate(request);
		}

		return this.#handleControlApi(request, url);
	}

	async #handleLogin(request: Request): Promise<Response> {
		const clientIp =
			request.headers.get("CF-Connecting-IP") ?? "unknown-client";
		const now = Date.now();
		const failureEntry = this.#loginFailures.get(clientIp);
		if (failureEntry) {
			if (now - failureEntry.windowStart > LOGIN_WINDOW_MS) {
				this.#loginFailures.delete(clientIp);
			} else if (failureEntry.count >= MAX_LOGIN_FAILURES_PER_WINDOW) {
				return this.#jsonResponse(request, 429, {
					error: "Too many login attempts. Wait one minute and try again.",
				});
			}
		}

		if (!this.#authVerifier) {
			return this.#jsonResponse(request, 503, {
				error: "Operator password verifier is not initialized on edge hub.",
			});
		}

		let body: { password?: unknown };
		try {
			body = (await request.json()) as { password?: unknown };
		} catch {
			return this.#jsonResponse(request, 400, { error: "invalid_json" });
		}
		const password = typeof body.password === "string" ? body.password : "";
		let valid = false;
		if (password) {
			if (this.#fastEdgeVerifier) {
				valid = await verifyPasswordPbkdf2Sha256(
					password,
					this.#fastEdgeVerifier,
				);
			} else {
				valid = await verifyPasswordPbkdf2Sha256(password, this.#authVerifier);
				if (valid && this.#authVerifier.iterations > 100_000) {
					this.#fastEdgeVerifier = await createPasswordVerifierRecord(
						password,
						100_000,
					);
					await this.#ctx.storage.put(
						"fast_edge_verifier",
						this.#fastEdgeVerifier,
					);
				}
			}
		}
		if (!valid) {
			const prev = this.#loginFailures.get(clientIp);
			if (!prev || now - prev.windowStart > LOGIN_WINDOW_MS) {
				this.#loginFailures.set(clientIp, { count: 1, windowStart: now });
			} else {
				prev.count += 1;
			}
			return this.#jsonResponse(request, 401, { error: "Invalid password" });
		}

		this.#loginFailures.delete(clientIp);
		const token = randomUrlSafeToken(32);
		const csrf = randomUrlSafeToken(24);
		this.#sessions.set(token, {
			token,
			csrf,
			expiresAt: now + SESSION_TTL_MS,
		});
		await this.#persistSessions();
		this.#recordAudit("operator_login");

		return this.#jsonResponse(
			request,
			200,
			{ ok: true, token, csrf },
			{
				"Set-Cookie": `${SESSION_COOKIE_NAME}=${token}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=${Math.floor(SESSION_TTL_MS / 1000)}`,
			},
		);
	}

	async #handlePasswordChange(request: Request): Promise<Response> {
		let body: { password?: unknown };
		try {
			body = (await request.json()) as { password?: unknown };
		} catch {
			return this.#jsonResponse(request, 400, { error: "invalid_json" });
		}
		const nextPassword = typeof body.password === "string" ? body.password : "";
		if (nextPassword.length < 12) {
			return this.#jsonResponse(request, 400, {
				error: "Password must be at least 12 characters.",
			});
		}
		const verifier = await createPasswordVerifierRecord(nextPassword, 240_000);
		const fastVerifier = await createPasswordVerifierRecord(
			nextPassword,
			100_000,
		);
		this.#authVerifier = verifier;
		this.#fastEdgeVerifier = fastVerifier;
		await Promise.all([
			this.#ctx.storage.put("auth_verifier", verifier),
			this.#ctx.storage.put("fast_edge_verifier", fastVerifier),
		]);
		this.#recordAudit("password_updated");
		return this.#jsonResponse(request, 200, { ok: true });
	}

	async #handleTokenGenerate(request: Request): Promise<Response> {
		let body: { robot_id?: unknown };
		try {
			body = (await request.json()) as { robot_id?: unknown };
		} catch {
			return this.#jsonResponse(request, 400, { error: "invalid_json" });
		}
		const robotId =
			typeof body.robot_id === "string" ? body.robot_id.trim() : "";
		if (!/^[a-zA-Z0-9._-]{2,64}$/.test(robotId)) {
			return this.#jsonResponse(request, 400, { error: "Invalid robot_id" });
		}
		const token = randomUrlSafeToken(32);
		this.#robotTokens[robotId] = token;
		await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
		this.#recordAudit("token_generated", { robot_id: robotId });
		return this.#jsonResponse(request, 200, {
			ok: true,
			robot_id: robotId,
			token,
		});
	}

	// =========================================================================
	// Robot Selection & Simulation Snapshot
	// =========================================================================

	#selectActiveRobotId(): string | null {
		const physicalIds: string[] = [];
		for (const [id, conn] of this.#robots) {
			if (conn.authenticated && !conn.isVirtual) {
				physicalIds.push(id);
			}
		}
		if (this.#preferredRobotId) {
			const pref = this.#robots.get(this.#preferredRobotId);
			if (pref?.authenticated && (!pref.isVirtual || physicalIds.length === 0)) {
				return this.#preferredRobotId;
			}
		}
		const firstPhysical = physicalIds[0];
		if (firstPhysical) {
			return firstPhysical;
		}
		for (const [id, conn] of this.#robots) {
			if (conn.authenticated) {
				return id;
			}
		}
		return null;
	}

	#buildSimulationSnapshot(includeSecrets: boolean) {
		const simConn = this.#robots.get("ainekio-v2-sim");
		const physicalRobotIds: string[] = [];
		for (const [id, conn] of this.#robots) {
			if (conn.authenticated && !conn.isVirtual) {
				physicalRobotIds.push(id);
			}
		}
		const { room_key, ...publicSettings } = this.#simulation;
		return {
			settings: {
				...publicSettings,
				robot_id: "ainekio-v2-sim",
				display_name: publicSettings.name,
			},
			robot_id: "ainekio-v2-sim",
			robot_connected: Boolean(simConn?.authenticated),
			headless: {
				supported: false,
				running: false,
				config: null,
			},
			standby: {
				auto_standby: this.#simulation.auto_standby,
				resume_delay_s: this.#simulation.standby_resume_delay_s,
				supervisor_running: false,
				parked_for_physical: physicalRobotIds.length > 0,
				physical_robot_ids: physicalRobotIds,
				manual_paused: false,
				resume_in_s: null,
			},
			relay: {
				configured: true,
				running: true,
				ready: true,
				public_ws_url: "wss://body.ainek.io/robot",
			},
			links: {
				remote_ws_url: "wss://body.ainek.io/robot",
				local_ws_url: "wss://body.ainek.io/robot",
				room_invite_url: "https://body.ainek.io/",
			},
			...(includeSecrets
				? {
						launch: {
							room_key,
							robot_id: "ainekio-v2-sim",
							robot_token: this.#robotTokens["ainekio-v2-sim"] ?? "",
						},
					}
				: {}),
		};
	}

	#buildRobotsRecord(): Record<string, Record<string, unknown>> {
		const now = Date.now();
		const robots: Record<string, Record<string, unknown>> = {};
		for (const [robotId, live] of this.#robots) {
			if (!live.authenticated) continue;
			const ageMs = Math.max(0, now - live.lastSeenAt);
			robots[robotId] = {
				connected: true,
				connection_state: ageMs >= CONTROL_STALE_MS * 3 ? "stale" : "online",
				epoch: live.epoch,
				model: live.model,
				firmware: live.firmware,
				virtual: live.isVirtual,
				transport: "cloud",
				features: live.features,
				heartbeat_age_ms: ageMs,
				...(live.capabilities ? { capabilities: live.capabilities } : {}),
				...(live.audioInput ? { audio_input: live.audioInput } : {}),
				...(live.bodyCommandSequence !== null
					? { body_command_sequence: live.bodyCommandSequence }
					: {}),
				...(live.activeWalk
					? {
							active_walk_sequence: live.activeWalk.seq,
							active_walk: {
								dir: live.activeWalk.dir,
								gait: live.activeWalk.gait,
								steps: live.activeWalk.steps,
							},
						}
					: {}),
				...(live.activeSpeechSeq !== null
					? { active_speech_sequence: live.activeSpeechSeq }
					: {}),
				status: live.status,
			};
		}
		return robots;
	}

	async #handleControlApi(request: Request, url: URL): Promise<Response> {
		if (url.pathname === "/api/status" && request.method === "GET") {
			const robots = this.#buildRobotsRecord();
			const selectedRobotId = this.#selectActiveRobotId();
			return this.#jsonResponse(request, 200, {
				robots,
				metahuman: {
					connected: this.#isBridgeOpen(),
					robotId: selectedRobotId,
					behaviorEnabled: this.#behaviorEnabled,
					messages: this.#textStream,
				},
				token_robot_ids: Object.keys(this.#robotTokens),
				camera_settings: this.#cameraSettings,
				motion_systems: {},
				recognition: {
					enabled: false,
					configured: false,
					active_target: null,
				},
				simulation: this.#buildSimulationSnapshot(false),
				audit: this.#auditLog,
			});
		}

		if (url.pathname === "/api/simulation") {
			if (request.method === "GET") {
				return this.#jsonResponse(
					request,
					200,
					this.#buildSimulationSnapshot(true),
				);
			}
			if (request.method === "POST") {
				const body = (await request.json().catch(() => ({}))) as Record<
					string,
					unknown
				>;
				const next: SimulationSettingsRecord = {
					...this.#simulation,
					...(typeof body.level === "string" && body.level.trim()
						? { level: body.level.trim() }
						: {}),
					...(typeof body.model === "string" && body.model.trim()
						? { model: body.model.trim() }
						: {}),
					...(typeof body.room === "string" && body.room.trim()
						? { room: body.room.trim() }
						: {}),
					...(typeof body.display_name === "string" && body.display_name.trim()
						? { name: body.display_name.trim() }
						: typeof body.name === "string" && body.name.trim()
							? { name: body.name.trim() }
							: {}),
					...(typeof body.auto_standby === "boolean"
						? { auto_standby: body.auto_standby }
						: {}),
					...(typeof body.standby_resume_delay_s === "number" &&
					Number.isFinite(body.standby_resume_delay_s)
						? {
								standby_resume_delay_s: Math.max(
									1,
									Math.min(120, Math.round(body.standby_resume_delay_s)),
								),
							}
						: {}),
				};
				this.#simulation = next;
				await this.#ctx.storage.put("simulation", next);
				return this.#jsonResponse(
					request,
					200,
					this.#buildSimulationSnapshot(true),
				);
			}
		}

		if (url.pathname === "/api/camera/frame" && request.method === "GET") {
			const robotId =
				url.searchParams.get("robot_id") ?? this.#selectActiveRobotId() ?? "";
			const afterRaw = url.searchParams.get("after");
			const after =
				afterRaw !== null && /^\d+$/.test(afterRaw) ? Number(afterRaw) : null;
			const cached = this.#cameraCache.get(robotId);
			if (!cached || (after !== null && cached.counter <= after)) {
				return new Response(null, {
					status: 204,
					headers: corsHeaders(request),
				});
			}
			return new Response(cached.jpeg, {
				status: 200,
				headers: {
					"Content-Type": "image/jpeg",
					"Cache-Control": "no-store",
					"X-Ainekio-Camera-Counter": String(cached.counter),
					...corsHeaders(request),
				},
			});
		}

		if (url.pathname === "/api/environment/robot" && request.method === "POST") {
			const body = (await request.json().catch(() => ({}))) as {
				robot_id?: unknown;
			};
			this.#preferredRobotId =
				typeof body.robot_id === "string" && body.robot_id.trim()
					? body.robot_id.trim()
					: null;
			this.#broadcastAvailability();
			this.#pushEnvironmentObservation();
			return this.#jsonResponse(request, 200, {
				ok: true,
				preferred_robot_id: this.#preferredRobotId,
			});
		}

		if (url.pathname === "/api/behavior-control" && request.method === "POST") {
			const body = (await request.json().catch(() => ({}))) as {
				enabled?: unknown;
			};
			const enabled =
				typeof body.enabled === "boolean" ? body.enabled : undefined;
			if (this.#isBridgeOpen()) {
				try {
					const res = await this.#requestBridgeSettings(
						"behavior.settings",
						enabled === undefined ? {} : { enabled },
					);
					if (typeof res.enabled === "boolean") {
						this.#behaviorEnabled = res.enabled;
					} else if (enabled !== undefined) {
						this.#behaviorEnabled = enabled;
					}
					return this.#jsonResponse(request, 200, {
						ok: true,
						enabled: this.#behaviorEnabled,
					});
				} catch (err) {
					return this.#jsonResponse(request, 502, {
						error:
							err instanceof Error ? err.message : "Ainekio OS settings failed",
					});
				}
			}
			if (enabled !== undefined) {
				this.#behaviorEnabled = enabled;
			}
			return this.#jsonResponse(request, 200, {
				ok: true,
				enabled: this.#behaviorEnabled,
			});
		}

		if (url.pathname === "/api/speech-output" && request.method === "POST") {
			const body = (await request.json().catch(() => ({}))) as {
				playbackTarget?: unknown;
			};
			if (body.playbackTarget === "robot" || body.playbackTarget === "computer") {
				this.#speechTarget = body.playbackTarget;
				this.#pushEnvironmentObservation();
			}
			return this.#jsonResponse(request, 200, {
				ok: true,
				playbackTarget: this.#speechTarget,
			});
		}

		if (url.pathname === "/api/metahuman-stream" && request.method === "POST") {
			const body = (await request.json().catch(() => ({}))) as {
				op?: unknown;
				text?: unknown;
			};
			if (body.op === "clear") {
				this.#textStream = [];
				this.#textStreamIds.clear();
				return this.#jsonResponse(request, 200, { ok: true });
			}
			const clean =
				typeof body.text === "string" ? body.text.trim().slice(0, 500) : "";
			if (!clean) {
				return this.#jsonResponse(request, 400, {
					error: "Message text must not be empty",
				});
			}
			if (!this.#isBridgeOpen()) {
				return this.#jsonResponse(request, 503, {
					error:
						"Ainekio OS Environment Bridge is offline. Start Ainekio OS to send instructions.",
				});
			}
			const eventId = `operator-text:${crypto.randomUUID()}`;
			const timestamp = new Date().toISOString();
			const robotId = this.#selectActiveRobotId();
			this.#recordTextMessage({
				id: eventId,
				text: clean,
				role: "user",
				source: "body-control",
				timestamp,
			});
			const cached = robotId ? this.#cameraCache.get(robotId) : undefined;
			const conn = robotId ? this.#robots.get(robotId) : undefined;
			const visual =
				cached && conn && cached.epoch === conn.epoch
					? this.#buildCameraVisual(cached, { correlationId: eventId })
					: undefined;
			this.#pushEnvironmentObservation({
				...(visual ? { visual } : {}),
				text: [
					{
						id: eventId,
						source: "player",
						text: clean,
						timestamp,
						senderId: robotId ?? "operator",
						senderName: "Operator",
						channel: "body-control",
					},
				],
			});
			return this.#jsonResponse(request, 200, { ok: true, id: eventId });
		}

		if (url.pathname === "/api/robot/servo-feedback" && request.method === "GET") {
			const robotId =
				url.searchParams.get("robot_id") ?? this.#selectActiveRobotId() ?? "";
			const conn = this.#robots.get(robotId);
			return this.#jsonResponse(request, 200, {
				robot_id: robotId,
				feedback: conn?.status.servo_feedback ?? null,
			});
		}

		if (url.pathname === "/api/robot/recordings" && request.method === "GET") {
			return this.#jsonResponse(request, 200, { recordings: [] });
		}

		if (
			request.method === "POST" &&
			(url.pathname === "/api/intent" ||
				url.pathname === "/api/request-motion" ||
				url.pathname === "/api/stop" ||
				url.pathname === "/api/detach" ||
				url.pathname === "/api/snap" ||
				url.pathname === "/api/camera" ||
				url.pathname === "/api/balance" ||
				url.pathname === "/api/motion-speed" ||
				url.pathname === "/api/speaker" ||
				url.pathname === "/api/microphone" ||
				url.pathname === "/api/wake" ||
				url.pathname === "/api/storage" ||
				url.pathname === "/api/calibration/neutral" ||
				url.pathname === "/api/calibration/save" ||
				url.pathname === "/api/calibration/servo")
		) {
			const body = (await request.json().catch(() => ({}))) as Record<
				string,
				unknown
			>;
			const robotId =
				typeof body.robot_id === "string" && body.robot_id.trim()
					? body.robot_id.trim()
					: this.#selectActiveRobotId();
			if (!robotId) {
				return this.#jsonResponse(request, 409, {
					error: "No robot is currently connected to Body Control Online.",
				});
			}
			const conn = this.#robots.get(robotId);
			if (!conn || !conn.authenticated) {
				return this.#jsonResponse(request, 409, {
					error: `Robot ${robotId} is offline.`,
				});
			}

			const { robot_id: _rid, params: nestedParams, ...rest } = body;
			const extraParams = isRecord(nestedParams) ? nestedParams : {};
			let cmd: Record<string, unknown>;

			if (url.pathname === "/api/stop") {
				cmd = { t: "stop", ...(body.detach === true ? { detach: true } : {}) };
			} else if (url.pathname === "/api/detach") {
				cmd = { t: "stop", detach: true };
			} else if (url.pathname === "/api/snap") {
				cmd = { t: "snap" };
			} else if (url.pathname === "/api/camera") {
				const on = typeof body.on === "boolean" ? body.on : true;
				const fps = typeof body.fps === "number" ? body.fps : 5;
				const res = typeof body.resolution === "string" ? body.resolution : typeof body.res === "string" ? body.res : "VGA";
				this.#cameraSettings[robotId] = {
					on,
					fps,
					resolution: res,
					...(typeof body.snapshot_resolution === "string"
						? { snapshot_resolution: body.snapshot_resolution }
						: {}),
				};
				cmd = {
					t: "cam",
					on,
					fps,
					res,
					...(typeof body.snapshot_resolution === "string"
						? { snapshot_res: body.snapshot_resolution }
						: {}),
				};
			} else if (url.pathname === "/api/balance") {
				cmd = { t: "balance", ...rest, ...extraParams };
			} else if (url.pathname === "/api/motion-speed") {
				cmd = { t: "motion_speed", ...rest, ...extraParams };
			} else if (url.pathname === "/api/speaker") {
				cmd = {
					t: "speaker",
					volume_percent:
						typeof body.volume_percent === "number" ? body.volume_percent : 80,
				};
			} else if (url.pathname === "/api/microphone") {
				cmd = { t: "mic", ...rest, ...extraParams };
			} else if (url.pathname === "/api/wake") {
				cmd = { t: "wake", ...rest, ...extraParams };
			} else if (url.pathname === "/api/storage") {
				cmd = { t: "storage", ...rest, ...extraParams };
			} else if (url.pathname === "/api/calibration/neutral") {
				cmd = { t: "calibration", op: "neutral" };
			} else if (url.pathname === "/api/calibration/save") {
				cmd = { t: "calibration", op: "save" };
			} else if (url.pathname === "/api/calibration/servo") {
				cmd = { t: "calibration", op: "set", ...rest };
			} else if (url.pathname === "/api/request-motion") {
				const desc =
					typeof body.description === "string" ? body.description : "";
				const direct = matchDirectPostureOrEmote(
					desc,
					supportedBodyCommands(conn),
				);
				if (!direct) {
					return this.#jsonResponse(request, 503, {
						error:
							"Custom freeform trajectory synthesis requires a local Freestyle GPU worker; standard postures (stand, sit, lay, wave, stretch, bow, dance) work directly.",
					});
				}
				cmd = { t: "intent", name: direct.name, ...direct.params };
			} else {
				cmd = { t: "intent", ...rest, ...extraParams };
			}

			try {
				const dispatched = this.#dispatchRobotCommand(conn, cmd, {
					source: "manual",
				});
				return this.#jsonResponse(request, 200, {
					ok: true,
					seq: dispatched.seq,
				});
			} catch (err) {
				return this.#jsonResponse(request, 409, {
					error: err instanceof Error ? err.message : "Dispatch failed",
				});
			}
		}

		return this.#jsonResponse(request, 503, {
			error: "Endpoint unavailable in pure cloud Body Control mode.",
		});
	}

	// =========================================================================
	// WebSocket 1: `/robot` (`wss://body.ainek.io/robot`)
	// =========================================================================

	#observeRobotClock(
		conn: RobotConnection,
		msg: Record<string, unknown>,
	): void {
		if (!conn.features.includes("command_deadline_v1")) return;
		const val = msg.clock_ms;
		if (
			typeof val === "number" &&
			Number.isInteger(val) &&
			(conn.bodyClockMs === null || val >= conn.bodyClockMs)
		) {
			conn.bodyClockMs = val;
			conn.bodyClockReceivedAtMs = Date.now();
		}
	}

	#computeRobotDeadlineMs(
		conn: RobotConnection,
		receivedAtMs: number,
		validityMs = MAX_ACTION_AGE_MS,
	): number {
		const now = Date.now();
		if (conn.bodyClockMs === null) {
			throw new Error("body clock missing from authenticated session");
		}
		const ageMs = Math.max(0, now - receivedAtMs);
		const remaining = Math.min(1000, Math.floor(validityMs - ageMs)) - 5;
		if (remaining <= 0) {
			throw new Error("action validity exhausted before dispatch");
		}
		const elapsedMs = Math.max(0, Math.floor(now - conn.bodyClockReceivedAtMs));
		return conn.bodyClockMs + elapsedMs + remaining;
	}

	#dispatchRobotCommand(
		conn: RobotConnection,
		rawCommand: Record<string, unknown>,
		options?: {
			readonly receivedAtMs?: number;
			readonly validityMs?: number;
			readonly source?: "coordinator" | "manual";
			readonly isWalkUpdate?: boolean;
		},
	): DispatchedRobotCommand {
		if (!conn.authenticated || conn.ws.readyState !== WebSocket.READY_STATE_OPEN) {
			throw new Error(`robot ${conn.robotId} is offline`);
		}
		if (conn.nextSeq > MAX_SEQUENCE) {
			throw new Error("session sequence space exhausted");
		}
		const receivedAtMs = options?.receivedAtMs ?? Date.now();
		const validityMs = options?.validityMs ?? MAX_ACTION_AGE_MS;
		const message: Record<string, unknown> = { ...rawCommand };

		if (conn.features.includes("command_deadline_v1")) {
			message.epoch = conn.epoch;
			if (message.t !== "stop") {
				message.deadline_ms = this.#computeRobotDeadlineMs(
					conn,
					receivedAtMs,
					validityMs,
				);
			}
		}

		const seq = conn.nextSeq;
		conn.nextSeq += 1;
		message.seq = seq;

		const isBodyMotion =
			message.t === "stop" ||
			message.t === "motion_plan" ||
			message.t === "servo" ||
			message.t === "mode" ||
			message.t === "state" ||
			(message.t === "calibration" && message.op !== "get") ||
			(message.t === "intent" &&
				message.name !== "face" &&
				message.name !== "say");

		if (isBodyMotion) {
			if (
				options?.isWalkUpdate &&
				typeof message.update === "number" &&
				options.source === "coordinator"
			) {
				conn.bodyCommandSequence = message.update;
			} else {
				conn.bodyCommandSequence = seq;
			}

			if (
				message.t === "intent" &&
				message.name === "walk" &&
				!("update" in message)
			) {
				conn.activeWalk = {
					seq,
					dir: typeof message.dir === "string" ? message.dir : "fwd",
					gait: typeof message.gait === "string" ? message.gait : "walk",
					steps: typeof message.steps === "number" ? message.steps : 1,
				};
			} else if (!("update" in message)) {
				conn.activeWalk = null;
			}
		}

		let resolveAck!: (msg: Record<string, unknown>) => void;
		let resolveTerminal!: (msg: Record<string, unknown>) => void;
		const ackPromise = new Promise<Record<string, unknown>>((res) => {
			resolveAck = res;
		});
		const terminalPromise = new Promise<Record<string, unknown>>((res) => {
			resolveTerminal = res;
		});

		const pendingEntry: PendingRobotCommand = {
			seq,
			command: message,
			needsDone: commandNeedsDone(message),
			acknowledged: false,
			resolveAck,
			resolveTerminal,
		};
		conn.pending.set(seq, pendingEntry);

		try {
			conn.ws.send(JSON.stringify(message));
		} catch (err) {
			conn.pending.delete(seq);
			throw err;
		}

		return { seq, ackPromise, terminalPromise };
	}

	#finishPendingRobotCommand(
		conn: RobotConnection,
		seq: number,
		result: Record<string, unknown>,
	): void {
		const pending = conn.pending.get(seq);
		if (!pending) return;
		conn.pending.delete(seq);
		if (conn.activeWalk?.seq === seq) {
			conn.activeWalk = null;
		}
		if (conn.activeSpeechSeq === seq) {
			conn.activeSpeechSeq = null;
		}
		conn.completed.set(seq, result);
		if (conn.completed.size > 256) {
			const oldest = conn.completed.keys().next().value;
			if (typeof oldest === "number") conn.completed.delete(oldest);
		}
		pending.resolveAck(result);
		pending.resolveTerminal(result);
	}

	#cancelAllPendingForRobot(conn: RobotConnection, code: string): void {
		if (conn.speechCancel) {
			conn.speechCancel();
			conn.speechCancel = null;
		}
		for (const [seq] of [...conn.pending]) {
			this.#finishPendingRobotCommand(conn, seq, {
				t: "cancelled",
				seq,
				code,
				outcome_unknown: true,
			});
		}
	}

	#handleRobotBinaryFrame(conn: RobotConnection, bytes: Uint8Array): void {
		const frame = decodeRobotBinaryFrame(bytes);
		if (!frame) return;

		if (frame.frameType === PROTOCOL_BIN_CAMERA_CHUNK) {
			if (frame.payload.byteLength < 8) return;
			const view = new DataView(
				frame.payload.buffer,
				frame.payload.byteOffset,
				frame.payload.byteLength,
			);
			const total = view.getUint32(0, true);
			const offset = view.getUint32(4, true);
			const chunkData = frame.payload.subarray(8);
			if (total === 0 || total > 256 * 1024) return;
			if (offset === 0) {
				conn.cameraChunks = {
					counter: frame.counter,
					total,
					buffer: new Uint8Array(total),
					offset: 0,
				};
			}
			const cur = conn.cameraChunks;
			if (
				!cur ||
				cur.counter !== frame.counter ||
				cur.total !== total ||
				cur.offset !== offset ||
				offset + chunkData.byteLength > total
			) {
				conn.cameraChunks = null;
				return;
			}
			cur.buffer.set(chunkData, offset);
			cur.offset += chunkData.byteLength;
			if (cur.offset === total) {
				conn.cameraChunks = null;
				this.#ingestCameraJpeg(conn, frame.counter, cur.buffer);
			}
			return;
		}

		if (
			frame.frameType === PROTOCOL_BIN_CAMERA_JPEG &&
			frame.payload.byteLength > 0
		) {
			conn.cameraChunks = null;
			this.#ingestCameraJpeg(conn, frame.counter, frame.payload.slice());
			return;
		}

		if (
			frame.frameType === PROTOCOL_BIN_MIC_PCM &&
			frame.payload.byteLength === PCM_FRAME_BYTES
		) {
			if (conn.activeSpeechSeq !== null) return;
			this.#ingestMicPcmFrame(conn, frame.counter, frame.payload.slice());
		}
	}

	#ingestCameraJpeg(
		conn: RobotConnection,
		counter: number,
		jpeg: Uint8Array,
	): void {
		const nowMs = Date.now();
		const cached: CachedCameraFrame = {
			robotId: conn.robotId,
			epoch: conn.epoch,
			counter,
			jpeg,
			receivedAtMs: nowMs,
			timestampIso: new Date(nowMs).toISOString(),
		};
		this.#cameraCache.set(conn.robotId, cached);
		const waiters = this.#pendingSnapWaiters.get(conn.robotId);
		if (waiters && waiters.length > 0) {
			this.#pendingSnapWaiters.delete(conn.robotId);
			for (const w of waiters) {
				w(cached);
			}
		}
	}

	#startMicRecording(
		conn: RobotConnection,
		utteranceId: string,
		wakeTriggered: boolean,
	): void {
		if (conn.micRecording) {
			this.#flushMicRecording(conn, false);
		}
		const flushTimer = setTimeout(() => {
			this.#flushMicRecording(conn, true);
		}, 15_200);
		conn.micRecording = {
			utteranceId,
			startedAt: new Date().toISOString(),
			wakeTriggered,
			firstCounter: null,
			lastCounter: null,
			frameCount: 0,
			missingFrames: 0,
			chunks: [],
			flushTimer,
		};
	}

	#ingestMicPcmFrame(
		conn: RobotConnection,
		counter: number,
		pcmFrame: Uint8Array,
	): void {
		if (!this.#isBridgeOpen()) return;
		if (!conn.micRecording) {
			this.#startMicRecording(
				conn,
				`utt-${conn.robotId}-${conn.epoch}-${counter}`,
				false,
			);
		}
		const rec = conn.micRecording;
		if (!rec) return;

		if (rec.firstCounter === null) {
			rec.firstCounter = counter;
		} else if (rec.lastCounter !== null && counter > rec.lastCounter + 1) {
			const gap = Math.min(
				MAX_UTTERANCE_FRAMES - (rec.frameCount + rec.missingFrames),
				counter - rec.lastCounter - 1,
			);
			if (gap > 0) {
				rec.missingFrames += gap;
				rec.chunks.push(new Uint8Array(gap * PCM_FRAME_BYTES));
			}
		}
		rec.lastCounter = counter;
		rec.frameCount += 1;
		rec.chunks.push(pcmFrame);

		if (rec.frameCount + rec.missingFrames >= MAX_UTTERANCE_FRAMES) {
			this.#flushMicRecording(conn, true);
		}
	}

	#flushMicRecording(conn: RobotConnection, truncated: boolean): void {
		const rec = conn.micRecording;
		if (!rec) return;
		conn.micRecording = null;
		clearTimeout(rec.flushTimer);
		if (
			rec.frameCount < 1 ||
			rec.firstCounter === null ||
			rec.lastCounter === null ||
			!this.#isBridgeOpen()
		) {
			return;
		}
		const totalBytes = rec.chunks.reduce((sum, c) => sum + c.byteLength, 0);
		const merged = new Uint8Array(totalBytes);
		let offset = 0;
		for (const c of rec.chunks) {
			merged.set(c, offset);
			offset += c.byteLength;
		}
		try {
			const packet = encodeAudioUtterancePacket({
				sessionId: SESSION_ID,
				utteranceId: rec.utteranceId,
				robotId: conn.robotId,
				epoch: conn.epoch,
				startedAt: rec.startedAt,
				endedAt: new Date().toISOString(),
				firstCounter: rec.firstCounter,
				lastCounter: rec.lastCounter,
				frameCount: rec.frameCount,
				missingFrames: rec.missingFrames,
				wakeTriggered: rec.wakeTriggered,
				truncated,
				pcmData: merged,
			});
			this.#bridgeWs?.send(packet);
		} catch {
			// Ignore malformed or oversized utterance
		}
	}

	#handleRobotUpgrade(_request: Request): Response {
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		const conn: RobotConnection = {
			ws: server,
			robotId: "",
			epoch: 0,
			authenticated: false,
			isVirtual: false,
			model: "v2-12servo",
			firmware: "",
			features: [],
			capabilities: null,
			bodyClockMs: null,
			bodyClockReceivedAtMs: 0,
			nextSeq: 1,
			connectedAt: Date.now(),
			lastSeenAt: Date.now(),
			status: {},
			audioInput: null,
			cameraMetadata: null,
			cameraConfigured: false,
			cameraChunks: null,
			pending: new Map(),
			completed: new Map(),
			bodyCommandSequence: null,
			activeWalk: null,
			activeSpeechSeq: null,
			speechCancel: null,
			micRecording: null,
			pingTimer: null,
		};

		server.addEventListener("message", (event) => {
			conn.lastSeenAt = Date.now();
			if (typeof event.data !== "string") {
				if (!conn.authenticated) return;
				const bytes =
					event.data instanceof ArrayBuffer
						? new Uint8Array(event.data)
						: new Uint8Array(
								event.data.buffer,
								event.data.byteOffset,
								event.data.byteLength,
							);
				this.#handleRobotBinaryFrame(conn, bytes);
				return;
			}

			let msg: Record<string, unknown>;
			try {
				msg = JSON.parse(event.data) as Record<string, unknown>;
			} catch {
				server.close(1002, "malformed json");
				return;
			}

			if (!conn.authenticated) {
				if (msg.t !== "hello" || typeof msg.id !== "string") {
					server.close(1002, "malformed hello");
					return;
				}
				if (msg.ver !== PROTOCOL_VERSION) {
					server.send(JSON.stringify({ t: "err", code: "ver" }));
					server.close(4002, "unsupported protocol version");
					return;
				}
				const robotId = msg.id;
				const supplied = typeof msg.auth === "string" ? msg.auth : "";
				const expected = this.#robotTokens[robotId];
				if (!expected || !constantTimeEqualStrings(supplied, expected)) {
					server.send(JSON.stringify({ t: "err", code: "auth" }));
					server.close(4001, "authentication failed");
					return;
				}

				const prev = this.#robots.get(robotId);
				if (prev && prev.ws !== server) {
					this.#cancelAllPendingForRobot(prev, "superseded");
					if (prev.pingTimer) clearInterval(prev.pingTimer);
					try {
						prev.ws.close(4000, "new authenticated connection");
					} catch {
						// Ignore
					}
				}

				const epoch = (this.#robotEpochs[robotId] ?? 0) + 1;
				this.#robotEpochs[robotId] = epoch;
				void this.#ctx.storage.put("robot_epochs", this.#robotEpochs);

				const features = Array.isArray(msg.features)
					? msg.features.filter((f): f is string => typeof f === "string")
					: [];
				const firmware = typeof msg.fw === "string" ? msg.fw : "";
				conn.robotId = robotId;
				conn.epoch = epoch;
				conn.authenticated = true;
				conn.features = features;
				conn.firmware = firmware;
				conn.isVirtual = isVirtualRobotIdentity(robotId, features, firmware);
				conn.model =
					features.includes("body_capabilities_v1") &&
					typeof msg.model === "string" &&
					msg.model
						? msg.model
						: "v1-8servo";
				conn.capabilities =
					features.includes("body_capabilities_v1") &&
					isRecord(msg.capabilities)
						? { ...msg.capabilities }
						: null;
				this.#observeRobotClock(conn, msg);

				// Automatic physical robot handover: disconnect virtual simulator robots immediately!
				if (!conn.isVirtual) {
					if (
						this.#preferredRobotId &&
						this.#robots.get(this.#preferredRobotId)?.isVirtual
					) {
						this.#preferredRobotId = null;
					}
					for (const [otherId, otherConn] of this.#robots) {
						if (otherConn.isVirtual) {
							this.#robots.delete(otherId);
							this.#cancelAllPendingForRobot(otherConn, "disconnect");
							if (otherConn.pingTimer) clearInterval(otherConn.pingTimer);
							try {
								otherConn.ws.close(1000, "physical_robot_connected");
							} catch {
								// Ignore
							}
						}
					}
				}

				this.#robots.set(robotId, conn);
				this.#recordAudit("robot_connected", {
					robot_id: robotId,
					epoch,
					virtual: conn.isVirtual,
				});
				server.send(
					JSON.stringify({
						t: "welcome",
						ver: PROTOCOL_VERSION,
						epoch,
						profile: "home",
						...(features.includes("command_deadline_v1")
							? { command_deadline_v1: true }
							: {}),
						external_speech: false,
					}),
				);

				conn.pingTimer = setInterval(() => {
					if (conn.ws.readyState !== WebSocket.READY_STATE_OPEN) {
						if (conn.pingTimer) clearInterval(conn.pingTimer);
						return;
					}
					try {
						conn.ws.send(
							JSON.stringify({
								t: "ping",
								external_speech: false,
							}),
						);
					} catch {
						// Ignore
					}
				}, 1000);

				this.#broadcastAvailability();
				this.#pushEnvironmentObservation();
				return;
			}

			if (msg.t === "ping" || msg.t === "pong" || msg.t === "status") {
				this.#observeRobotClock(conn, msg);
			}
			if (
				(msg.t === "ping" || msg.t === "pong") &&
				isRecord(msg.audio) &&
				conn.features.includes("audio_input_v1")
			) {
				conn.audioInput = { ...msg.audio };
			}
			if (msg.t === "ping" || msg.t === "hb") {
				server.send(
					JSON.stringify({
						t: "pong",
						...(typeof msg.ts === "number" ? { ts: msg.ts } : {}),
						external_speech: false,
					}),
				);
				return;
			}
			if (msg.t === "pong") {
				return;
			}

			if (msg.t === "status") {
				const prevCameraReady = conn.status.camera_ready === true;
				const prevImu = conn.status.imu;
				const prevServoFeedback = conn.status.servo_feedback;
				const { t: _t, ...rest } = msg;
				conn.status = {
					...rest,
					status_received_at: new Date().toISOString(),
					...(prevImu !== undefined && rest.imu === undefined
						? { imu: prevImu }
						: {}),
					...(prevServoFeedback !== undefined &&
					rest.servo_feedback === undefined
						? { servo_feedback: prevServoFeedback }
						: {}),
				};
				if (
					conn.features.includes("body_capabilities_v1") &&
					isRecord(msg.capabilities)
				) {
					conn.capabilities = { ...msg.capabilities };
				}
				const nextCameraReady = conn.status.camera_ready === true;
				this.#ensureRobotCameraConfigured(conn);
				if (
					prevCameraReady !== nextCameraReady &&
					this.#selectActiveRobotId() === conn.robotId
				) {
					this.#pushEnvironmentObservation();
				}
				this.#sendRobotStatusTelemetry(conn);
				return;
			}

			if (msg.t === "event") {
				const eventName = msg.name;
				if (eventName === "imu" && isRecord(msg.data)) {
					conn.status = {
						...conn.status,
						imu: {
							...msg.data,
							received_at: new Date().toISOString(),
						},
					};
					this.#sendRobotStatusTelemetry(conn);
					return;
				}
				if (eventName === "servo_feedback" && isRecord(msg.data)) {
					conn.status = {
						...conn.status,
						servo_feedback: { ...msg.data },
					};
					return;
				}
				if (eventName === "wake_word" || eventName === "vad_open") {
					if (conn.activeSpeechSeq === null) {
						const uttId =
							typeof msg.utterance_id === "string" && msg.utterance_id
								? msg.utterance_id
								: `utt-${conn.robotId}-${conn.epoch}-${Date.now()}`;
						this.#startMicRecording(conn, uttId, eventName === "wake_word");
					}
					return;
				}
				if (eventName === "vad_close") {
					this.#flushMicRecording(conn, Boolean(msg.truncated));
					return;
				}
				if (eventName === "room_chat" && typeof msg.text === "string") {
					const clean = msg.text.trim().slice(0, 500);
					if (!clean) return;
					const sender =
						typeof msg.sender === "string" && msg.sender.trim()
							? msg.sender.trim().slice(0, 32)
							: "Visitor";
					const chatId = `room-chat:${crypto.randomUUID()}`;
					const ts = new Date().toISOString();
					this.#recordTextMessage({
						id: chatId,
						text: `${sender}: ${clean}`,
						role: "user",
						source: "multiplayer-room",
						timestamp: ts,
					});
					if (!this.#isBridgeOpen()) {
						this.#emitAssistantText(
							{
								id: `system:${chatId}`,
								text: "Ainekio OS Environment Bridge is offline — start or reconnect Ainekio OS to deliver messages.",
								source: "system",
								timestamp: ts,
							},
							conn,
						);
						return;
					}
					const cached = this.#cameraCache.get(conn.robotId);
					const visual =
						cached && cached.epoch === conn.epoch
							? this.#buildCameraVisual(cached, { correlationId: chatId })
							: undefined;
					const obsId = this.#pushEnvironmentObservation({
						...(visual ? { visual } : {}),
						text: [
							{
								id: chatId,
								source: "player",
								text: clean,
								timestamp: ts,
								senderId:
									typeof msg.sender_id === "string" && msg.sender_id
										? msg.sender_id
										: typeof msg.peer_id === "string" && msg.peer_id
											? msg.peer_id
											: sender,
								senderName: sender,
								channel: "multiplayer-room",
							},
						],
					});
					if (!obsId) {
						this.#emitAssistantText(
							{
								id: `system:${chatId}`,
								text: "Ainekio OS Environment Bridge is offline — start or reconnect Ainekio OS to deliver messages.",
								source: "system",
								timestamp: ts,
							},
							conn,
						);
						return;
					}
					this.#pendingTextObservations.set(obsId, conn.robotId);
					while (this.#pendingTextObservations.size > 32) {
						const oldest = this.#pendingTextObservations.keys().next().value;
						if (typeof oldest !== "string") break;
						this.#pendingTextObservations.delete(oldest);
					}
					return;
				}
				return;
			}

			if (msg.t === "cam_meta") {
				conn.cameraMetadata = { ...msg };
				return;
			}

			const seq = msg.seq;
			if (typeof seq !== "number" || !Number.isInteger(seq)) {
				return;
			}
			const pending = conn.pending.get(seq);
			if (!pending) return;

			if (msg.t === "ack") {
				pending.acknowledged = true;
				pending.resolveAck(msg);
				if (!pending.needsDone) {
					this.#finishPendingRobotCommand(conn, seq, msg);
				}
				return;
			}
			if (msg.t === "nak" || msg.t === "err") {
				this.#finishPendingRobotCommand(conn, seq, msg);
				return;
			}
			if (
				(msg.t === "done" ||
					msg.t === "cancelled" ||
					msg.t === "calibration_status" ||
					msg.t === "balance_status" ||
					msg.t === "motion_speed_status" ||
					msg.t === "robot_settings_status" ||
					msg.t === "storage_status") &&
				pending.acknowledged
			) {
				this.#finishPendingRobotCommand(conn, seq, msg);
			}
		});

		const cleanup = () => {
			if (conn.pingTimer) {
				clearInterval(conn.pingTimer);
				conn.pingTimer = null;
			}
			if (conn.micRecording) {
				clearTimeout(conn.micRecording.flushTimer);
				conn.micRecording = null;
			}
			this.#cancelAllPendingForRobot(conn, "disconnect");
			if (conn.robotId && this.#robots.get(conn.robotId) === conn) {
				this.#robots.delete(conn.robotId);
				this.#recordAudit("robot_disconnected", {
					robot_id: conn.robotId,
					epoch: conn.epoch,
				});
				this.#broadcastAvailability();
				this.#pushEnvironmentObservation();
			}
		};
		server.addEventListener("close", cleanup);
		server.addEventListener("error", cleanup);

		return new Response(null, { status: 101, webSocket: client });
	}

	// =========================================================================
	// WebSocket 2: `/environment` (`wss://body.ainek.io/environment`)
	// =========================================================================

	#isBridgeOpen(): boolean {
		return (
			this.#bridgeWs !== null &&
			this.#bridgeReady &&
			this.#bridgeWs.readyState === WebSocket.READY_STATE_OPEN
		);
	}

	#sendBridgeJson(payload: Record<string, unknown>, target?: WebSocket): boolean {
		const ws = target ?? this.#bridgeWs;
		if (!ws || ws.readyState !== WebSocket.READY_STATE_OPEN) return false;
		try {
			ws.send(JSON.stringify(payload));
			return true;
		} catch {
			if (ws === this.#bridgeWs) {
				this.#bridgeWs = null;
				this.#bridgeReady = false;
			}
			return false;
		}
	}

	async #requestBridgeSettings(
		kind: string,
		values: Record<string, unknown>,
	): Promise<Record<string, unknown>> {
		if (!this.#isBridgeOpen() || !this.#bridgeWs) {
			throw new Error("Ainekio OS Environment Bridge is disconnected");
		}
		const requestId = crypto.randomUUID();
		const promise = new Promise<Record<string, unknown>>((resolve, reject) => {
			const timer = setTimeout(() => {
				this.#settingsRequests.delete(requestId);
				reject(new Error("Ainekio OS settings request timed out"));
			}, 5000);
			this.#settingsRequests.set(requestId, { resolve, reject, timer });
		});
		this.#sendBridgeJson({
			type: kind,
			version: 1,
			requestId,
			...values,
		});
		const res = await promise;
		if (typeof res.error === "string" && res.error) {
			throw new Error(res.error);
		}
		return res;
	}

	#sendAvailabilityTo(ws: WebSocket): void {
		const activeId = this.#selectActiveRobotId();
		this.#sendBridgeJson(
			{
				type: "bridge.availability",
				version: 1,
				sessionId: SESSION_ID,
				gatewayInstance: this.#gatewayInstance,
				connected: activeId !== null,
				...(activeId ? { robotId: activeId } : {}),
			},
			ws,
		);
	}

	#broadcastAvailability(): void {
		for (const ws of this.#watchers) {
			this.#sendAvailabilityTo(ws);
		}
	}

	#buildCameraVisual(
		frame: CachedCameraFrame,
		context?: {
			actionId?: string;
			correlationId?: string;
			audioUtteranceId?: string;
		},
	): Record<string, unknown> {
		const frameId = `ainekio-camera-${this.#gatewayInstance}-${frame.robotId}-${frame.epoch}-${frame.counter}`;
		return {
			id: frameId,
			timestamp: frame.timestampIso,
			mimeType: "image/jpeg",
			dataUrl: `data:image/jpeg;base64,${bytesToBase64(frame.jpeg)}`,
			source: "robot-camera",
			metadata: {
				robotId: frame.robotId,
				gatewayInstance: this.#gatewayInstance,
				epoch: frame.epoch,
				counter: frame.counter,
				bytes: frame.jpeg.byteLength,
				...(context?.actionId ? { actionId: context.actionId } : {}),
				...(context?.correlationId
					? { correlationId: context.correlationId }
					: {}),
				...(context?.audioUtteranceId
					? { audioUtteranceId: context.audioUtteranceId }
					: {}),
			},
		};
	}

	#computeRobotYaw(conn: RobotConnection | undefined): Record<string, unknown> {
		const robotId = conn?.robotId ?? null;
		const imu = isRecord(conn?.status.imu) ? conn.status.imu : null;
		const { measurement, nextState } = computeImuYawMeasurement({
			sessionId: SESSION_ID,
			gatewayInstance: this.#gatewayInstance,
			robotId,
			epoch: conn?.epoch ?? null,
			connectionStale: conn
				? Date.now() - conn.lastSeenAt >= CONTROL_STALE_MS * 3
				: false,
			imu,
			previous: robotId ? this.#yawState.get(robotId) : undefined,
		});
		if (robotId) {
			if (nextState) {
				this.#yawState.set(robotId, nextState);
			} else {
				this.#yawState.delete(robotId);
			}
		}
		return measurement;
	}

	#sendRobotStatusTelemetry(conn: RobotConnection): void {
		if (!this.#isBridgeOpen()) return;
		if (this.#selectActiveRobotId() !== conn.robotId) return;
		const yaw = this.#computeRobotYaw(conn);
		const position = {
			available: false,
			reason: "locomotion_measurement_not_configured",
			robotId: conn.robotId,
			sourceRobotId: conn.robotId,
			epoch: conn.epoch,
			sourceEpoch: conn.epoch,
			sessionId: SESSION_ID,
			gatewayInstance: this.#gatewayInstance,
		};
		this.#sendBridgeJson({
			type: "environment.telemetry",
			version: 1,
			sessionId: SESSION_ID,
			telemetry: {
				kind: "robot.status",
				robot_id: conn.robotId,
				epoch: conn.epoch,
				...conn.status,
				locomotionMeasurement: {
					position,
					yaw,
				},
			},
		});
	}

	#buildEnvironmentObservation(extras?: {
		text?: Array<Record<string, unknown>>;
		visual?: Record<string, unknown>;
		metadata?: Record<string, unknown>;
		feedback?: Array<Record<string, unknown>>;
	}): Record<string, unknown> {
		const robotsRecord = this.#buildRobotsRecord();
		const activeId = this.#selectActiveRobotId();
		const conn = activeId ? this.#robots.get(activeId) : undefined;
		const authenticated = Boolean(conn?.authenticated);
		const supported = conn ? supportedBodyCommands(conn) : [];
		const motionReady =
			authenticated && supported.some((cmd) => cmd !== "stop");
		const gaitCommands = motionReady
			? locomotionCommandsForBody(supported)
			: [];
		const updatesAvailable = Boolean(
			motionReady &&
				conn &&
				(conn.model === "v1-8servo" ||
					conn.model === "v2-12servo" ||
					conn.model === "v3-12servo") &&
				conn.capabilities?.motion === true &&
				conn.features.includes("locomotion_v1") &&
				conn.features.includes("command_deadline_v1"),
		);
		const cameraReady = Boolean(
			authenticated && conn && conn.status.camera_ready === true,
		);
		const speakerReady = Boolean(
			this.#speechTarget === "computer" ||
				(authenticated &&
					(!conn?.capabilities || conn.capabilities.speaker === true)),
		);
		const isP4Display = Boolean(
			conn &&
				(conn.model === "v2-12servo" ||
					conn.model === "v3-12servo" ||
					conn.features.includes("face_feedback_v1")) &&
				conn.capabilities?.display === true,
		);
		const expressions = isP4Display ? FACE_EXPRESSION_CATALOG : [];
		const expressionFeedback = Boolean(
			expressions.length > 0 &&
				conn &&
				conn.features.includes("face_feedback_v1"),
		);

		const actions: string[] = ["sendText"];
		if (expressionFeedback) {
			actions.push("faceExpression");
		}
		if (motionReady) {
			actions.push("requestMotion", "stop");
		}
		if (gaitCommands.length > 0) {
			actions.push("move");
		}
		if (cameraReady) {
			actions.push("captureImage");
		}

		const controls: string[] = [];
		if (updatesAvailable && conn) {
			controls.push("speed", "stride", "rate");
			if (conn.features.includes("walk_steering_v1")) {
				controls.push("forward", "turn");
				if (conn.features.includes("walk_lateral_v1")) {
					controls.push("lateral");
				}
			}
		}

		const isV2 = Boolean(
			conn && (conn.model === "v2-12servo" || conn.model === "v3-12servo"),
		);
		const freestyleSupported = Boolean(
			conn &&
				conn.features.includes(isV2 ? "motion_targets_v1" : "motion_plan_v1"),
		);
		const yaw = this.#computeRobotYaw(conn);
		const position = {
			available: false,
			reason: "locomotion_measurement_not_configured",
			robotId: activeId,
			sourceRobotId: activeId,
			epoch: conn?.epoch ?? null,
			sourceEpoch: conn?.epoch ?? null,
			sessionId: SESSION_ID,
			gatewayInstance: this.#gatewayInstance,
		};

		return {
			id: crypto.randomUUID(),
			environmentId: ENVIRONMENT_ID,
			adapter: ADAPTER_ID,
			sessionId: SESSION_ID,
			timestamp: new Date().toISOString(),
			capabilities: {
				actions,
				expressionLibrary: expressions,
				expressionFeedback,
				locomotion: {
					commands: gaitCommands,
					lateral: Boolean(
						conn &&
							conn.features.includes("locomotion_v1") &&
							conn.features.includes("walk_steering_v1") &&
							conn.features.includes("walk_lateral_v1"),
					),
					goalKinds:
						gaitCommands.length > 0
							? ["distance", "relativeTurn", "approach", "follow", "visual"]
							: [],
				},
				text: true,
				movement: motionReady,
				visual: cameraReady,
				map: false,
			},
			state: {
				transport: "protocol-v1",
				safety: "body-owned",
				adapterConnected: true,
				body: {
					authenticated,
					robotId: activeId,
					heartbeatAgeMs: conn ? Math.max(0, Date.now() - conn.lastSeenAt) : null,
					motionAvailable: motionReady,
					cameraReady,
					microphoneReady: conn?.capabilities
						? (conn.capabilities.microphone ?? null)
						: null,
					speakerReady,
					speechPlaybackTarget: this.#speechTarget,
					motionSystem: "freestyle",
				},
				gateway: {
					profile: "home",
					instance_id: this.#gatewayInstance,
					robots: robotsRecord,
					...(isV2 ? { joint_contract: V2_JOINT_CONTRACT } : {}),
				},
				recognition: null,
				freestyleMovement: {
					...(isV2
						? {
								jointMap: V2_JOINT_CONTRACT,
								feature: "motion_targets_v1",
								frameRate: "speedDegS",
								completion: "measured_target_arrival",
							}
						: {}),
					supported: freestyleSupported,
					enabled: false,
					available: false,
				},
				activeMovementUpdates: {
					version: 1,
					available: updatesAvailable,
					gatewayInstance: this.#gatewayInstance,
					maxValidityMs: MAX_WALK_UPDATE_VALIDITY_MS,
					controls,
					robotId: activeId,
					epoch: conn?.epoch ?? null,
					maxInFlight: 1,
				},
				locomotionMeasurement: {
					position,
					yaw,
				},
				...(this.#lastAudioResult
					? { lastAudioResult: { ...this.#lastAudioResult } }
					: {}),
			},
			...(extras?.text ? { text: extras.text } : {}),
			...(extras?.visual ? { visual: extras.visual } : {}),
			...(extras?.metadata ? { metadata: extras.metadata } : {}),
			...(extras?.feedback ? { feedback: extras.feedback } : {}),
		};
	}

	#pushEnvironmentObservation(extras?: {
		text?: Array<Record<string, unknown>>;
		visual?: Record<string, unknown>;
		metadata?: Record<string, unknown>;
		feedback?: Array<Record<string, unknown>>;
	}): string | null {
		if (!this.#isBridgeOpen()) return null;
		const observation = this.#buildEnvironmentObservation(extras);
		const sent = this.#sendBridgeJson({
			type: "environment.observation",
			version: 1,
			sessionId: SESSION_ID,
			observation,
		});
		return sent && typeof observation.id === "string" ? observation.id : null;
	}

	#makeFeedback(
		actionId: string | null,
		status: string,
		message: string,
		data?: {
			command?: string | null;
			sequence?: number | null;
			robotId?: string | null;
			epoch?: number | null;
			extra?: Record<string, unknown>;
		},
	): Record<string, unknown> {
		return {
			id: `ainekio-result-${actionId ?? Date.now()}-${status}-${crypto.randomUUID().slice(0, 8)}`,
			timestamp: new Date().toISOString(),
			type: status,
			message,
			actionId,
			data: {
				command: data?.command ?? null,
				sequence: data?.sequence ?? null,
				robotId: data?.robotId ?? null,
				epoch: data?.epoch ?? null,
				...(data?.extra ?? {}),
			},
		};
	}

	#sendFeedback(feedback: Record<string, unknown>): void {
		this.#sendBridgeJson({
			type: "environment.feedback",
			version: 1,
			sessionId: SESSION_ID,
			feedback,
		});
	}

	#terminalToFeedback(
		actionId: string,
		terminal: Record<string, unknown>,
		meta: {
			command: string;
			sequence: number;
			robotId: string;
			epoch: number;
			interpretationBody?: readonly unknown[];
		},
	): Record<string, unknown> {
		const t = String(terminal.t ?? "");
		let status =
			t === "ack" || t === "done"
				? "completed"
				: t === "cancelled"
					? "cancelled"
					: "rejected";
		if (terminal.execution_error) {
			status = "failed";
		}
		if (
			terminal.seq !== meta.sequence ||
			terminal.outcome_unknown === true ||
			terminal.code === "disconnect" ||
			terminal.code === "superseded"
		) {
			status = "outcome_unknown";
		}
		const msg = String(
			terminal.execution_error ?? terminal.msg ?? terminal.code ?? t,
		);
		const extra: Record<string, unknown> = {};
		if (meta.interpretationBody) {
			extra.interpretationBody = meta.interpretationBody;
		}
		if ("code" in terminal) extra.code = terminal.code;
		if ("position_verified" in terminal) {
			extra.position_verified = terminal.position_verified;
		}
		if ("target_adjusted_joints" in terminal) {
			extra.target_adjusted_joints = terminal.target_adjusted_joints;
		}
		return this.#makeFeedback(actionId, status, msg, {
			command: meta.command,
			sequence: meta.sequence,
			robotId: meta.robotId,
			epoch: meta.epoch,
			extra,
		});
	}

	#validateAndAdvanceBodyLease(action: Record<string, unknown>): string | null {
		const lease = action.bodyLease;
		if (
			!isRecord(lease) ||
			typeof lease.bodyId !== "string" ||
			typeof lease.executionId !== "string" ||
			typeof lease.generation !== "number" ||
			!Number.isInteger(lease.generation) ||
			lease.generation < 1
		) {
			return "physical action requires a Coordinator body lease";
		}
		const ownerKey =
			action.type === "faceExpression"
				? `${lease.bodyId}:display`
				: lease.bodyId;
		const current = this.#bodyOwnerLeases.get(ownerKey);
		if (
			current &&
			(lease.generation < current.generation ||
				(lease.generation === current.generation &&
					lease.executionId !== current.executionId))
		) {
			return "stale body ownership";
		}
		this.#bodyOwnerLeases.set(ownerKey, {
			generation: lease.generation,
			executionId: lease.executionId,
		});
		return null;
	}

	async #executeEnvironmentAction(
		action: Record<string, unknown>,
		receivedAtMs: number,
	): Promise<void> {
		const actionId = typeof action.id === "string" ? action.id : "";
		if (!actionId) return;

		const leaseError = this.#validateAndAdvanceBodyLease(action);
		if (leaseError) {
			this.#sendFeedback(this.#makeFeedback(actionId, "rejected", leaseError));
			return;
		}

		const activeId = this.#selectActiveRobotId();
		const conn = activeId ? this.#robots.get(activeId) : undefined;
		let translated = translateEnvironmentAction(action, conn?.model ?? null);
		if (!translated) {
			this.#sendFeedback(
				this.#makeFeedback(
					actionId,
					"rejected",
					`unsupported_action:${String(action.type ?? "")}`,
				),
			);
			return;
		}

		if (
			translated.kind === "intent" &&
			translated.name === "walk" &&
			String(action.type ?? "")
				.trim()
				.toLowerCase() === "move"
		) {
			if (!validLocomotionGoal(action.locomotionGoal)) {
				this.#sendFeedback(
					this.#makeFeedback(actionId, "rejected", "locomotion_goal_required"),
				);
				return;
			}
			if (
				"units" in action ||
				"amount" in action ||
				(action.durationMs !== undefined && action.durationMs !== 0) ||
				(action.continuous !== undefined && action.continuous !== true)
			) {
				this.#sendFeedback(
					this.#makeFeedback(
						actionId,
						"rejected",
						"locomotion_goal_conflicts_with_finite_controls",
					),
				);
				return;
			}
			translated = translateEnvironmentAction(
				{ ...action, continuous: true },
				conn?.model ?? null,
			);
			if (!translated) return;
		}

		// Admit and send `accepted` immediately so Coordinator receives fast confirmation
		const accepted = this.#makeFeedback(actionId, "accepted", "accepted", {
			command: String(action.type ?? "environment.action"),
		});
		this.#sendFeedback(accepted);

		if (translated.kind === "text") {
			const textVal = String(translated.params.text ?? "");
			this.#emitAssistantText(
				{
					id: `action:${actionId}`,
					text: textVal,
					source: "environment-bridge",
				},
				conn,
			);
			const doneFb = this.#makeFeedback(actionId, "completed", "text_received", {
				command: "sendText",
			});
			this.#sendFeedback(doneFb);
			this.#pushEnvironmentObservation({ feedback: [doneFb] });
			return;
		}

		if (!conn || !conn.authenticated || !activeId) {
			const rej = this.#makeFeedback(
				actionId,
				"rejected",
				"requested robot is not connected",
				{ command: translated.name ?? translated.kind },
			);
			this.#sendFeedback(rej);
			this.#pushEnvironmentObservation({ feedback: [rej] });
			return;
		}

		if (translated.kind === "snapshot" && conn.status.camera_ready !== true) {
			const rej = this.#makeFeedback(
				actionId,
				"rejected",
				"camera is not ready",
				{ command: "captureImage", robotId: activeId, epoch: conn.epoch },
			);
			this.#sendFeedback(rej);
			this.#pushEnvironmentObservation({ feedback: [rej] });
			return;
		}

		// Check interpretationBody fence if supplied
		const metadata = isRecord(action.metadata) ? action.metadata : undefined;
		if (
			metadata &&
			Array.isArray(metadata.interpretationBody) &&
			translated.kind !== "snapshot" &&
			translated.name !== "face"
		) {
			const expected = [
				SESSION_ID,
				this.#gatewayInstance,
				activeId,
				conn.epoch,
				conn.bodyCommandSequence,
			];
			const matches =
				metadata.interpretationBody.length === expected.length &&
				metadata.interpretationBody.every((v, idx) => v === expected[idx]);
			if (!matches) {
				const rej = this.#makeFeedback(
					actionId,
					"rejected",
					"instruction interpretation belongs to an ended body owner or session",
					{
						command: translated.name ?? translated.kind,
						robotId: activeId,
						epoch: conn.epoch,
					},
				);
				this.#sendFeedback(rej);
				this.#pushEnvironmentObservation({ feedback: [rej] });
				return;
			}
		}

		let wireCmd: Record<string, unknown>;
		let commandLabel = translated.name ?? translated.kind;
		let recordKind: ActiveActionRecord["kind"] = "intent";

		if (translated.kind === "request_motion") {
			const desc = String(translated.params.description ?? "");
			const direct = matchDirectPostureOrEmote(
				desc,
				supportedBodyCommands(conn),
			);
			if (!direct) {
				const rej = this.#makeFeedback(
					actionId,
					"rejected",
					"freestyle_motion_unavailable",
					{
						command: "requestMotion",
						robotId: activeId,
						epoch: conn.epoch,
					},
				);
				this.#sendFeedback(rej);
				this.#pushEnvironmentObservation({ feedback: [rej] });
				return;
			}
			wireCmd = { t: "intent", name: direct.name, ...direct.params };
			commandLabel = "requestMotion";
			recordKind = "intent";
		} else if (translated.kind === "stop") {
			wireCmd = {
				t: "stop",
				...(translated.params.detach === true ? { detach: true } : {}),
			};
			recordKind = "stop";
			this.#sendBridgeJson({
				type: "environment.telemetry",
				version: 1,
				sessionId: SESSION_ID,
				telemetry: {
					kind: "movement.stop",
					actionId,
					status: "requested",
					...(translated.params.detach === true ? { detach: true } : {}),
				},
			});
		} else if (translated.kind === "snapshot") {
			wireCmd = { t: "snap" };
			recordKind = "snapshot";
		} else {
			wireCmd = {
				t: "intent",
				name: translated.name,
				...translated.params,
			};
			recordKind = "intent";
		}

		let snapWaitPromise: Promise<CachedCameraFrame | null> | null = null;
		if (recordKind === "snapshot") {
			snapWaitPromise = new Promise<CachedCameraFrame | null>((resolve) => {
				const timer = setTimeout(() => resolve(null), 4000);
				const list = this.#pendingSnapWaiters.get(activeId) ?? [];
				list.push((frame) => {
					clearTimeout(timer);
					resolve(frame);
				});
				this.#pendingSnapWaiters.set(activeId, list);
			});
		}

		let dispatched: DispatchedRobotCommand;
		try {
			dispatched = this.#dispatchRobotCommand(conn, wireCmd, {
				receivedAtMs,
				source: "coordinator",
			});
		} catch (err) {
			const rej = this.#makeFeedback(
				actionId,
				"rejected",
				err instanceof Error ? err.message : "dispatch_failed",
				{
					command: commandLabel,
					robotId: activeId,
					epoch: conn.epoch,
				},
			);
			this.#sendFeedback(rej);
			this.#pushEnvironmentObservation({ feedback: [rej] });
			return;
		}

		const isBodyCommand =
			recordKind === "stop" ||
			(recordKind === "intent" &&
				translated.name !== "face" &&
				translated.name !== "say");
		const sessionIdStr =
			typeof action.sessionId === "string" && action.sessionId
				? action.sessionId
				: SESSION_ID;
		const interpretationBody = isBodyCommand
			? ([
					sessionIdStr,
					this.#gatewayInstance,
					activeId,
					conn.epoch,
					dispatched.seq,
				] as const)
			: undefined;

		const record: ActiveActionRecord = {
			actionId,
			kind: recordKind,
			commandName: commandLabel,
			robotId: activeId,
			epoch: conn.epoch,
			seq: dispatched.seq,
			bodyLease: action.bodyLease,
			sessionId: sessionIdStr,
			...(interpretationBody ? { interpretationBody } : {}),
			walkRevision: 0,
			walkUpdateSeq: null,
			walkUpdateInFlight: false,
			terminalFeedback: null,
		};
		this.#activeActions.set(actionId, record);

		const terminal = await dispatched.terminalPromise;
		if (record.terminalFeedback) {
			// Cancellation already emitted the committed terminal feedback
			return;
		}
		const feedback = this.#terminalToFeedback(actionId, terminal, {
			command: commandLabel,
			sequence: dispatched.seq,
			robotId: activeId,
			epoch: conn.epoch,
			...(interpretationBody ? { interpretationBody } : {}),
		});
		record.terminalFeedback = feedback;

		let visual: Record<string, unknown> | undefined;
		if (snapWaitPromise && feedback.type === "completed") {
			const frame =
				(await snapWaitPromise) ?? this.#cameraCache.get(activeId) ?? null;
			if (frame && frame.epoch === conn.epoch) {
				const correlationId =
					typeof metadata?.correlationId === "string"
						? metadata.correlationId
						: undefined;
				const audioUtteranceId =
					typeof metadata?.audioUtteranceId === "string"
						? metadata.audioUtteranceId
						: undefined;
				visual = this.#buildCameraVisual(frame, {
					actionId,
					...(correlationId ? { correlationId } : {}),
					...(audioUtteranceId ? { audioUtteranceId } : {}),
				});
			}
		}

		this.#sendFeedback(feedback);
		const obsMeta: Record<string, unknown> = { actionId };
		if (typeof metadata?.correlationId === "string") {
			obsMeta.correlationId = metadata.correlationId;
		}
		if (typeof metadata?.audioUtteranceId === "string") {
			obsMeta.audioUtteranceId = metadata.audioUtteranceId;
		}
		this.#pushEnvironmentObservation({
			...(visual ? { visual, metadata: obsMeta } : {}),
			feedback: [feedback],
		});

		if (this.#activeActions.size > 128) {
			const oldest = this.#activeActions.keys().next().value;
			if (typeof oldest === "string") this.#activeActions.delete(oldest);
		}
	}

	async #handleWalkUpdate(
		request: Record<string, unknown>,
		receivedAtMs: number,
		ws: WebSocket,
	): Promise<void> {
		const actionId =
			typeof request.actionId === "string" && request.actionId.length <= 256
				? request.actionId
				: null;
		const revision =
			typeof request.revision === "number" &&
			Number.isInteger(request.revision) &&
			request.revision >= 1 &&
			request.revision <= MAX_SEQUENCE
				? request.revision
				: null;

		const sendResult = (
			status: "acknowledged" | "rejected" | "outcome_unknown",
			message: string,
			sequence: number | null = null,
		) => {
			if (this.#bridgeWs !== ws) return;
			this.#sendBridgeJson(
				{
					type: "environment.action.update.result",
					version: 1,
					sessionId: SESSION_ID,
					actionId,
					revision,
					status,
					message,
					sequence,
					timestamp: new Date().toISOString(),
				},
				ws,
			);
		};

		if (request.version !== 1 || request.sessionId !== SESSION_ID) {
			sendResult("rejected", "walk update session/version mismatch");
			return;
		}
		const validityMs = request.validForMs;
		if (
			!actionId ||
			!revision ||
			typeof validityMs !== "number" ||
			!Number.isInteger(validityMs) ||
			validityMs < 1 ||
			validityMs > MAX_WALK_UPDATE_VALIDITY_MS
		) {
			sendResult("rejected", "invalid walk update identity or validity");
			return;
		}
		const controls = request.controls;
		if (!isRecord(controls) || !validateWalkControls(controls)) {
			sendResult("rejected", "invalid walk update controls");
			return;
		}
		const hasSpeed = "speed" in controls;
		const hasStrideRate = "stride" in controls && "rate" in controls;
		const extraKeys = Object.keys(controls).filter(
			(k) =>
				k !== "forward" &&
				k !== "turn" &&
				k !== "lateral" &&
				k !== "speed" &&
				k !== "stride" &&
				k !== "rate",
		);
		if (extraKeys.length > 0 || (hasSpeed === hasStrideRate)) {
			sendResult(
				"rejected",
				"walk update controls require speed OR stride and rate",
			);
			return;
		}

		const record = this.#activeActions.get(actionId);
		if (!record || record.terminalFeedback !== null) {
			sendResult("rejected", "walk action is not active");
			return;
		}
		if (record.walkUpdateInFlight) {
			sendResult("rejected", "a walk update is already in flight");
			return;
		}
		if (
			JSON.stringify(record.bodyLease) !== JSON.stringify(request.bodyLease)
		) {
			sendResult("rejected", "walk update identifies a different body owner");
			return;
		}
		if (
			request.gatewayInstance !== this.#gatewayInstance ||
			request.robotId !== record.robotId ||
			request.epoch !== record.epoch
		) {
			sendResult("rejected", "walk update belongs to an ended control session");
			return;
		}
		if (revision <= record.walkRevision) {
			sendResult("rejected", "walk update revision was already consumed");
			return;
		}
		const activeId = this.#selectActiveRobotId();
		const conn = activeId ? this.#robots.get(activeId) : undefined;
		if (
			!conn ||
			!conn.authenticated ||
			activeId !== record.robotId ||
			conn.epoch !== record.epoch ||
			conn.activeWalk?.seq !== record.seq ||
			conn.activeWalk.steps !== 0 ||
			conn.bodyCommandSequence !== record.seq
		) {
			sendResult("rejected", "update does not identify this action's ongoing walk");
			return;
		}

		const params: Record<string, unknown> = {
			t: "intent",
			name: "walk",
			dir: conn.activeWalk.dir,
			steps: 0,
			update: record.seq,
			gait: conn.activeWalk.gait,
			...controls,
		};

		record.walkUpdateInFlight = true;
		let seq: number | null = null;
		let dispatched = false;
		try {
			const res = this.#dispatchRobotCommand(conn, params, {
				receivedAtMs,
				validityMs,
				source: "coordinator",
				isWalkUpdate: true,
			});
			dispatched = true;
			seq = res.seq;
			record.walkRevision = revision;
			record.walkUpdateSeq = seq;

			const ack = await Promise.race([
				res.ackPromise,
				new Promise<null>((resolve) => setTimeout(() => resolve(null), 2000)),
			]);
			if (!ack) {
				sendResult(
					"outcome_unknown",
					"walk update acknowledgement timed out",
					seq,
				);
				return;
			}
			const status = ack.t === "ack" ? "acknowledged" : "rejected";
			sendResult(status, String(ack.code ?? ack.t ?? status), seq);
		} catch (err) {
			sendResult(
				dispatched ? "outcome_unknown" : "rejected",
				err instanceof Error ? err.message : "walk update failed",
				seq,
			);
		} finally {
			record.walkUpdateInFlight = false;
		}
	}

	async #handleCancelAction(request: Record<string, unknown>): Promise<void> {
		const actionId =
			typeof request.actionId === "string" ? request.actionId : "";
		if (!actionId || typeof request.cancellationId !== "string") return;
		const reason =
			typeof request.reason === "string" && request.reason
				? request.reason
				: "cancelled by Coordinator";
		const record = this.#activeActions.get(actionId);
		if (!record) {
			const fb = this.#makeFeedback(actionId, "cancelled", reason);
			this.#sendFeedback(fb);
			this.#pushEnvironmentObservation({ feedback: [fb] });
			return;
		}
		if (
			record.terminalFeedback &&
			record.terminalFeedback.type !== "outcome_unknown"
		) {
			this.#sendFeedback(record.terminalFeedback);
			this.#pushEnvironmentObservation({ feedback: [record.terminalFeedback] });
			return;
		}

		const conn = this.#robots.get(record.robotId);
		if (!conn || !conn.authenticated || conn.epoch !== record.epoch) {
			const fb = this.#makeFeedback(
				actionId,
				"outcome_unknown",
				"Cancellation belongs to an ended body session; outcome unknown",
				{
					command: record.commandName,
					sequence: record.seq,
					robotId: record.robotId,
					epoch: record.epoch,
					extra: { executionEnded: true },
				},
			);
			record.terminalFeedback = fb;
			this.#sendFeedback(fb);
			this.#pushEnvironmentObservation({ feedback: [fb] });
			return;
		}

		try {
			if (record.kind === "speech") {
				if (conn.speechCancel) {
					conn.speechCancel();
					conn.speechCancel = null;
				}
				this.#dispatchRobotCommand(
					conn,
					{ t: "tts", op: "cancel" },
					{ source: "coordinator" },
				);
				this.#finishPendingRobotCommand(conn, record.seq, {
					t: "cancelled",
					seq: record.seq,
					code: "cancelled",
				});
			} else if (
				record.kind !== "snapshot" &&
				record.commandName !== "face" &&
				conn.bodyCommandSequence === record.seq
			) {
				const stopDisp = this.#dispatchRobotCommand(
					conn,
					{ t: "stop" },
					{ source: "coordinator" },
				);
				const cancellationBody = [
					record.sessionId,
					this.#gatewayInstance,
					record.robotId,
					record.epoch,
					stopDisp.seq,
				];
				const fb = this.#makeFeedback(actionId, "cancelled", reason, {
					command: record.commandName,
					sequence: record.seq,
					robotId: record.robotId,
					epoch: record.epoch,
					extra: {
						cancellationBody,
						interpretationBody: cancellationBody,
					},
				});
				record.terminalFeedback = fb;
				this.#finishPendingRobotCommand(conn, record.seq, {
					t: "cancelled",
					seq: record.seq,
					code: "cancelled",
				});
				this.#sendFeedback(fb);
				this.#pushEnvironmentObservation({ feedback: [fb] });
				return;
			}
		} catch {
			// Fall through
		}

		const fb = this.#makeFeedback(actionId, "cancelled", reason, {
			command: record.commandName,
			sequence: record.seq,
			robotId: record.robotId,
			epoch: record.epoch,
		});
		record.terminalFeedback = fb;
		this.#sendFeedback(fb);
		this.#pushEnvironmentObservation({ feedback: [fb] });
	}

	async #executeRobotSpeech(speech: ParsedRobotSpeechMessage): Promise<void> {
		const accepted = this.#makeFeedback(
			speech.actionId,
			"accepted",
			"accepted",
			{ command: "speak" },
		);
		this.#sendFeedback(accepted);

		const activeId = this.#selectActiveRobotId();
		const conn = activeId ? this.#robots.get(activeId) : undefined;

		if (speech.text) {
			this.#emitAssistantText(
				{
					id: `speech:${speech.actionId}`,
					text: speech.text,
					source: "speech",
				},
				conn,
			);
		}

		if (!conn || !conn.authenticated || !activeId) {
			const rej = this.#makeFeedback(
				speech.actionId,
				"rejected",
				"requested robot is not connected",
				{ command: "speak" },
			);
			this.#sendFeedback(rej);
			this.#pushEnvironmentObservation({ feedback: [rej] });
			return;
		}

		// Interrupt any previous ongoing speech stream cleanly
		if (conn.speechCancel) {
			conn.speechCancel();
			conn.speechCancel = null;
		}

		let cancelled = false;
		let startDisp: DispatchedRobotCommand;
		try {
			startDisp = this.#dispatchRobotCommand(
				conn,
				{ t: "tts", op: "start" },
				{ source: "coordinator" },
			);
		} catch (err) {
			const rej = this.#makeFeedback(
				speech.actionId,
				"rejected",
				err instanceof Error ? err.message : "tts start failed",
				{ command: "speak", robotId: activeId, epoch: conn.epoch },
			);
			this.#sendFeedback(rej);
			this.#pushEnvironmentObservation({ feedback: [rej] });
			return;
		}

		const cancelThis = () => {
			cancelled = true;
			this.#finishPendingRobotCommand(conn, startDisp.seq, {
				t: "cancelled",
				seq: startDisp.seq,
				code: "superseded",
			});
		};
		conn.speechCancel = cancelThis;

		conn.activeSpeechSeq = startDisp.seq;
		const record: ActiveActionRecord = {
			actionId: speech.actionId,
			kind: "speech",
			commandName: "speak",
			robotId: activeId,
			epoch: conn.epoch,
			seq: startDisp.seq,
			bodyLease: null,
			sessionId: speech.sessionId,
			walkRevision: 0,
			walkUpdateSeq: null,
			walkUpdateInFlight: false,
			terminalFeedback: null,
		};
		this.#activeActions.set(speech.actionId, record);

		const ack = await Promise.race([
			startDisp.ackPromise,
			new Promise<null>((resolve) => setTimeout(() => resolve(null), 2000)),
		]);
		if (!ack || ack.t !== "ack") {
			try {
				this.#dispatchRobotCommand(conn, { t: "tts", op: "cancel" });
			} catch {
				// Ignore
			}
			if (!record.terminalFeedback) {
				const fb = this.#makeFeedback(
					speech.actionId,
					"outcome_unknown",
					"robot did not acknowledge TTS start",
					{
						command: "speak",
						sequence: startDisp.seq,
						robotId: activeId,
						epoch: conn.epoch,
					},
				);
				record.terminalFeedback = fb;
				this.#sendFeedback(fb);
				this.#pushEnvironmentObservation({ feedback: [fb] });
			}
			return;
		}

		let counter = 0;
		let streamEndedCleanly = false;
		const startedAt = Date.now();
		const leadMs = (SPEAKER_PREBUFFER_FRAMES - 1) * PCM_FRAME_MS;
		try {
			for (
				let offset = 0;
				offset < speech.pcm.byteLength;
				offset += PCM_FRAME_BYTES
			) {
				if (
					cancelled ||
					!conn.authenticated ||
					conn.ws.readyState !== WebSocket.READY_STATE_OPEN
				) {
					break;
				}
				const targetTime = startedAt + counter * PCM_FRAME_MS - leadMs;
				const waitMs = targetTime - Date.now();
				if (waitMs > 2) {
					await new Promise((r) => setTimeout(r, waitMs));
				}
				if (
					cancelled ||
					!conn.authenticated ||
					conn.ws.readyState !== WebSocket.READY_STATE_OPEN
				) {
					break;
				}
				const frameBytes = speech.pcm.subarray(offset, offset + PCM_FRAME_BYTES);
				conn.ws.send(
					encodeRobotBinaryFrame(
						PROTOCOL_BIN_SPEAKER_PCM,
						counter,
						frameBytes,
					),
				);
				counter = (counter + 1) >>> 0;
			}

			if (
				!cancelled &&
				conn.authenticated &&
				conn.ws.readyState === WebSocket.READY_STATE_OPEN
			) {
				this.#dispatchRobotCommand(
					conn,
					{ t: "tts", op: "end" },
					{ source: "coordinator" },
				);
				streamEndedCleanly = true;
			}
		} catch {
			// Stream interrupted
		} finally {
			if (conn.speechCancel === cancelThis) {
				conn.speechCancel = null;
			}
			conn.pending.delete(startDisp.seq);
			if (conn.activeSpeechSeq === startDisp.seq) {
				conn.activeSpeechSeq = null;
			}
		}

		if (record.terminalFeedback) return;

		let fb: Record<string, unknown>;
		if (cancelled) {
			fb = this.#makeFeedback(
				speech.actionId,
				"cancelled",
				"superseded",
				{
					command: "speak",
					sequence: startDisp.seq,
					robotId: activeId,
					epoch: conn.epoch,
				},
			);
		} else if (streamEndedCleanly) {
			fb = this.#makeFeedback(
				speech.actionId,
				"completed",
				"speech_played",
				{
					command: "speak",
					sequence: startDisp.seq,
					robotId: activeId,
					epoch: conn.epoch,
				},
			);
		} else {
			fb = this.#makeFeedback(
				speech.actionId,
				"outcome_unknown",
				"speaker body connection ended during speech stream",
				{
					command: "speak",
					sequence: startDisp.seq,
					robotId: activeId,
					epoch: conn.epoch,
					extra: { executionEnded: true },
				},
			);
		}
		record.terminalFeedback = fb;
		this.#sendFeedback(fb);
		this.#pushEnvironmentObservation({ feedback: [fb] });
	}

	#handleVisualRead(message: Record<string, unknown>, ws: WebSocket): void {
		const response: Record<string, unknown> = {
			type: "environment.visual.result",
			version: 1,
			requestId: message.requestId,
			sessionId: SESSION_ID,
		};
		if (message.version !== 1 || message.sessionId !== SESSION_ID) {
			response.error = "Camera read does not match this bridge session";
			this.#sendBridgeJson(response, ws);
			return;
		}

		const activeId = this.#selectActiveRobotId();
		const conn = activeId ? this.#robots.get(activeId) : undefined;
		const cached = activeId ? this.#cameraCache.get(activeId) : undefined;
		const validCached =
			cached && conn && cached.epoch === conn.epoch ? cached : undefined;
		const op = message.operation;

		if (op !== undefined && op !== null) {
			if (op === "depthDemand") {
				const obs = this.#buildEnvironmentObservation();
				const state = obs.state as Record<string, unknown>;
				response.vision = {
					operation: "depthDemand",
					consumerId: message.consumerId,
					enabled: Boolean(message.enabled),
					locomotionMeasurement: state.locomotionMeasurement,
				};
			} else if (op === "groundRange") {
				response.vision = {
					locomotionMeasurement: {
						target: {
							available: false,
							reason: "ground_range_unavailable",
							robotId: activeId,
							sessionId: SESSION_ID,
							epoch: conn?.epoch ?? null,
							gatewayInstance: this.#gatewayInstance,
						},
					},
				};
			} else if (op === "pointRanges") {
				const pts = Array.isArray(message.points) ? message.points : [];
				const frameId = validCached
					? `ainekio-camera-${this.#gatewayInstance}-${validCached.robotId}-${validCached.epoch}-${validCached.counter}`
					: null;
				response.vision = {
					operation: "pointRanges",
					frameId,
					points: pts.map((entry) => {
						const rec = isRecord(entry) ? entry : {};
						const pt = Array.isArray(rec.point) ? rec.point : [0, 0];
						return {
							label: String(rec.label ?? "point"),
							point: [Math.round(Number(pt[0] ?? 0)), Math.round(Number(pt[1] ?? 0))],
							available: false,
							reason: "ground_range_unavailable",
						};
					}),
				};
			} else if (op === "markInspected") {
				response.vision = {
					operation: "markInspected",
					markedTrackIds: Array.isArray(message.trackIds)
						? message.trackIds
						: [],
				};
			} else if (op === "markObstructed") {
				response.vision = {
					operation: "markObstructed",
					recorded: true,
				};
			} else if (op === "freshPerception") {
				if (message.includeAnyVisual === true && validCached) {
					const visual = this.#buildCameraVisual(validCached);
					response.vision = {
						operation: "freshPerception",
						frameId: visual.id,
						perception: null,
					};
					response.visual = visual;
				} else {
					response.vision = {
						operation: "freshPerception",
						frameId: null,
						perception: null,
					};
				}
			} else {
				response.vision = {
					operation: String(op),
					available: false,
				};
			}
			this.#sendBridgeJson(response, ws);
			return;
		}

		const requestedFrameId =
			typeof message.frameId === "string" && message.frameId.trim()
				? message.frameId.trim()
				: null;
		if (validCached) {
			const visual = this.#buildCameraVisual(validCached);
			response.visual =
				!requestedFrameId || visual.id === requestedFrameId ? visual : null;
		} else {
			response.visual = null;
		}
		this.#sendBridgeJson(response, ws);
	}

	#handleEnvironmentUpgrade(_request: Request): Response {
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		let mode: "unauthenticated" | "watch" | "control" = "unauthenticated";

		server.addEventListener("message", (event) => {
			if (typeof event.data !== "string") {
				if (mode !== "control") {
					server.close(1002, "unexpected binary before bridge.connect");
					return;
				}
				const bytes =
					event.data instanceof ArrayBuffer
						? new Uint8Array(event.data)
						: new Uint8Array(
								event.data.buffer,
								event.data.byteOffset,
								event.data.byteLength,
							);
				let speech: ParsedRobotSpeechMessage;
				try {
					speech = parseRobotSpeechPacket(bytes, SESSION_ID);
				} catch {
					server.close(1002, "malformed environment speech frame");
					return;
				}
				void this.#executeRobotSpeech(speech);
				return;
			}

			let msg: Record<string, unknown>;
			try {
				msg = JSON.parse(event.data) as Record<string, unknown>;
			} catch {
				server.close(1002, "malformed json");
				return;
			}

			if (mode === "unauthenticated") {
				const expected = (this.#env.ENVIRONMENT_ADAPTER_TOKEN ?? "").trim();
				const supplied = typeof msg.token === "string" ? msg.token : "";
				if (!expected || !constantTimeEqualStrings(supplied, expected)) {
					server.close(4001, "authentication failed");
					return;
				}
				if (msg.type === "bridge.watch" && msg.version === 1) {
					mode = "watch";
					this.#watchers.add(server);
					this.#sendAvailabilityTo(server);
					return;
				}
				if (msg.type === "bridge.connect" && msg.version === 1) {
					mode = "control";
					if (this.#bridgeWs && this.#bridgeWs !== server) {
						try {
							this.#bridgeWs.close(4000, "replaced by newer bridge connection");
						} catch {
							// Ignore
						}
					}
					this.#bridgeWs = server;
					this.#bridgeReady = true;
					this.#recordAudit("environment_bridge_connected");
					const observation = this.#buildEnvironmentObservation();
					this.#sendBridgeJson(
						{
							type: "bridge.ready",
							version: 1,
							sessionId: SESSION_ID,
							observation,
						},
						server,
					);
					return;
				}
				server.close(1002, "expected bridge.watch or bridge.connect");
				return;
			}

			if (mode !== "control") {
				return;
			}

			const receivedAtMs = Date.now();
			const msgType = msg.type;

			if (msgType === "environment.action" && isRecord(msg.action)) {
				void this.#executeEnvironmentAction(msg.action, receivedAtMs);
				return;
			}
			if (msgType === "environment.action.update") {
				void this.#handleWalkUpdate(msg, receivedAtMs, server);
				return;
			}
			if (msgType === "environment.cancel") {
				void this.#handleCancelAction(msg);
				return;
			}
			if (msgType === "environment.visual.read") {
				this.#handleVisualRead(msg, server);
				return;
			}
			if (msgType === "behavior.settings.result") {
				const reqId =
					typeof msg.requestId === "string" ? msg.requestId : "";
				const pending = this.#settingsRequests.get(reqId);
				if (pending) {
					clearTimeout(pending.timer);
					this.#settingsRequests.delete(reqId);
					pending.resolve(msg);
				}
				return;
			}
			if (msgType === "environment.text_stream" && isRecord(msg.message)) {
				const text =
					typeof msg.message.text === "string" ? msg.message.text : "";
				const role =
					typeof msg.message.role === "string" ? msg.message.role : "assistant";
				if (role === "assistant") {
					this.#emitAssistantText({
						...(typeof msg.message.id === "string"
							? { id: msg.message.id }
							: {}),
						text,
						...(typeof msg.message.source === "string"
							? { source: msg.message.source }
							: {}),
						...(typeof msg.message.timestamp === "string"
							? { timestamp: msg.message.timestamp }
							: {}),
					});
				} else {
					this.#recordTextMessage({
						...(typeof msg.message.id === "string"
							? { id: msg.message.id }
							: {}),
						text,
						role,
						...(typeof msg.message.source === "string"
							? { source: msg.message.source }
							: {}),
						...(typeof msg.message.timestamp === "string"
							? { timestamp: msg.message.timestamp }
							: {}),
					});
				}
				return;
			}
			if (msgType === "audio.utterance.result") {
				this.#lastAudioResult = {
					...(typeof msg.utteranceId === "string"
						? { utteranceId: msg.utteranceId }
						: {}),
					...(typeof msg.status === "string" ? { status: msg.status } : {}),
					...(typeof msg.message === "string" ? { message: msg.message } : {}),
					...(typeof msg.timestamp === "string"
						? { timestamp: msg.timestamp }
						: {}),
					...(typeof msg.transcript === "string"
						? { transcript: msg.transcript }
						: {}),
				};
				if (
					msg.status === "completed" &&
					typeof msg.transcript === "string" &&
					msg.transcript.trim()
				) {
					const uttId =
						typeof msg.utteranceId === "string" ? msg.utteranceId : "";
					const rec = this.#recordTextMessage({
						...(uttId ? { id: `voice:${uttId}` } : {}),
						text: msg.transcript.trim(),
						role: "user",
						source: "voice",
						...(typeof msg.timestamp === "string"
							? { timestamp: msg.timestamp }
							: {}),
					});
					const activeId = this.#selectActiveRobotId();
					const conn = activeId ? this.#robots.get(activeId) : undefined;
					if (
						rec &&
						conn?.authenticated &&
						(conn.isVirtual || conn.features.includes("room_chat_v1"))
					) {
						try {
							conn.ws.send(
								JSON.stringify({
									t: "event",
									name: "user_transcript",
									text: rec.text,
								}),
							);
						} catch {
							// Ignore
						}
					}
				}
				return;
			}
			if (msgType === "environment.observation.ack") {
				const obsId =
					typeof msg.observationId === "string" ? msg.observationId : "";
				const senderRobotId = obsId
					? this.#pendingTextObservations.get(obsId)
					: undefined;
				if (obsId && senderRobotId !== undefined) {
					this.#pendingTextObservations.delete(obsId);
					if (msg.admitted === false) {
						const reason =
							typeof msg.reason === "string" ? msg.reason : "not_admitted";
						const notice =
							reason === "no_active_authorized_user"
								? "Ainekio OS received your message, but no owner profile is currently signed in on Ainekio OS."
								: `Ainekio OS did not admit the message (${reason}).`;
						const targetConn = this.#robots.get(senderRobotId);
						this.#emitAssistantText(
							{
								id: `system:obs-ack:${obsId}`,
								text: notice,
								source: "system",
							},
							targetConn,
						);
					}
				}
				return;
			}
			// `environment.feedback.ack` is an acknowledged no-op in edge memory mode
		});

		const cleanup = () => {
			if (mode === "watch") {
				this.#watchers.delete(server);
			} else if (mode === "control" && this.#bridgeWs === server) {
				this.#bridgeWs = null;
				this.#bridgeReady = false;
				for (const [, pending] of this.#settingsRequests) {
					clearTimeout(pending.timer);
					pending.reject(new Error("Environment Bridge disconnected"));
				}
				this.#settingsRequests.clear();
				for (const [obsId, senderRobotId] of this.#pendingTextObservations) {
					const targetConn = this.#robots.get(senderRobotId);
					this.#emitAssistantText(
						{
							id: `system:obs-drop:${obsId}`,
							text: "Ainekio OS Environment Bridge disconnected before confirming your message.",
							source: "system",
						},
						targetConn,
					);
				}
				this.#pendingTextObservations.clear();
				this.#recordAudit("environment_bridge_disconnected");
			}
		};
		server.addEventListener("close", cleanup);
		server.addEventListener("error", cleanup);

		return new Response(null, { status: 101, webSocket: client });
	}
}
