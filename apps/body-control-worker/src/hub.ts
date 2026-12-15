import {
	bytesToBase64,
	base64ToBytes,
	constantTimeEqualStrings,
	createPasswordVerifierRecord,
	randomUrlSafeToken,
	verifyPasswordPbkdf2Sha256,
} from "./crypto.js";
import {
	PROTOCOL_BIN_CAMERA_JPEG,
	PROTOCOL_VERSION,
	type PasswordVerifierRecord,
	type SimulationSettingsRecord,
	type UplinkInboundMessage,
	type UplinkOutboundMessage,
	decodeRobotBinaryFrame,
	decodeUplinkBinaryFrame,
	encodeUplinkBinaryFrame,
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

interface StandaloneRobotConnection {
	readonly ws: WebSocket;
	robotId: string;
	epoch: number;
	authenticated: boolean;
	isVirtual: boolean;
	model: string;
	firmware: string;
	features: string[];
	nextSeq: number;
	connectedAt: number;
	lastSeenAt: number;
	status: Record<string, unknown>;
}

interface CachedCameraFrame {
	readonly counter: number;
	readonly jpeg: Uint8Array;
	readonly receivedAt: number;
}

interface PendingHttpProxy {
	readonly resolve: (res: {
		status: number;
		headers: Readonly<Record<string, string>>;
		body: Uint8Array;
	}) => void;
	readonly reject: (err: Error) => void;
	readonly timer: ReturnType<typeof setTimeout>;
}

const SESSION_COOKIE_NAME = "ainekio_bc_session";
const SESSION_TTL_MS = 24 * 60 * 60 * 1000;
const LOGIN_WINDOW_MS = 60_000;
const MAX_LOGIN_FAILURES_PER_WINDOW = 8;
const HTTP_PROXY_TIMEOUT_MS = 25_000;

const ALLOWED_WEB_ORIGINS = new Set([
	"https://body.ainek.io",
	"https://control.ainek.io",
	"https://simulator.ainek.io",
	"https://ainek.io",
	"https://www.ainek.io",
]);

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
): boolean {
	const id = robotId.toLowerCase();
	return (
		id.includes("-sim") ||
		id.endsWith("sim") ||
		id.includes("emulator") ||
		features.includes("virtual_body_v1")
	);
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

	#authVerifier: PasswordVerifierRecord | null = null;
	#fastEdgeVerifier: PasswordVerifierRecord | null = null;
	#robotTokens: Record<string, string> = {};
	#robotEpochs: Record<string, number> = {};
	#simulation: SimulationSettingsRecord = { ...DEFAULT_SIMULATION_SETTINGS };
	#sessions = new Map<string, StoredSession>();
	#loginFailures = new Map<string, { count: number; windowStart: number }>();

	// Brain Compute Uplink state (connected when Ainekio OS runs)
	#uplinkWs: WebSocket | null = null;
	#uplinkAuthenticated = false;
	#uplinkGatewayInstance = "cloud-edge";
	#uplinkChannels = new Map<
		string,
		{ ws: WebSocket; path: "/robot" | "/environment"; robotId?: string }
	>();
	#pendingHttp = new Map<string, PendingHttpProxy>();

	// Standalone Cloud Mode state (used when Ainekio OS / PC is off)
	#standaloneRobots = new Map<string, StandaloneRobotConnection>();
	#standaloneWatchers = new Set<WebSocket>();
	#preferredRobotId: string | null = null;
	#behaviorEnabled = true;
	#cameraCache = new Map<string, CachedCameraFrame>();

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
				if (parsed.algorithm === "pbkdf2-sha256" && parsed.salt && parsed.verifier) {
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
					parsed && typeof parsed === "object" && "tokens" in parsed && parsed.tokens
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

	async fetch(request: Request): Promise<Response> {
		await this.#initPromise;
		const url = new URL(request.url);
		const upgrade = request.headers.get("Upgrade")?.toLowerCase();

		if (upgrade === "websocket") {
			if (url.pathname === "/uplink") {
				return this.#handleUplinkUpgrade(request);
			}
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

		// Origin check on state-mutating requests when Origin header is present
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
				brain_uplink_connected: this.#isUplinkReady(),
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

		// When Ainekio OS Brain Compute Uplink is connected, proxy full dashboard capabilities!
		if (this.#isUplinkReady()) {
			return this.#proxyHttpToUplink(request, url);
		}

		// Otherwise answer directly in Standalone Cloud Mode (24/7 online even when PC is off!)
		return this.#handleStandaloneApi(request, url);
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
			} else if (this.#isUplinkReady()) {
				// Let Python host verify 240k PBKDF2 in native C OpenSSL (<1ms) and cache a 100k WebCrypto edge verifier!
				const probeReq = new Request(request.url, {
					method: "POST",
					headers: { "Content-Type": "application/json" },
					body: JSON.stringify({ password }),
				});
				const probeRes = await this.#proxyHttpToUplink(
					probeReq,
					new URL(request.url),
				);
				valid = probeRes.status === 200;
				if (valid) {
					this.#fastEdgeVerifier = await createPasswordVerifierRecord(
						password,
						100_000,
					);
					await this.#ctx.storage.put(
						"fast_edge_verifier",
						this.#fastEdgeVerifier,
					);
				}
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

		if (this.#isUplinkReady()) {
			const clone = new Request(request.url, {
				method: "POST",
				headers: request.headers,
				body: JSON.stringify({ password: nextPassword }),
			});
			await this.#proxyHttpToUplink(clone, new URL(request.url)).catch(
				() => undefined,
			);
		}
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
		if (this.#isUplinkReady()) {
			const clone = new Request(request.url, {
				method: "POST",
				headers: request.headers,
				body: JSON.stringify({ robot_id: robotId }),
			});
			const proxied = await this.#proxyHttpToUplink(clone, new URL(request.url));
			if (proxied.ok) {
				const clonedJson = (await proxied
					.clone()
					.json()
					.catch(() => null)) as { token?: string } | null;
				if (clonedJson?.token) {
					this.#robotTokens[robotId] = clonedJson.token;
					await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
				}
			}
			return proxied;
		}
		const token = randomUrlSafeToken(32);
		this.#robotTokens[robotId] = token;
		await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
		return this.#jsonResponse(request, 200, {
			ok: true,
			robot_id: robotId,
			token,
		});
	}

	#isUplinkReady(): boolean {
		return (
			this.#uplinkWs !== null &&
			this.#uplinkAuthenticated &&
			this.#uplinkWs.readyState === WebSocket.READY_STATE_OPEN
		);
	}

	async #proxyHttpToUplink(request: Request, url: URL): Promise<Response> {
		if (!this.#isUplinkReady() || !this.#uplinkWs) {
			return this.#handleStandaloneApi(request, url);
		}
		const id = crypto.randomUUID();
		const headers: Record<string, string> = {};
		const contentType = request.headers.get("Content-Type");
		if (contentType) {
			headers["Content-Type"] = contentType;
		}
		let bodyB64: string | undefined;
		if (request.method !== "GET" && request.method !== "HEAD") {
			const buf = new Uint8Array(await request.arrayBuffer());
			if (buf.byteLength > 0) {
				bodyB64 = bytesToBase64(buf);
			}
		}

		const resultPromise = new Promise<{
			status: number;
			headers: Readonly<Record<string, string>>;
			body: Uint8Array;
		}>((resolve, reject) => {
			const timer = setTimeout(() => {
				this.#pendingHttp.delete(id);
				reject(new Error("Brain uplink HTTP proxy timed out"));
			}, HTTP_PROXY_TIMEOUT_MS);
			this.#pendingHttp.set(id, { resolve, reject, timer });
		});

		const msg: UplinkOutboundMessage = {
			op: "http.req",
			id,
			method: request.method,
			path: `${url.pathname}${url.search}`,
			headers,
			...(bodyB64 !== undefined ? { body_b64: bodyB64 } : {}),
		};
		try {
			this.#uplinkWs.send(JSON.stringify(msg));
			const proxied = await resultPromise;

			// Intercept simulation / status mutations to keep edge cache fresh
			if (
				url.pathname === "/api/simulation" &&
				proxied.status === 200 &&
				(proxied.headers["content-type"] ?? "").includes("application/json")
			) {
				try {
					const parsed = JSON.parse(
						new TextDecoder().decode(proxied.body),
					) as {
						settings?: Partial<SimulationSettingsRecord>;
						launch?: { room_key?: string };
					};
					if (parsed.settings || parsed.launch?.room_key) {
						this.#simulation = {
							...this.#simulation,
							...(parsed.settings ?? {}),
							...(parsed.launch?.room_key
								? { room_key: parsed.launch.room_key }
								: {}),
						};
						await this.#ctx.storage.put("simulation", this.#simulation);
					}
				} catch {
					// Ignore parse errors
				}
			}

			const outHeaders = new Headers();
			for (const [k, v] of Object.entries(proxied.headers)) {
				const lower = k.toLowerCase();
				if (
					lower === "set-cookie" ||
					lower === "transfer-encoding" ||
					lower === "content-length" ||
					lower.startsWith("access-control-")
				) {
					continue;
				}
				outHeaders.set(k, v);
			}
			for (const [k, v] of Object.entries(corsHeaders(request))) {
				outHeaders.set(k, v);
			}
			return new Response(proxied.body, {
				status: proxied.status,
				headers: outHeaders,
			});
		} catch {
			return this.#handleStandaloneApi(request, url);
		}
	}

	// =========================================================================
	// Standalone Cloud Mode API (when PC / Ainekio OS is powered off)
	// =========================================================================

	#selectStandaloneActiveRobotId(): string | null {
		if (
			this.#preferredRobotId &&
			this.#standaloneRobots.get(this.#preferredRobotId)?.authenticated
		) {
			return this.#preferredRobotId;
		}
		for (const [id, conn] of this.#standaloneRobots) {
			if (conn.authenticated && !conn.isVirtual) {
				return id;
			}
		}
		for (const [id, conn] of this.#standaloneRobots) {
			if (conn.authenticated) {
				return id;
			}
		}
		return null;
	}

	#buildStandaloneSimulationSnapshot(includeSecrets: boolean) {
		const simConn = this.#standaloneRobots.get("ainekio-v2-sim");
		const { room_key, ...publicSettings } = this.#simulation;
		return {
			settings: publicSettings,
			robot_id: "ainekio-v2-sim",
			robot_connected: Boolean(simConn?.authenticated),
			headless: {
				running: false,
				standby_active: this.#simulation.auto_standby,
				standby_waiting_for_brain: true,
				config: null,
			},
			links: {
				remote_ws_url: "wss://body.ainek.io/robot",
				local_ws_url: "wss://body.ainek.io/robot",
				room_invite_url: `https://body.ainek.io/`,
			},
			...(includeSecrets
				? {
						launch: {
							room_key,
						},
					}
				: {}),
		};
	}

	async #handleStandaloneApi(request: Request, url: URL): Promise<Response> {
		if (url.pathname === "/api/status" && request.method === "GET") {
			const robots: Record<string, unknown> = {};
			for (const [robotId, token] of Object.entries(this.#robotTokens)) {
				void token;
				const live = this.#standaloneRobots.get(robotId);
				if (live?.authenticated) {
					robots[robotId] = {
						connected: true,
						connection_state: "connected",
						epoch: live.epoch,
						model: live.model,
						firmware: live.firmware,
						virtual: live.isVirtual,
						transport: "cloud",
						features: live.features,
						status: live.status,
					};
				}
			}
			const selectedRobotId = this.#selectStandaloneActiveRobotId();
			return this.#jsonResponse(request, 200, {
				gateway: {
					profile: "cloud",
					robots,
					cloud_standalone: true,
					brain_uplink_connected: false,
				},
				paired_robots: Object.keys(this.#robotTokens),
				environment: {
					enabled: true,
					connected: false,
					robot_id: selectedRobotId,
					preferred_robot_id: this.#preferredRobotId,
					behavior_enabled: this.#behaviorEnabled,
					speech_playback_target: "browser",
				},
				freestyle: {
					available: false,
					detail: "Start Ainekio OS to enable Freestyle LLM & GPU perception.",
				},
				recognition: {
					available: false,
					enabled: false,
				},
				simulation: this.#buildStandaloneSimulationSnapshot(false),
			});
		}

		if (url.pathname === "/api/simulation") {
			if (request.method === "GET") {
				return this.#jsonResponse(
					request,
					200,
					this.#buildStandaloneSimulationSnapshot(true),
				);
			}
			if (request.method === "POST") {
				const body = (await request.json().catch(() => ({}))) as Record<
					string,
					unknown
				>;
				const next: SimulationSettingsRecord = {
					...this.#simulation,
					...(typeof body.level === "string" ? { level: body.level } : {}),
					...(typeof body.model === "string" ? { model: body.model } : {}),
					...(typeof body.room === "string" && body.room.trim()
						? { room: body.room.trim() }
						: {}),
					...(typeof body.auto_standby === "boolean"
						? { auto_standby: body.auto_standby }
						: {}),
				};
				this.#simulation = next;
				await this.#ctx.storage.put("simulation", next);
				return this.#jsonResponse(
					request,
					200,
					this.#buildStandaloneSimulationSnapshot(true),
				);
			}
		}

		if (url.pathname === "/api/camera/frame" && request.method === "GET") {
			const robotId =
				url.searchParams.get("robot_id") ??
				this.#selectStandaloneActiveRobotId() ??
				"";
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
			return this.#jsonResponse(request, 200, {
				ok: true,
				preferred_robot_id: this.#preferredRobotId,
			});
		}

		if (url.pathname === "/api/behavior-control" && request.method === "POST") {
			const body = (await request.json().catch(() => ({}))) as {
				enabled?: unknown;
			};
			if (typeof body.enabled === "boolean") {
				this.#behaviorEnabled = body.enabled;
			}
			return this.#jsonResponse(request, 200, {
				ok: true,
				enabled: this.#behaviorEnabled,
			});
		}

		if (
			request.method === "POST" &&
			(url.pathname === "/api/intent" ||
				url.pathname === "/api/stop" ||
				url.pathname === "/api/snap" ||
				url.pathname === "/api/camera" ||
				url.pathname === "/api/balance" ||
				url.pathname === "/api/motion-speed" ||
				url.pathname === "/api/detach")
		) {
			const body = (await request.json().catch(() => ({}))) as Record<
				string,
				unknown
			>;
			const robotId =
				typeof body.robot_id === "string" && body.robot_id
					? body.robot_id
					: this.#selectStandaloneActiveRobotId();
			if (!robotId) {
				return this.#jsonResponse(request, 409, {
					error: "No robot is currently connected to Body Control Online.",
				});
			}
			const conn = this.#standaloneRobots.get(robotId);
			if (!conn || !conn.authenticated) {
				return this.#jsonResponse(request, 409, {
					error: `Robot ${robotId} is offline.`,
				});
			}
			const seq = conn.nextSeq;
			conn.nextSeq += 1;
			let frame: Record<string, unknown>;
			if (url.pathname === "/api/stop") {
				frame = { t: "stop", seq };
			} else if (url.pathname === "/api/detach") {
				frame = { t: "release", seq };
			} else if (url.pathname === "/api/snap") {
				frame = { t: "snap", seq };
			} else if (url.pathname === "/api/camera") {
				const { robot_id: _r, ...rest } = body;
				frame = { t: "cam", ...rest, seq };
			} else if (url.pathname === "/api/balance") {
				const { robot_id: _r, ...rest } = body;
				frame = { t: "balance", ...rest, seq };
			} else if (url.pathname === "/api/motion-speed") {
				const { robot_id: _r, ...rest } = body;
				frame = { t: "motion_speed", ...rest, seq };
			} else {
				const { robot_id: _r, ...rest } = body;
				frame = { t: "intent", ...rest, seq };
			}
			conn.ws.send(JSON.stringify(frame));
			return this.#jsonResponse(request, 200, { ok: true, seq });
		}

		return this.#jsonResponse(request, 503, {
			error:
				"This advanced feature requires Ainekio OS to be running (Brain Compute Uplink offline).",
		});
	}

	// =========================================================================
	// WebSocket 1: Brain Compute Uplink (`wss://body.ainek.io/uplink`)
	// =========================================================================

	#handleUplinkUpgrade(_request: Request): Response {
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		let authenticated = false;
		const authTimeout = setTimeout(() => {
			if (!authenticated) {
				try {
					server.close(4001, "uplink hello timeout");
				} catch {
					// Ignore
				}
			}
		}, 10_000);

		server.addEventListener("message", (event) => {
			if (typeof event.data !== "string") {
				if (!authenticated) return;
				const buf =
					event.data instanceof ArrayBuffer
						? new Uint8Array(event.data)
						: event.data;
				const decoded = decodeUplinkBinaryFrame(buf);
				if (!decoded) return;
				const ch = this.#uplinkChannels.get(decoded.channelId);
				if (ch && ch.ws.readyState === WebSocket.READY_STATE_OPEN) {
					ch.ws.send(decoded.payload);
				}
				return;
			}

			let msg: UplinkInboundMessage;
			try {
				msg = JSON.parse(event.data) as UplinkInboundMessage;
			} catch {
				server.close(1002, "malformed json");
				return;
			}

			if (!authenticated) {
				if (msg.op !== "uplink.hello" || msg.version !== 1) {
					server.close(1002, "expected uplink.hello");
					return;
				}
				const expected = (this.#env.ENVIRONMENT_ADAPTER_TOKEN ?? "").trim();
				if (!expected || !constantTimeEqualStrings(msg.token, expected)) {
					server.close(4001, "authentication failed");
					return;
				}
				clearTimeout(authTimeout);
				authenticated = true;

				// Replace any stale uplink socket
				if (this.#uplinkWs && this.#uplinkWs !== server) {
					try {
						this.#uplinkWs.close(4000, "replaced by newer uplink");
					} catch {
						// Ignore
					}
				}
				this.#uplinkWs = server;
				this.#uplinkAuthenticated = true;
				this.#uplinkGatewayInstance = msg.gateway_instance || "brain-uplink";

				void this.#applyUplinkSync(msg);

				const welcome: UplinkOutboundMessage = {
					op: "uplink.welcome",
					version: 1,
					public_origin: "https://body.ainek.io",
				};
				server.send(JSON.stringify(welcome));

				// Transition any standalone /robot and /environment sockets to reconnect into full Brain mode
				for (const [, conn] of this.#standaloneRobots) {
					try {
						conn.ws.close(1012, "brain uplink connected");
					} catch {
						// Ignore
					}
				}
				this.#standaloneRobots.clear();
				for (const watcher of this.#standaloneWatchers) {
					try {
						watcher.close(1012, "brain uplink connected");
					} catch {
						// Ignore
					}
				}
				this.#standaloneWatchers.clear();
				return;
			}

			if (msg.op === "uplink.sync") {
				void this.#applyUplinkSync(msg);
				return;
			}
			if (msg.op === "uplink.ping") {
				const pong: UplinkOutboundMessage = {
					op: "uplink.pong",
					...(msg.ts !== undefined ? { ts: msg.ts } : {}),
				};
				server.send(JSON.stringify(pong));
				return;
			}
			if (msg.op === "ws.text") {
				const ch = this.#uplinkChannels.get(msg.ch);
				if (ch && ch.ws.readyState === WebSocket.READY_STATE_OPEN) {
					ch.ws.send(msg.data);
				}
				return;
			}
			if (msg.op === "ws.close") {
				const ch = this.#uplinkChannels.get(msg.ch);
				this.#uplinkChannels.delete(msg.ch);
				if (ch) {
					try {
						ch.ws.close(msg.code ?? 1000, msg.reason ?? "");
					} catch {
						// Ignore
					}
				}
				return;
			}
			if (msg.op === "http.res") {
				const pending = this.#pendingHttp.get(msg.id);
				if (!pending) return;
				clearTimeout(pending.timer);
				this.#pendingHttp.delete(msg.id);
				const body =
					msg.body_b64 !== undefined
						? base64ToBytes(msg.body_b64)
						: msg.body_text !== undefined
							? new TextEncoder().encode(msg.body_text)
							: new Uint8Array(0);
				pending.resolve({
					status: msg.status,
					headers: msg.headers,
					body,
				});
			}
		});

		const onDisconnect = () => {
			clearTimeout(authTimeout);
			if (this.#uplinkWs !== server) return;
			this.#uplinkWs = null;
			this.#uplinkAuthenticated = false;

			for (const [, pending] of this.#pendingHttp) {
				clearTimeout(pending.timer);
				pending.reject(new Error("Brain uplink disconnected"));
			}
			this.#pendingHttp.clear();

			for (const [, ch] of this.#uplinkChannels) {
				try {
					ch.ws.close(1012, "brain uplink disconnected");
				} catch {
					// Ignore
				}
			}
			this.#uplinkChannels.clear();
		};

		server.addEventListener("close", onDisconnect);
		server.addEventListener("error", onDisconnect);

		return new Response(null, { status: 101, webSocket: client });
	}

	async #applyUplinkSync(msg: {
		readonly auth_verifier?: PasswordVerifierRecord;
		readonly robot_tokens?: Readonly<Record<string, string>>;
		readonly simulation?: Partial<SimulationSettingsRecord>;
	}): Promise<void> {
		if (
			msg.auth_verifier &&
			msg.auth_verifier.algorithm === "pbkdf2-sha256" &&
			msg.auth_verifier.salt &&
			msg.auth_verifier.verifier
		) {
			const changed =
				!this.#authVerifier ||
				this.#authVerifier.salt !== msg.auth_verifier.salt ||
				this.#authVerifier.verifier !== msg.auth_verifier.verifier;
			this.#authVerifier = msg.auth_verifier;
			await this.#ctx.storage.put("auth_verifier", msg.auth_verifier);
			if (changed) {
				this.#fastEdgeVerifier = null;
				await this.#ctx.storage.delete("fast_edge_verifier");
			}
		}
		if (msg.robot_tokens && Object.keys(msg.robot_tokens).length > 0) {
			this.#robotTokens = { ...this.#robotTokens, ...msg.robot_tokens };
			await this.#ctx.storage.put("robot_tokens", this.#robotTokens);
		}
		if (msg.simulation) {
			this.#simulation = {
				...this.#simulation,
				...msg.simulation,
				room_key: msg.simulation.room_key || this.#simulation.room_key,
			};
			await this.#ctx.storage.put("simulation", this.#simulation);
		}
	}

	// =========================================================================
	// Virtual Channel Tunneling helper (`/robot` and `/environment` -> `/uplink`)
	// =========================================================================

	#openTunnelChannel(
		request: Request,
		path: "/robot" | "/environment",
	): Response {
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		const channelId = crypto.randomUUID();
		const remote = request.headers.get("CF-Connecting-IP") ?? "cloud";
		const entry: {
			ws: WebSocket;
			path: "/robot" | "/environment";
			robotId?: string;
		} = { ws: server, path };
		this.#uplinkChannels.set(channelId, entry);

		const openMsg: UplinkOutboundMessage = {
			op: "ws.open",
			ch: channelId,
			path,
			remote,
		};
		this.#uplinkWs?.send(JSON.stringify(openMsg));

		server.addEventListener("message", (event) => {
			if (!this.#isUplinkReady() || !this.#uplinkWs) {
				try {
					server.close(1012, "uplink lost");
				} catch {
					// Ignore
				}
				return;
			}
			if (typeof event.data === "string") {
				if (path === "/robot" && !entry.robotId) {
					try {
						const parsed = JSON.parse(event.data) as {
							t?: unknown;
							id?: unknown;
						};
						if (parsed.t === "hello" && typeof parsed.id === "string") {
							entry.robotId = parsed.id;
						}
					} catch {
						// Ignore
					}
				}
				const forward: UplinkOutboundMessage = {
					op: "ws.text",
					ch: channelId,
					data: event.data,
				};
				this.#uplinkWs.send(JSON.stringify(forward));
			} else {
				const bytes =
					event.data instanceof ArrayBuffer
						? new Uint8Array(event.data)
						: event.data;
				if (path === "/robot" && entry.robotId) {
					const parsedBin = decodeRobotBinaryFrame(bytes);
					if (
						parsedBin &&
						parsedBin.frameType === PROTOCOL_BIN_CAMERA_JPEG &&
						parsedBin.payload.byteLength > 0
					) {
						this.#cameraCache.set(entry.robotId, {
							counter: parsedBin.counter,
							jpeg: parsedBin.payload.slice(),
							receivedAt: Date.now(),
						});
					}
				}
				this.#uplinkWs.send(encodeUplinkBinaryFrame(channelId, bytes));
			}
		});

		const notifyClose = (code = 1000, reason = "") => {
			if (!this.#uplinkChannels.delete(channelId)) return;
			if (this.#isUplinkReady() && this.#uplinkWs) {
				const closeMsg: UplinkOutboundMessage = {
					op: "ws.close",
					ch: channelId,
					code,
					reason: reason.slice(0, 120),
				};
				try {
					this.#uplinkWs.send(JSON.stringify(closeMsg));
				} catch {
					// Ignore
				}
			}
		};

		server.addEventListener("close", (ev) => notifyClose(ev.code, ev.reason));
		server.addEventListener("error", () => notifyClose(1011, "socket error"));

		return new Response(null, { status: 101, webSocket: client });
	}

	// =========================================================================
	// WebSocket 2: `/robot` (`wss://body.ainek.io/robot`)
	// =========================================================================

	#handleRobotUpgrade(request: Request): Response {
		if (this.#isUplinkReady()) {
			return this.#openTunnelChannel(request, "/robot");
		}

		// Standalone Cloud Mode (works 24/7 even when desktop PC is powered off!)
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		const conn: StandaloneRobotConnection = {
			ws: server,
			robotId: "",
			epoch: 0,
			authenticated: false,
			isVirtual: false,
			model: "v2-12servo",
			firmware: "",
			features: [],
			nextSeq: 1,
			connectedAt: Date.now(),
			lastSeenAt: Date.now(),
			status: {},
		};

		server.addEventListener("message", (event) => {
			conn.lastSeenAt = Date.now();
			if (typeof event.data !== "string") {
				if (!conn.authenticated) return;
				const bytes =
					event.data instanceof ArrayBuffer
						? new Uint8Array(event.data)
						: event.data;
				const frame = decodeRobotBinaryFrame(bytes);
				if (
					frame &&
					frame.frameType === PROTOCOL_BIN_CAMERA_JPEG &&
					frame.payload.byteLength > 0
				) {
					this.#cameraCache.set(conn.robotId, {
						counter: frame.counter,
						jpeg: frame.payload.slice(),
						receivedAt: Date.now(),
					});
				}
				return;
			}

			let msg: Record<string, unknown>;
			try {
				msg = JSON.parse(event.data) as Record<string, unknown>;
			} catch {
				server.close(1002, "malformed hello");
				return;
			}

			if (!conn.authenticated) {
				if (msg.t !== "hello" && typeof msg.id !== "string") {
					server.close(1002, "malformed hello");
					return;
				}
				if (msg.ver !== PROTOCOL_VERSION) {
					server.send(JSON.stringify({ t: "err", code: "ver" }));
					server.close(4002, "unsupported protocol version");
					return;
				}
				const robotId = typeof msg.id === "string" ? msg.id : "";
				const supplied = typeof msg.auth === "string" ? msg.auth : "";
				const expected = this.#robotTokens[robotId];
				if (!expected || !constantTimeEqualStrings(supplied, expected)) {
					server.send(JSON.stringify({ t: "err", code: "auth" }));
					server.close(4001, "authentication failed");
					return;
				}

				const prev = this.#standaloneRobots.get(robotId);
				if (prev && prev.ws !== server) {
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
				conn.robotId = robotId;
				conn.epoch = epoch;
				conn.authenticated = true;
				conn.features = features;
				conn.isVirtual = isVirtualRobotIdentity(robotId, features);
				conn.model =
					typeof msg.model === "string" && msg.model
						? msg.model
						: "v2-12servo";
				conn.firmware = typeof msg.fw === "string" ? msg.fw : "";

				// Automatic physical robot handover: disconnect virtual simulator robots immediately!
				if (!conn.isVirtual) {
					if (
						this.#preferredRobotId &&
						this.#standaloneRobots.get(this.#preferredRobotId)?.isVirtual
					) {
						this.#preferredRobotId = null;
					}
					for (const [otherId, otherConn] of this.#standaloneRobots) {
						if (otherConn.isVirtual) {
							this.#standaloneRobots.delete(otherId);
							try {
								otherConn.ws.close(1000, "physical_robot_connected");
							} catch {
								// Ignore
							}
						}
					}
				}

				this.#standaloneRobots.set(robotId, conn);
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
				this.#broadcastStandaloneAvailability();
				return;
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
			if (msg.t === "status") {
				const { t: _t, ...rest } = msg;
				conn.status = rest;
			}
		});

		const cleanup = () => {
			if (
				conn.robotId &&
				this.#standaloneRobots.get(conn.robotId) === conn
			) {
				this.#standaloneRobots.delete(conn.robotId);
				this.#broadcastStandaloneAvailability();
			}
		};
		server.addEventListener("close", cleanup);
		server.addEventListener("error", cleanup);

		return new Response(null, { status: 101, webSocket: client });
	}

	// =========================================================================
	// WebSocket 3: `/environment` (`wss://body.ainek.io/environment`)
	// =========================================================================

	#handleEnvironmentUpgrade(request: Request): Response {
		if (this.#isUplinkReady()) {
			return this.#openTunnelChannel(request, "/environment");
		}

		// While Ainekio OS is starting up and its Brain Compute Uplink is still loading vision weights,
		// accept `bridge.watch` cleanly so Ainekio OS sees Body Control Online immediately!
		const pair = new WebSocketPair();
		const client = pair[0];
		const server = pair[1];
		server.accept();

		let watchAuthenticated = false;

		server.addEventListener("message", (event) => {
			if (typeof event.data !== "string") return;
			let msg: { type?: unknown; version?: unknown; token?: unknown };
			try {
				msg = JSON.parse(event.data) as {
					type?: unknown;
					version?: unknown;
					token?: unknown;
				};
			} catch {
				server.close(1002, "malformed json");
				return;
			}

			const expected = (this.#env.ENVIRONMENT_ADAPTER_TOKEN ?? "").trim();
			const supplied = typeof msg.token === "string" ? msg.token : "";
			if (!expected || !constantTimeEqualStrings(supplied, expected)) {
				server.close(4001, "authentication failed");
				return;
			}

			if (msg.type === "bridge.watch" && msg.version === 1) {
				watchAuthenticated = true;
				this.#standaloneWatchers.add(server);
				this.#sendStandaloneAvailability(server);
				return;
			}

			// Full `environment.hello` control stream requires Brain Compute Uplink
			server.close(1013, "waiting for brain compute uplink");
		});

		const cleanup = () => {
			if (watchAuthenticated) {
				this.#standaloneWatchers.delete(server);
			}
		};
		server.addEventListener("close", cleanup);
		server.addEventListener("error", cleanup);

		return new Response(null, { status: 101, webSocket: client });
	}

	#sendStandaloneAvailability(ws: WebSocket): void {
		const activeId = this.#selectStandaloneActiveRobotId();
		try {
			ws.send(
				JSON.stringify({
					type: "bridge.availability",
					version: 1,
					sessionId: "ainekio-01",
					gatewayInstance: this.#uplinkGatewayInstance,
					connected: activeId !== null,
					...(activeId ? { robotId: activeId } : {}),
				}),
			);
		} catch {
			// Ignore
		}
	}

	#broadcastStandaloneAvailability(): void {
		for (const ws of this.#standaloneWatchers) {
			this.#sendStandaloneAvailability(ws);
		}
	}
}
