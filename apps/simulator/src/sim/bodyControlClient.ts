export type BodyControlSectionId =
	| "operate"
	| "camera"
	| "audio"
	| "calibration"
	| "storage"
	| "network";

export interface BodyControlMenuDescriptor {
	readonly id: BodyControlSectionId;
	readonly title: string;
	readonly shortTitle: string;
	readonly description: string;
	readonly physicalOnly?: boolean;
}

export const BODY_CONTROL_MENUS: readonly BodyControlMenuDescriptor[] = [
	{
		id: "operate",
		title: "Operate & AI Mind",
		shortTitle: "Operate & Mind",
		description:
			"Ainekio OS autonomy handoff, Freestyle motion, balance, speed & 24/7 standby room",
	},
	{
		id: "camera",
		title: "Camera & Perception",
		shortTitle: "Camera & Vision",
		description:
			"Live CSI stream, snapshots, RT-DETRv2 / OWLv2 recognition & depth settings",
	},
	{
		id: "audio",
		title: "Audio, Speech & Events",
		shortTitle: "Audio & Events",
		description:
			"Speaker volume, mic/wake word, speech output target & IMU/stall body events",
	},
	{
		id: "calibration",
		title: "Calibration & 4th-Wire Servos",
		shortTitle: "Calibration",
		description:
			"12-joint neutral/auto calibration & 4th-wire potentiometer feedback (ESP32-P4)",
		physicalOnly: true,
	},
	{
		id: "storage",
		title: "SD Recordings & Firmware OTA",
		shortTitle: "SD & Firmware",
		description:
			"Rolling microSD video clips, robot logs & Wi-Fi firmware updates (ESP32-P4)",
		physicalOnly: true,
	},
	{
		id: "network",
		title: "Network, Pairing & Security",
		shortTitle: "Network & Pairing",
		description:
			"Hotspot/LAN mode, robot tokens, gateway slots, password & audit log",
	},
];

export const DEFAULT_REMOTE_BODY_CONTROL_API_URL = "https://body.ainek.io";
export const DEFAULT_LOCAL_BODY_CONTROL_API_URL = "http://127.0.0.1:8791";

const STORAGE_API_URL_KEY = "ainekio.bodyControl.apiUrl";
const SESSION_AUTH_KEY = "ainekio.bodyControl.session.v1";

export interface BodyControlRobotEntry {
	readonly connected?: boolean;
	readonly connection_state?: string;
	readonly epoch?: number;
	readonly model?: string;
	readonly firmware?: string;
	readonly virtual?: boolean;
	readonly transport?: string;
	readonly local_address?: string;
	readonly connection_ssid?: string;
	readonly features?: readonly string[];
	readonly audio_input?: {
		readonly on?: boolean;
		readonly gate?: string;
		readonly gain_db?: number;
	};
	readonly status?: {
		readonly vbat?: number;
		readonly rssi?: number;
		readonly state?: string;
		readonly uptime?: number;
		readonly face?: string;
		readonly camera_ready?: boolean;
		readonly wake_enabled?: boolean;
		readonly wake_model?: string;
		readonly imu?: Record<string, unknown>;
	};
}

export interface BodyControlStandbyStatus {
	readonly auto_standby: boolean;
	readonly resume_delay_s: number;
	readonly supervisor_running: boolean;
	readonly parked_for_physical: boolean;
	readonly physical_robot_ids: readonly string[];
	readonly manual_paused: boolean;
	readonly resume_in_s: number | null;
}

export interface BodyControlStatusSnapshot {
	readonly robots: Record<string, BodyControlRobotEntry>;
	readonly metahuman?: {
		readonly connected?: boolean;
		readonly robotId?: string | null;
		readonly behaviorEnabled?: boolean;
		readonly messages?: ReadonlyArray<{
			readonly id?: string;
			readonly role?: string;
			readonly text?: string;
			readonly source?: string;
			readonly timestamp?: string;
		}>;
	};
	readonly token_robot_ids?: readonly string[];
	readonly host_network?: {
		readonly hotspot?: boolean;
		readonly supported?: boolean;
		readonly ssid?: string;
		readonly error?: string;
	};
	readonly camera_settings?: Record<
		string,
		{
			readonly on?: boolean;
			readonly fps?: number;
			readonly resolution?: string;
			readonly snapshot_resolution?: string;
		}
	>;
	readonly motion_systems?: Record<string, "library" | "freestyle">;
	readonly recognition?: {
		readonly enabled?: boolean;
		readonly configured?: boolean;
		readonly active_target?: string | null;
	};
	readonly simulation?: {
		readonly settings?: {
			readonly model?: string;
			readonly robot_id?: string;
			readonly level?: string;
			readonly mp?: string;
			readonly room?: string;
			readonly display_name?: string;
			readonly auto_standby?: boolean;
			readonly standby_resume_delay_s?: number;
		};
		readonly headless?: {
			readonly supported?: boolean;
			readonly running?: boolean;
			readonly pid?: number | null;
			readonly error?: string | null;
			readonly config?: {
				readonly robot_id?: string;
				readonly model?: string;
				readonly level?: string;
				readonly mp?: string;
				readonly room?: string;
			} | null;
		};
		readonly standby?: BodyControlStandbyStatus;
		readonly relay?: {
			readonly configured?: boolean;
			readonly running?: boolean;
			readonly ready?: boolean;
			readonly public_ws_url?: string;
		};
		readonly links?: {
			readonly room_invite_url?: string | null;
			readonly remote_ws_url?: string;
			readonly local_ws_url?: string;
		};
	};
	readonly audit?: ReadonlyArray<{
		readonly timestamp?: number;
		readonly event?: string;
		readonly robot_id?: string;
		readonly [key: string]: unknown;
	}>;
}

export function normalizeBodyControlApiUrl(rawUrl: string): string {
	const trimmed = rawUrl.trim().replace(/\/+$/, "");
	if (!trimmed) {
		return DEFAULT_REMOTE_BODY_CONTROL_API_URL;
	}
	if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) {
		return trimmed;
	}
	if (
		trimmed.startsWith("127.0.0.1") ||
		trimmed.startsWith("localhost") ||
		trimmed.startsWith("192.168.") ||
		trimmed.startsWith("10.")
	) {
		return `http://${trimmed}`;
	}
	return `https://${trimmed}`;
}

export function resolveDefaultBodyControlApiUrl(hostname?: string): string {
	const host = (
		hostname ?? (typeof window !== "undefined" ? window.location.hostname : "")
	)
		.trim()
		.toLowerCase();
	if (host === "127.0.0.1" || host === "localhost" || host === "[::1]") {
		return DEFAULT_LOCAL_BODY_CONTROL_API_URL;
	}
	return DEFAULT_REMOTE_BODY_CONTROL_API_URL;
}

export function isBodyControlOperatorEntrypoint(loc?: {
	readonly hostname?: string;
	readonly pathname?: string;
	readonly search?: string;
}): boolean {
	const target =
		loc ??
		(typeof window !== "undefined"
			? {
					hostname: window.location.hostname,
					pathname: window.location.pathname,
					search: window.location.search,
				}
			: {});
	const host = (target.hostname ?? "").trim().toLowerCase();
	if (host === "body.ainek.io" || host === "control.ainek.io") {
		return true;
	}
	const pathname = (target.pathname ?? "").trim().toLowerCase();
	if (pathname === "/control" || pathname.startsWith("/control/")) {
		return true;
	}
	const search = target.search ?? "";
	if (search) {
		const params = new URLSearchParams(
			search.startsWith("?") ? search.slice(1) : search,
		);
		if (params.get("mode") === "operator") {
			return true;
		}
	}
	return false;
}

export function isVirtualBodyEntry(
	robotId: string,
	entry?: BodyControlRobotEntry | null,
): boolean {
	if (!robotId) return false;
	if (entry?.virtual === true) return true;
	if (
		typeof entry?.firmware === "string" &&
		entry.firmware.startsWith("virtual-")
	) {
		return true;
	}
	return robotId.endsWith("-sim");
}

export function selectPreferredBodyRobotId(
	status: BodyControlStatusSnapshot | null,
	manualSelection?: string | null,
): string | null {
	if (!status?.robots) return null;
	const entries = Object.entries(status.robots).filter(
		([, info]) => info && info.connected === true,
	);
	if (entries.length === 0) {
		return status.metahuman?.robotId ?? null;
	}
	// Physical connected hardware always takes precedence unless the operator explicitly selected another connected physical body
	const physical = entries.filter(
		([id, info]) =>
			info.connection_state !== "stale" && !isVirtualBodyEntry(id, info),
	);
	if (manualSelection) {
		const foundManual = entries.find(([id]) => id === manualSelection);
		if (foundManual) {
			const manualIsVirtual = isVirtualBodyEntry(
				foundManual[0],
				foundManual[1],
			);
			if (!manualIsVirtual || physical.length === 0) {
				return foundManual[0];
			}
		}
	}
	const firstPhysical = physical[0];
	if (firstPhysical) {
		return firstPhysical[0];
	}
	if (
		status.metahuman?.robotId &&
		entries.some(([id]) => id === status.metahuman?.robotId)
	) {
		return status.metahuman.robotId;
	}
	return entries[0]?.[0] ?? null;
}

interface PersistedSession {
	readonly apiUrl: string;
	readonly token: string;
	readonly csrf: string;
}

export class BodyControlWebClient {
	#apiUrl: string;
	#token: string | null = null;
	#csrf: string | null = null;

	constructor(initialApiUrl?: string) {
		const savedUrl =
			typeof localStorage !== "undefined"
				? localStorage.getItem(STORAGE_API_URL_KEY)
				: null;
		this.#apiUrl = normalizeBodyControlApiUrl(
			initialApiUrl || savedUrl || resolveDefaultBodyControlApiUrl(),
		);
		this.#restoreSession();
	}

	get apiUrl(): string {
		return this.#apiUrl;
	}

	get isAuthenticated(): boolean {
		return Boolean(this.#csrf && this.#token);
	}

	setApiUrl(nextUrl: string): void {
		const normalized = normalizeBodyControlApiUrl(nextUrl);
		if (normalized !== this.#apiUrl) {
			this.#apiUrl = normalized;
			this.#clearSession();
			if (typeof localStorage !== "undefined") {
				localStorage.setItem(STORAGE_API_URL_KEY, normalized);
			}
		}
	}

	#restoreSession(): void {
		if (typeof sessionStorage === "undefined") return;
		try {
			const raw = sessionStorage.getItem(SESSION_AUTH_KEY);
			if (!raw) return;
			const parsed = JSON.parse(raw) as Partial<PersistedSession>;
			if (
				parsed.apiUrl === this.#apiUrl &&
				typeof parsed.token === "string" &&
				parsed.token &&
				typeof parsed.csrf === "string" &&
				parsed.csrf
			) {
				this.#token = parsed.token;
				this.#csrf = parsed.csrf;
			}
		} catch {
			// Ignore malformed sessionStorage
		}
	}

	#saveSession(token: string, csrf: string): void {
		this.#token = token;
		this.#csrf = csrf;
		if (typeof sessionStorage !== "undefined") {
			try {
				sessionStorage.setItem(
					SESSION_AUTH_KEY,
					JSON.stringify({ apiUrl: this.#apiUrl, token, csrf }),
				);
			} catch {
				// Ignore storage quota errors
			}
		}
	}

	#clearSession(): void {
		this.#token = null;
		this.#csrf = null;
		if (typeof sessionStorage !== "undefined") {
			try {
				sessionStorage.removeItem(SESSION_AUTH_KEY);
			} catch {
				// Ignore
			}
		}
	}

	async requestJson<T = Record<string, unknown>>(
		method: "GET" | "POST",
		path: string,
		body?: Record<string, unknown>,
		signal?: AbortSignal,
	): Promise<T> {
		const headers: Record<string, string> = {
			Accept: "application/json",
		};
		if (this.#token) {
			headers.Authorization = `Bearer ${this.#token}`;
		}
		if (method === "POST") {
			if (this.#csrf && path !== "/api/login") {
				headers["X-Ainekio-CSRF"] = this.#csrf;
			}
			headers["Content-Type"] = "application/json";
		}
		const init: RequestInit = {
			method,
			headers,
			credentials: "include",
			...(body !== undefined ? { body: JSON.stringify(body) } : {}),
			...(signal !== undefined ? { signal } : {}),
		};
		const response = await fetch(`${this.#apiUrl}${path}`, init);
		if (response.status === 401 && path !== "/api/login") {
			this.#clearSession();
			throw new Error("Authentication required — sign in to Body Control.");
		}
		let parsed: Record<string, unknown> = {};
		const text = await response.text();
		if (text) {
			try {
				parsed = JSON.parse(text) as Record<string, unknown>;
			} catch {
				if (!response.ok) {
					throw new Error(`Body Control HTTP ${response.status}`);
				}
			}
		}
		if (!response.ok) {
			const msg =
				typeof parsed.error === "string" && parsed.error
					? parsed.error
					: `Body Control HTTP ${response.status}`;
			throw new Error(msg);
		}
		return parsed as T;
	}

	async probeSession(): Promise<boolean> {
		try {
			const res = await this.requestJson<{ csrf?: string; token?: string }>(
				"GET",
				"/api/session",
			);
			if (res.csrf) {
				this.#csrf = res.csrf;
				if (res.token) {
					this.#saveSession(res.token, res.csrf);
				} else if (!this.#token) {
					// Same-origin cookie or no_login session
					this.#token = "cookie-session";
				}
				return true;
			}
			return false;
		} catch {
			return false;
		}
	}

	async login(password: string): Promise<void> {
		if (typeof localStorage !== "undefined") {
			localStorage.setItem(STORAGE_API_URL_KEY, this.#apiUrl);
		}
		const res = await this.requestJson<{
			ok?: boolean;
			csrf?: string;
			token?: string;
		}>("POST", "/api/login", { password });
		if (!res.csrf) {
			throw new Error("Body Control login response missing CSRF token.");
		}
		this.#saveSession(res.token || "cookie-session", res.csrf);
	}

	async logout(): Promise<void> {
		try {
			if (this.#csrf) {
				await this.requestJson("POST", "/api/logout", {});
			}
		} catch {
			// Clear local session regardless of network failure
		} finally {
			this.#clearSession();
		}
	}

	async getStatus(signal?: AbortSignal): Promise<BodyControlStatusSnapshot> {
		return this.requestJson<BodyControlStatusSnapshot>(
			"GET",
			"/api/status",
			undefined,
			signal,
		);
	}

	async getSimulationSecrets(signal?: AbortSignal): Promise<{
		readonly settings?: {
			readonly room?: string;
			readonly level?: string;
			readonly mp?: string;
			readonly model?: string;
			readonly display_name?: string;
			readonly auto_standby?: boolean;
		};
		readonly robot_id?: string;
		readonly robot_connected?: boolean;
		readonly headless?: {
			readonly running?: boolean;
			readonly config?: {
				readonly room?: string;
				readonly level?: string;
			} | null;
		};
		readonly links?: {
			readonly remote_ws_url?: string;
			readonly local_ws_url?: string;
			readonly room_invite_url?: string | null;
		};
		readonly launch?: {
			readonly room_key?: string;
			readonly robot_id?: string;
			readonly robot_token?: string;
		};
	}> {
		return this.requestJson("GET", "/api/simulation", undefined, signal);
	}

	async fetchCameraFrame(
		robotId: string,
		afterCounter: number | null,
		signal?: AbortSignal,
	): Promise<{ blob: Blob; counter: number | null } | null> {
		const params = new URLSearchParams({ robot_id: robotId });
		if (afterCounter !== null && afterCounter >= 0) {
			params.set("after", String(afterCounter));
		}
		const headers: Record<string, string> = {};
		if (this.#token && this.#token !== "cookie-session") {
			headers.Authorization = `Bearer ${this.#token}`;
		}
		const frameInit: RequestInit = {
			method: "GET",
			headers,
			credentials: "include",
			...(signal !== undefined ? { signal } : {}),
		};
		const response = await fetch(
			`${this.#apiUrl}/api/camera/frame?${params.toString()}`,
			frameInit,
		);
		if (response.status === 204) {
			return null;
		}
		if (response.status === 401) {
			this.#clearSession();
			throw new Error("Authentication required");
		}
		if (!response.ok) {
			throw new Error(`Camera stream HTTP ${response.status}`);
		}
		const counterHeader = response.headers.get("X-Ainekio-Camera-Counter");
		const counter =
			counterHeader !== null && /^\d+$/.test(counterHeader)
				? Number(counterHeader)
				: afterCounter;
		const blob = await response.blob();
		return { blob, counter };
	}

	async uploadFirmware(
		robotId: string,
		firmwareBytes: ArrayBuffer,
	): Promise<Record<string, unknown>> {
		const headers: Record<string, string> = {
			"Content-Type": "application/octet-stream",
		};
		if (this.#token && this.#token !== "cookie-session") {
			headers.Authorization = `Bearer ${this.#token}`;
		}
		if (this.#csrf) {
			headers["X-Ainekio-CSRF"] = this.#csrf;
		}
		const response = await fetch(
			`${this.#apiUrl}/api/robot/firmware?${new URLSearchParams({ robot_id: robotId }).toString()}`,
			{
				method: "POST",
				headers,
				credentials: "include",
				body: firmwareBytes,
			},
		);
		const text = await response.text();
		let parsed: Record<string, unknown> = {};
		if (text) {
			try {
				parsed = JSON.parse(text) as Record<string, unknown>;
			} catch {
				// Ignore
			}
		}
		if (!response.ok) {
			throw new Error(
				typeof parsed.error === "string"
					? parsed.error
					: `Firmware upload HTTP ${response.status}`,
			);
		}
		return parsed;
	}
}
