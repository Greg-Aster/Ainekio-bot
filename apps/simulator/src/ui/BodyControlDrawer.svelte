<script lang="ts">
import { onDestroy } from "svelte";
import {
	BODY_CONTROL_MENUS,
	type BodyControlSectionId,
	type BodyControlStatusSnapshot,
	type BodyControlWebClient,
	isVirtualBodyEntry,
	selectPreferredBodyRobotId,
} from "../sim/bodyControlClient";
import { SIMULATOR_LEVELS } from "../sim/levels";
import HudIcon from "./HudIcon.svelte";

type Props = {
	readonly client: BodyControlWebClient;
	readonly status: BodyControlStatusSnapshot | null;
	readonly authenticated: boolean;
	readonly activeSection: BodyControlSectionId;
	readonly selectedRobotId: string | null;
	readonly pinPhysicalCamera: boolean;
	readonly drivePhysicalFromCockpit: boolean;
	readonly cameraFrameUrl: string | null;
	readonly onChangeSection: (section: BodyControlSectionId) => void;
	readonly onSelectRobot: (robotId: string) => void;
	readonly onTogglePinPhysicalCamera: (next: boolean) => void;
	readonly onToggleDrivePhysical: (next: boolean) => void;
	readonly onJoinLiveStandbyRoom: (roomName: string, levelId?: string) => void;
	readonly onRefreshStatus: () => Promise<void>;
	readonly onAuthChanged: (authenticated: boolean) => void;
	readonly onClose: () => void;
};

const {
	client,
	status,
	authenticated,
	activeSection,
	selectedRobotId,
	pinPhysicalCamera,
	drivePhysicalFromCockpit,
	cameraFrameUrl,
	onChangeSection,
	onSelectRobot,
	onTogglePinPhysicalCamera,
	onToggleDrivePhysical,
	onJoinLiveStandbyRoom,
	onRefreshStatus,
	onAuthChanged,
	onClose,
}: Props = $props();

const form = $state({
	apiUrlInput: client.apiUrl,
	passwordInput: "",
	busy: false,
	notice: "",
	errorMsg: "",
	mhInput: "",
	freestylePrompt: "",
	jointSpeedDegS: 545,
	standbyRoomInput: "ainekio-world",
	standbyLevelInput: "v2_lab",
	standbyModelInput: "v2",
	standbyDelayInput: 10,
	camFps: 10,
	camRes: "VGA",
	openVocabQuery: "",
	speakerVol: 75,
	micGainDb: 12,
	wakeModel: "ainekio",
	wakeThreshold: 0.5,
	speechTarget: "robot" as "robot" | "computer",
	servoIdInput: 0,
	servoDegInput: 0,
	newTokenRobotId: "ainekio-01",
	generatedToken: "",
	currentPassword: "",
	nextPassword: "",
	confirmPassword: "",
	recordingsList: [] as ReadonlyArray<Record<string, unknown>>,
	servoFeedbackInfo: null as Record<string, unknown> | null,
	firmwareFile: null as File | null,
});

const effectiveRobotId = $derived(
	selectPreferredBodyRobotId(status, selectedRobotId),
);
const activeRobotEntry = $derived(
	effectiveRobotId && status?.robots
		? status.robots[effectiveRobotId] ?? null
		: null,
);
const isVirtualActive = $derived(
	effectiveRobotId
		? isVirtualBodyEntry(effectiveRobotId, activeRobotEntry)
		: false,
);
const physicalOnline = $derived(
	Boolean(activeRobotEntry?.connected && !isVirtualActive),
);
const connectedRobotIds = $derived(
	Object.entries(status?.robots ?? {})
		.filter(([, entry]) => entry?.connected)
		.map(([id]) => id),
);
const standbyRoom = $derived(
	status?.simulation?.headless?.config?.room ||
		status?.simulation?.settings?.room ||
		"ainekio-world",
);
const standbyLevel = $derived(
	status?.simulation?.headless?.config?.level ||
		status?.simulation?.settings?.level ||
		"v2_lab",
);

$effect(() => {
	const simSettings = status?.simulation?.settings;
	if (simSettings) {
		if (simSettings.room) form.standbyRoomInput = simSettings.room;
		if (simSettings.level) form.standbyLevelInput = simSettings.level;
		if (simSettings.model) form.standbyModelInput = simSettings.model;
		if (typeof simSettings.standby_resume_delay_s === "number") {
			form.standbyDelayInput = simSettings.standby_resume_delay_s;
		}
	}
});

async function runAction(
	label: string,
	fn: () => Promise<void>,
): Promise<void> {
	if (form.busy) return;
	form.busy = true;
	form.errorMsg = "";
	form.notice = "";
	try {
		await fn();
		if (!form.notice) form.notice = label;
		await onRefreshStatus();
	} catch (err) {
		form.errorMsg = err instanceof Error ? err.message : String(err);
	} finally {
		form.busy = false;
	}
}

async function handleLogin(e: SubmitEvent): Promise<void> {
	e.preventDefault();
	if (form.busy) return;
	form.busy = true;
	form.errorMsg = "";
	form.notice = "";
	try {
		client.setApiUrl(form.apiUrlInput);
		form.apiUrlInput = client.apiUrl;
		const alreadyValid =
			!form.passwordInput.trim() && (await client.probeSession());
		if (!alreadyValid) {
			await client.login(form.passwordInput);
		}
		form.passwordInput = "";
		onAuthChanged(true);
		await onRefreshStatus();
		form.notice = "Connected to Body Control.";
	} catch (err) {
		form.errorMsg = err instanceof Error ? err.message : String(err);
		onAuthChanged(false);
	} finally {
		form.busy = false;
	}
}

async function handleLogout(): Promise<void> {
	form.busy = true;
	try {
		await client.logout();
		onAuthChanged(false);
		form.notice = "Signed out of Body Control.";
	} finally {
		form.busy = false;
	}
}

async function loadPhysicalDiagnostics(): Promise<void> {
	if (!effectiveRobotId || isVirtualActive) return;
	await runAction("Refreshed hardware diagnostics.", async () => {
		const q = new URLSearchParams({ robot_id: effectiveRobotId }).toString();
		try {
			const fb = await client.requestJson<Record<string, unknown>>(
				"GET",
				`/api/robot/servo-feedback?${q}`,
			);
			form.servoFeedbackInfo = fb;
		} catch {
			form.servoFeedbackInfo = null;
		}
		try {
			const rec = await client.requestJson<{
				recordings?: ReadonlyArray<Record<string, unknown>>;
			}>("GET", `/api/robot/recordings?${q}`);
			form.recordingsList = rec.recordings ?? [];
		} catch {
			form.recordingsList = [];
		}
	});
}

onDestroy(() => {
	form.generatedToken = "";
});
</script>

<div
	class="bc-backdrop"
	role="presentation"
	onclick={onClose}
	data-testid="body-control-drawer-backdrop"
>
	<div
		class="bc-window"
		role="dialog"
		aria-label="Ainekio Body Control Console"
		data-testid="body-control-drawer"
		onclick={(e) => e.stopPropagation()}
	>
		<!-- Header -->
		<div class="bc-header">
			<div class="bc-title-cluster">
				<span
					class="bc-pip"
					class:physical={physicalOnline}
					class:virtual={authenticated && !physicalOnline}
				></span>
				<div>
					<h2>Ainekio Body Control</h2>
					<div class="bc-sub">
						{#if !authenticated}
							Static Web Console · Connect to Brain Gateway ({client.apiUrl})
						{:else if physicalOnline}
							PHYSICAL HARDWARE ACTIVE ({effectiveRobotId}) · 24/7 Simulator Auto-Parked
						{:else if status?.simulation?.headless?.running}
							24/7 UNSUPERVISED SIMULATOR ({standbyRoom}) · Auto-switches on Physical Connect
						{:else if effectiveRobotId && connectedRobotIds.includes(effectiveRobotId)}
							ONLINE SIMULATED BODY ACTIVE ({effectiveRobotId} · {standbyRoom}) · Auto-switches on Physical Connect
						{:else}
							Connected to {client.apiUrl} · Waiting for Body
						{/if}
					</div>
				</div>
			</div>

			<div class="bc-header-actions">
				{#if authenticated}
					<button
						type="button"
						class="bc-stop-btn"
						disabled={form.busy || !effectiveRobotId}
						onclick={() =>
							runAction("STOP signal sent.", async () => {
								await client.requestJson("POST", "/api/stop", {
									robot_id: effectiveRobotId,
								});
							})}
					>
						STOP
					</button>
					<button
						type="button"
						class="bc-ghost-btn"
						disabled={form.busy}
						title="Sign out of Body Control"
						onclick={handleLogout}
					>
						Sign Out
					</button>
				{/if}
				<button
					type="button"
					class="bc-close-btn"
					aria-label="Close Body Control"
					onclick={onClose}
				>
					<HudIcon name="close" size={16} />
				</button>
			</div>
		</div>

		{#if form.errorMsg}
			<div class="bc-banner error" role="alert">{form.errorMsg}</div>
		{:else if form.notice}
			<div class="bc-banner ok" role="status">{form.notice}</div>
		{/if}

		{#if !authenticated}
			<form class="bc-login-card" onsubmit={handleLogin}>
				<p class="bc-help">
					Sign in to your Brain Gateway over Cloudflare Tunnel
					(<code>https://body.ainek.io</code>) or local loopback
					(<code>http://127.0.0.1:8791</code>) to manage live Ainekio OS autonomy,
					24/7 simulation standby, and physical ESP32-P4 hardware.
				</p>

				<div class="bc-preset-row">
					<button
						type="button"
						class="bc-chip"
						class:active={form.apiUrlInput === "https://body.ainek.io"}
						onclick={() => (form.apiUrlInput = "https://body.ainek.io")}
					>
						Cloudflare (https://body.ainek.io)
					</button>
					<button
						type="button"
						class="bc-chip"
						class:active={form.apiUrlInput === "http://127.0.0.1:8791"}
						onclick={() => (form.apiUrlInput = "http://127.0.0.1:8791")}
					>
						Local Brain (127.0.0.1:8791)
					</button>
				</div>

				<label class="bc-field">
					<span>Body Control Gateway API URL</span>
					<input
						type="text"
						bind:value={form.apiUrlInput}
						placeholder="https://body.ainek.io"
						required
					/>
				</label>

				<label class="bc-field">
					<span>Operator Password</span>
					<input
						type="password"
						bind:value={form.passwordInput}
						placeholder="Enter Body Control dashboard password"
					/>
				</label>

				<div class="bc-row-end">
					<button type="submit" class="bc-primary-btn" disabled={form.busy}>
						{form.busy ? "Connecting…" : "Sign In to Body Control"}
					</button>
				</div>
			</form>
		{:else}
			<!-- Active Robot & Handoff Strip -->
			<div class="bc-status-bar">
				<label class="bc-inline-select">
					<span>Body:</span>
					<select
						value={effectiveRobotId ?? ""}
						onchange={(e) => {
							const next = (e.currentTarget as HTMLSelectElement).value;
							onSelectRobot(next);
							void runAction(`Selected ${next}`, async () => {
								await client.requestJson("POST", "/api/environment/robot", {
									robot_id: next || null,
								});
							});
						}}
					>
						{#if connectedRobotIds.length === 0}
							<option value="">No body connected</option>
						{/if}
						{#each connectedRobotIds as rid (rid)}
							{@const r = status?.robots?.[rid]}
							<option value={rid}>
								{rid} ({isVirtualBodyEntry(rid, r) ? "Virtual 24/7" : "Physical P4"})
							</option>
						{/each}
					</select>
				</label>

				<label class="bc-check-pill" title="Allow Ainekio OS to command the active body">
					<input
						type="checkbox"
						checked={Boolean(status?.metahuman?.behaviorEnabled ?? true)}
						onchange={(e) => {
							const enabled = (e.currentTarget as HTMLInputElement).checked;
							void runAction(
								enabled
									? "Ainekio OS autonomy enabled."
									: "Ainekio OS autonomy paused.",
								async () => {
									await client.requestJson("POST", "/api/behavior-control", {
										enabled,
									});
								},
							);
						}}
					/>
					<span>
						Ainekio OS Mind ({status?.metahuman?.connected ? "Online" : "Offline"})
					</span>
				</label>

				{#if physicalOnline}
					<label class="bc-check-pill accent">
						<input
							type="checkbox"
							checked={pinPhysicalCamera}
							onchange={(e) =>
								onTogglePinPhysicalCamera(
									(e.currentTarget as HTMLInputElement).checked,
								)}
						/>
						<span>Pin Physical Camera HUD</span>
					</label>
					<label class="bc-check-pill accent">
						<input
							type="checkbox"
							checked={drivePhysicalFromCockpit}
							onchange={(e) =>
								onToggleDrivePhysical(
									(e.currentTarget as HTMLInputElement).checked,
								)}
						/>
						<span>Cockpit Drives Physical Robot</span>
					</label>
				{:else if status?.simulation?.headless?.running}
					<button
						type="button"
						class="bc-accent-btn"
						onclick={() => {
							onJoinLiveStandbyRoom(standbyRoom, standbyLevel);
							onClose();
						}}
					>
						Watch Live 24/7 Room ({standbyRoom})
					</button>
				{/if}
			</div>

			<!-- Navigation Tabs (All 6 Legacy Body Control Domains) -->
			<div class="bc-tabs" role="tablist">
				{#each BODY_CONTROL_MENUS as item (item.id)}
					<button
						type="button"
						role="tab"
						class="bc-tab"
						class:active={activeSection === item.id}
						aria-selected={activeSection === item.id}
						title={item.description}
						onclick={() => {
							onChangeSection(item.id);
							if (
								(item.id === "calibration" || item.id === "storage") &&
								physicalOnline
							) {
								void loadPhysicalDiagnostics();
							}
						}}
					>
						<span>{item.shortTitle}</span>
						{#if item.physicalOnly && !physicalOnline}
							<span class="bc-hw-tag">P4</span>
						{/if}
					</button>
				{/each}
			</div>

			<!-- Section Content -->
			<div class="bc-body">
				{#if activeSection === "operate"}
					<div class="bc-grid">
						<section class="bc-card">
							<h3>24/7 Unsupervised Standby &amp; Auto-Handover</h3>
							<p class="bc-muted">
								When no physical robot is powered on, Body Control hosts the
								24/7 virtual simulator room automatically. Powering on physical
								hardware parks the simulator immediately and resumes
								{form.standbyDelayInput}s after disconnect.
							</p>
							<div class="bc-kv-row">
								<span>Standby Runner:</span>
								<strong>
									{status?.simulation?.standby?.parked_for_physical
										? "Parked (Physical Robot Online)"
										: status?.simulation?.headless?.running
											? `Running 24/7 (Room: ${standbyRoom})`
											: effectiveRobotId && connectedRobotIds.includes(effectiveRobotId)
												? `Browser Simulator Active (Room: ${standbyRoom})`
												: status?.simulation?.headless?.supported === false
													? "On-Demand Browser Mode (Active while tab is open)"
													: "Stopped"}
								</strong>
							</div>
							<label class="bc-check-row">
								<input
									type="checkbox"
									checked={Boolean(
										status?.simulation?.standby?.auto_standby ?? true,
									)}
									onchange={(e) => {
										const auto_standby = (
											e.currentTarget as HTMLInputElement
										).checked;
										void runAction(
											auto_standby
												? "24/7 auto-standby enabled."
												: "24/7 auto-standby disabled.",
											async () => {
												await client.requestJson("POST", "/api/simulation", {
													op: "set_standby",
													auto_standby,
													resume_now: auto_standby,
												});
											},
										);
									}}
								/>
								<span>Enable 24/7 Unsupervised Standby Simulator</span>
							</label>
							<div class="bc-form-row">
								<label class="bc-field">
									<span>24/7 Room Name</span>
									<input type="text" bind:value={form.standbyRoomInput} />
								</label>
								<label class="bc-field">
									<span>Arena Level</span>
									<select bind:value={form.standbyLevelInput}>
										{#each SIMULATOR_LEVELS as lvl (lvl.id)}
											<option value={lvl.id}>{lvl.name}</option>
										{/each}
									</select>
								</label>
								<label class="bc-field">
									<span>Resume Delay (s)</span>
									<input
										type="number"
										min="0"
										max="300"
										bind:value={form.standbyDelayInput}
									/>
								</label>
							</div>
							<div class="bc-btn-row">
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy}
									onclick={() =>
										runAction("Saved 24/7 standby configuration.", async () => {
											await client.requestJson("POST", "/api/simulation", {
												op: "set_standby",
												mp: "host",
												room: form.standbyRoomInput,
												level: form.standbyLevelInput,
												model: form.standbyModelInput,
												standby_resume_delay_s: Number(form.standbyDelayInput),
											});
										})}
								>
									Save Standby Settings
								</button>
								{#if status?.simulation?.headless?.running}
									<button
										type="button"
										class="bc-ghost-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Paused background simulator.", async () => {
												await client.requestJson("POST", "/api/simulation", {
													op: "stop_headless",
													manual_pause: true,
												});
											})}
									>
										Pause Runner
									</button>
								{:else if !physicalOnline && status?.simulation?.headless?.supported !== false}
									<button
										type="button"
										class="bc-accent-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Started 24/7 background simulator.", async () => {
												await client.requestJson("POST", "/api/simulation", {
													op: "start_headless",
													mp: "host",
													room: form.standbyRoomInput,
													level: form.standbyLevelInput,
												});
											})}
									>
										Start 24/7 Runner Now
									</button>
								{/if}
							</div>
						</section>

						<section class="bc-card">
							<h3>Direct Body Controls &amp; Freestyle Motion</h3>
							<div class="bc-btn-row">
								{#each ["stand", "neutral", "sit", "lay", "wave", "stretch"] as pose (pose)}
									<button
										type="button"
										class="bc-chip"
										disabled={form.busy || !effectiveRobotId}
										onclick={() =>
											runAction(`Queued ${pose}`, async () => {
												await client.requestJson("POST", "/api/intent", {
													robot_id: effectiveRobotId,
													name: pose,
												});
											})}
									>
										{pose}
									</button>
								{/each}
								<button
									type="button"
									class="bc-chip danger"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Released servo outputs.", async () => {
											await client.requestJson("POST", "/api/detach", {
												robot_id: effectiveRobotId,
											});
										})}
								>
									Release Servos
								</button>
							</div>

							<div class="bc-form-row">
								<input
									type="text"
									class="bc-flex-1"
									bind:value={form.freestylePrompt}
									placeholder="Freestyle motion prompt (e.g. Perform a happy curious bow)"
								/>
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy || !effectiveRobotId || !form.freestylePrompt.trim()}
									onclick={() =>
										runAction("Dispatched Freestyle motion.", async () => {
											await client.requestJson("POST", "/api/request-motion", {
												robot_id: effectiveRobotId,
												description: form.freestylePrompt.trim(),
											});
											form.freestylePrompt = "";
										})}
								>
									Run Freestyle
								</button>
							</div>

							<div class="bc-btn-row">
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Self-leveling balance enabled.", async () => {
											await client.requestJson("POST", "/api/balance", {
												robot_id: effectiveRobotId,
												op: "set",
												enabled: true,
											});
										})}
								>
									Balance ON
								</button>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Self-leveling balance disabled.", async () => {
											await client.requestJson("POST", "/api/balance", {
												robot_id: effectiveRobotId,
												op: "set",
												enabled: false,
											});
										})}
								>
									Balance OFF
								</button>
								<label class="bc-inline-num">
									<span>Max deg/s:</span>
									<input
										type="number"
										min="60"
										max="800"
										bind:value={form.jointSpeedDegS}
									/>
								</label>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Updated joint speed limit.", async () => {
											await client.requestJson("POST", "/api/motion-speed", {
												robot_id: effectiveRobotId,
												op: "set",
												joint_speed_limit_deg_s: Number(form.jointSpeedDegS),
											});
										})}
								>
									Apply Speed
								</button>
							</div>
						</section>

						<section class="bc-card bc-span-2">
							<h3>Ainekio OS Message Stream</h3>
							<div class="bc-stream-log">
								{#if (status?.metahuman?.messages ?? []).length === 0}
									<p class="bc-muted">
										Messages between Body Control and Ainekio OS appear here.
									</p>
								{:else}
									{#each status?.metahuman?.messages ?? [] as msg, idx (msg.id ?? idx)}
										<div class="bc-msg-line">
											<strong>{msg.role ?? msg.source ?? "os"}:</strong>
											<span>{msg.text}</span>
										</div>
									{/each}
								{/if}
							</div>
							<form
								class="bc-form-row"
								onsubmit={(e) => {
									e.preventDefault();
									if (!form.mhInput.trim()) return;
									const text = form.mhInput.trim();
									form.mhInput = "";
									void runAction("Sent to Ainekio OS.", async () => {
										await client.requestJson("POST", "/api/metahuman-stream", {
											op: "send",
											text,
										});
									});
								}}
							>
								<input
									type="text"
									class="bc-flex-1"
									bind:value={form.mhInput}
									placeholder="Send operator instruction to Ainekio OS…"
								/>
								<button
									type="submit"
									class="bc-primary-btn"
									disabled={form.busy || !form.mhInput.trim()}
								>
									Send
								</button>
							</form>
						</section>
					</div>
				{:else if activeSection === "camera"}
					<div class="bc-grid">
						<section class="bc-card">
							<h3>Live Robot Camera Feed</h3>
							<div class="bc-cam-box">
								{#if cameraFrameUrl}
									<img
										src={cameraFrameUrl}
										alt="Live robot camera frame"
										class="bc-cam-img"
									/>
								{:else}
									<p class="bc-muted">
										{effectiveRobotId
											? "Enable Camera Stream or click Snapshot to view frames."
											: "No robot connected."}
									</p>
								{/if}
							</div>
							<div class="bc-btn-row">
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Camera stream enabled.", async () => {
											await client.requestJson("POST", "/api/camera", {
												robot_id: effectiveRobotId,
												on: true,
												fps: Number(form.camFps),
												res: form.camRes,
											});
										})}
								>
									Stream ON
								</button>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Camera stream stopped.", async () => {
											await client.requestJson("POST", "/api/camera", {
												robot_id: effectiveRobotId,
												on: false,
												fps: Number(form.camFps),
												res: form.camRes,
											});
										})}
								>
									Stream OFF
								</button>
								<button
									type="button"
									class="bc-accent-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Snapshot requested.", async () => {
											await client.requestJson("POST", "/api/snap", {
												robot_id: effectiveRobotId,
											});
										})}
								>
									Snapshot
								</button>
							</div>
						</section>

						<section class="bc-card">
							<h3>Stream Resolution &amp; Object Recognition</h3>
							<div class="bc-form-row">
								<label class="bc-field">
									<span>Resolution</span>
									<select bind:value={form.camRes}>
										<option value="QVGA">QVGA (320×240)</option>
										<option value="VGA">VGA (640×480)</option>
										<option value="960P">960P (1280×960)</option>
										<option value="FHD">FHD (1920×1080)</option>
									</select>
								</label>
								<label class="bc-field">
									<span>FPS</span>
									<input type="number" min="1" max="30" bind:value={form.camFps} />
								</label>
							</div>

							<label class="bc-check-row">
								<input
									type="checkbox"
									checked={Boolean(status?.recognition?.enabled ?? true)}
									onchange={(e) => {
										const enabled = (
											e.currentTarget as HTMLInputElement
										).checked;
										void runAction(
											enabled
												? "RT-DETRv2 recognition enabled."
												: "Recognition paused.",
											async () => {
												await client.requestJson("POST", "/api/recognition", {
													enabled,
												});
											},
										);
									}}
								/>
								<span>Continuous RT-DETRv2 + Face Recognition</span>
							</label>

							<div class="bc-form-row">
								<input
									type="text"
									class="bc-flex-1"
									bind:value={form.openVocabQuery}
									placeholder="OWLv2 open-vocab target (e.g. red mug, doorway)"
								/>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !form.openVocabQuery.trim()}
									onclick={() =>
										runAction("Updated open-vocabulary target.", async () => {
											await client.requestJson("POST", "/api/vision/target", {
												robot_id: effectiveRobotId,
												op: "set_prompts",
												prompts: [form.openVocabQuery.trim()],
											});
										})}
								>
									Search Target
								</button>
							</div>
						</section>
					</div>
				{:else if activeSection === "audio"}
					<div class="bc-grid">
						<section class="bc-card">
							<h3>Speaker &amp; Speech Destination</h3>
							<div class="bc-form-row">
								<label class="bc-field">
									<span>Ainekio OS Speech Destination</span>
									<select
										bind:value={form.speechTarget}
										onchange={() =>
											runAction("Updated speech destination.", async () => {
												await client.requestJson("POST", "/api/speech-output", {
													playbackTarget: form.speechTarget,
												});
											})}
									>
										<option value="robot">Robot Onboard Speaker</option>
										<option value="computer">Brain Host Computer</option>
									</select>
								</label>
							</div>
							<div class="bc-form-row">
								<label class="bc-field">
									<span>Robot Speaker Volume ({form.speakerVol}%)</span>
									<input
										type="range"
										min="0"
										max="100"
										bind:value={form.speakerVol}
									/>
								</label>
							</div>
							<div class="bc-btn-row">
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Speaker volume updated.", async () => {
											await client.requestJson("POST", "/api/speaker", {
												robot_id: effectiveRobotId,
												volume_percent: Number(form.speakerVol),
											});
										})}
								>
									Apply Volume
								</button>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Played 440 Hz test tone.", async () => {
											await client.requestJson("POST", "/api/speaker-test", {
												robot_id: effectiveRobotId,
												volume_percent: Math.max(1, Number(form.speakerVol)),
											});
										})}
								>
									Test Tone
								</button>
							</div>
						</section>

						<section class="bc-card">
							<h3>Microphone, Wake Word &amp; Body Events</h3>
							<div class="bc-form-row">
								<label class="bc-field">
									<span>Wake Word Model</span>
									<input type="text" bind:value={form.wakeModel} />
								</label>
								<label class="bc-field">
									<span>Threshold</span>
									<input
										type="number"
										step="0.05"
										min="0.1"
										max="0.99"
										bind:value={form.wakeThreshold}
									/>
								</label>
								<label class="bc-field">
									<span>Mic Gain (dB)</span>
									<input
										type="number"
										min="0"
										max="36"
										bind:value={form.micGainDb}
									/>
								</label>
							</div>
							<div class="bc-btn-row">
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Wake word & mic armed.", async () => {
											await client.requestJson("POST", "/api/microphone", {
												robot_id: effectiveRobotId,
												on: true,
												gate: "wake",
												gain_db: Number(form.micGainDb),
											});
											await client.requestJson("POST", "/api/wake", {
												robot_id: effectiveRobotId,
												enabled: true,
												model: form.wakeModel,
												threshold: Number(form.wakeThreshold),
											});
										})}
								>
									Enable Wake Word
								</button>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Always-listening VAD armed.", async () => {
											await client.requestJson("POST", "/api/microphone", {
												robot_id: effectiveRobotId,
												on: true,
												gate: "vad",
												gain_db: Number(form.micGainDb),
											});
										})}
								>
									Open VAD Mic
								</button>
								<button
									type="button"
									class="bc-accent-btn"
									disabled={form.busy || !effectiveRobotId}
									onclick={() =>
										runAction("Triggered Good Morning wake stretch.", async () => {
											await client.requestJson(
												"POST",
												"/api/body-events/good-morning",
												{ robot_id: effectiveRobotId },
											);
										})}
								>
									Good Morning Wake
								</button>
							</div>
						</section>
					</div>
				{:else if activeSection === "calibration"}
					<div class="bc-grid">
						{#if !physicalOnline}
							<section class="bc-card bc-span-2">
								<h3>Physical ESP32-P4 Hardware Required</h3>
								<p class="bc-muted">
									Virtual simulation runs compiled WASM firmware with exact analytic
									joint kinematics. Power on your physical Ainekio robot — Body Control
									will automatically disconnect the simulator, select the physical
									robot, and unlock live 12-joint pulse &amp; 4th-wire ADC calibration.
								</p>
							</section>
						{:else}
							<section class="bc-card">
								<h3>12-Joint &amp; Auto Calibration ({effectiveRobotId})</h3>
								<div class="bc-btn-row">
									<button
										type="button"
										class="bc-primary-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Moved joints to neutral home.", async () => {
												await client.requestJson(
													"POST",
													"/api/calibration/neutral",
													{ robot_id: effectiveRobotId },
												);
											})}
									>
										Move to Neutral
									</button>
									<button
										type="button"
										class="bc-ghost-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Saved calibration to P4 NVS.", async () => {
												await client.requestJson(
													"POST",
													"/api/calibration/save",
													{ robot_id: effectiveRobotId },
												);
											})}
									>
										Save Calibration
									</button>
									<button
										type="button"
										class="bc-accent-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Started auto-calibration.", async () => {
												await client.requestJson(
													"POST",
													"/api/calibration/auto",
													{
														robot_id: effectiveRobotId,
														op: "start",
														mode: "floor",
													},
												);
											})}
									>
										Start Auto-Cal
									</button>
								</div>
								<div class="bc-form-row">
									<label class="bc-field">
										<span>Servo Index (0–11)</span>
										<input
											type="number"
											min="0"
											max="11"
											bind:value={form.servoIdInput}
										/>
									</label>
									<label class="bc-field">
										<span>Target Angle (deg)</span>
										<input
											type="number"
											min="-90"
											max="90"
											step="1"
											bind:value={form.servoDegInput}
										/>
									</label>
									<button
										type="button"
										class="bc-ghost-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Commanded servo angle.", async () => {
												await client.requestJson(
													"POST",
													"/api/calibration/servo",
													{
														robot_id: effectiveRobotId,
														id: Number(form.servoIdInput),
														deg: Number(form.servoDegInput),
													},
												);
											})}
									>
										Set Joint
									</button>
								</div>
							</section>

							<section class="bc-card">
								<h3>4th-Wire Potentiometer Feedback</h3>
								<div class="bc-btn-row">
									<button
										type="button"
										class="bc-ghost-btn"
										disabled={form.busy}
										onclick={loadPhysicalDiagnostics}
									>
										Read P4 Feedback
									</button>
									<button
										type="button"
										class="bc-primary-btn"
										disabled={form.busy}
										onclick={() =>
											runAction("Calibrated 4th-wire endpoints.", async () => {
												await client.requestJson(
													"POST",
													`/api/robot/servo-feedback?robot_id=${encodeURIComponent(effectiveRobotId ?? "")}`,
													{ op: "calibrate" },
												);
											})}
									>
										Calibrate 4th-Wire ADC
									</button>
								</div>
								<pre class="bc-pre">{form.servoFeedbackInfo ? JSON.stringify(form.servoFeedbackInfo, null, 2) : "Click 'Read P4 Feedback' to inspect live ADC curves."}</pre>
							</section>
						{/if}
					</div>
				{:else if activeSection === "storage"}
					<div class="bc-grid">
						{#if !physicalOnline}
							<section class="bc-card bc-span-2">
								<h3>Physical ESP32-P4 Hardware Required</h3>
								<p class="bc-muted">
									Rolling microSD AVI recording and Wi-Fi ESP-IDF OTA partition updates
									apply to physical ESP32-P4 bodies. Power on your robot to manage its
									internal card and firmware.
								</p>
							</section>
						{:else}
							<section class="bc-card">
								<h3>MicroSD Rolling Video Clips</h3>
								<div class="bc-btn-row">
									<button
										type="button"
										class="bc-ghost-btn"
										disabled={form.busy}
										onclick={loadPhysicalDiagnostics}
									>
										Refresh SD List
									</button>
									<button
										type="button"
										class="bc-chip danger"
										disabled={form.busy}
										onclick={() =>
											runAction("Cleared robot SD logs & clips.", async () => {
												await client.requestJson("POST", "/api/storage", {
													robot_id: effectiveRobotId,
													op: "clear",
													confirmed: true,
												});
											})}
									>
										Clear SD Captures
									</button>
								</div>
								<div class="bc-stream-log">
									{#if form.recordingsList.length === 0}
										<p class="bc-muted">No SD recordings listed.</p>
									{:else}
										{#each form.recordingsList as clip, i (clip.name ?? i)}
											<div class="bc-msg-line">
												<strong>{String(clip.name ?? "clip.avi")}</strong>
												<span>{String(clip.bytes ?? "")} bytes</span>
											</div>
										{/each}
									{/if}
								</div>
							</section>

							<section class="bc-card">
								<h3>Wi-Fi ESP32-P4 Firmware OTA</h3>
								<label class="bc-field">
									<span>ESP-IDF Application Binary (.bin)</span>
									<input
										type="file"
										accept=".bin,application/octet-stream"
										onchange={(e) => {
											const files = (e.currentTarget as HTMLInputElement).files;
											form.firmwareFile = files?.[0] ?? null;
										}}
									/>
								</label>
								<div class="bc-btn-row">
									<button
										type="button"
										class="bc-primary-btn"
										disabled={form.busy || !form.firmwareFile || !effectiveRobotId}
										onclick={() =>
											runAction("Uploaded firmware to inactive OTA slot.", async () => {
												if (!form.firmwareFile || !effectiveRobotId) return;
												const buf = await form.firmwareFile.arrayBuffer();
												await client.uploadFirmware(effectiveRobotId, buf);
											})}
									>
										Upload Binary
									</button>
									<button
										type="button"
										class="bc-accent-btn"
										disabled={form.busy || !effectiveRobotId}
										onclick={() =>
											runAction("Activated new OTA partition & rebooting P4.", async () => {
												await client.requestJson(
													"POST",
													`/api/robot/firmware/activate?robot_id=${encodeURIComponent(effectiveRobotId ?? "")}`,
													{ op: "activate" },
												);
											})}
									>
										Activate &amp; Reboot P4
									</button>
								</div>
							</section>
						{/if}
					</div>
				{:else if activeSection === "network"}
					<div class="bc-grid">
						<section class="bc-card">
							<h3>Cloudflare Relay, LAN &amp; Robot Pairing</h3>
							<div class="bc-kv-row">
								<span>Cloudflare /robot URL:</span>
								<code>wss://robot-gateway.ainek.io/robot</code>
							</div>
							<div class="bc-kv-row">
								<span>Body Control API:</span>
								<code>{client.apiUrl}</code>
							</div>
							{#if status?.host_network?.supported}
								<label class="bc-check-row">
									<input
										type="checkbox"
										checked={Boolean(status?.host_network?.hotspot)}
										onchange={(e) => {
											const hotspot = (
												e.currentTarget as HTMLInputElement
											).checked;
											void runAction("Updated host Wi-Fi mode.", async () => {
												await client.requestJson(
													"POST",
													"/api/settings/network",
													{ hotspot },
												);
											});
										}}
									/>
									<span>Dedicated Brain Wi-Fi Hotspot Mode</span>
								</label>
							{/if}

							<div class="bc-form-row">
								<input
									type="text"
									class="bc-flex-1"
									bind:value={form.newTokenRobotId}
									placeholder="Robot ID (e.g. ainekio-01)"
								/>
								<button
									type="button"
									class="bc-primary-btn"
									disabled={form.busy || !form.newTokenRobotId.trim()}
									onclick={() =>
										runAction("Generated pairing token.", async () => {
											const res = await client.requestJson<{ token?: string }>(
												"POST",
												"/api/tokens/generate",
												{ robot_id: form.newTokenRobotId.trim() },
											);
											form.generatedToken = res.token ?? "";
										})}
								>
									Issue Token
								</button>
							</div>
							{#if form.generatedToken}
								<div class="bc-token-box">
									<span>New Token (copy now):</span>
									<code>{form.generatedToken}</code>
								</div>
							{/if}
							<div class="bc-muted">
								Paired IDs: {(status?.token_robot_ids ?? []).join(", ") || "none"}
							</div>
						</section>

						<section class="bc-card">
							<h3>Operator Password &amp; Recent Audit</h3>
							<div class="bc-form-row">
								<input
									type="password"
									placeholder="Current"
									bind:value={form.currentPassword}
								/>
								<input
									type="password"
									placeholder="New password"
									bind:value={form.nextPassword}
								/>
								<input
									type="password"
									placeholder="Confirm"
									bind:value={form.confirmPassword}
								/>
								<button
									type="button"
									class="bc-ghost-btn"
									disabled={
										form.busy ||
										!form.currentPassword ||
										!form.nextPassword ||
										form.nextPassword !== form.confirmPassword
									}
									onclick={() =>
										runAction("Operator password updated.", async () => {
											await client.requestJson(
												"POST",
												"/api/settings/password",
												{
													current_password: form.currentPassword,
													new_password: form.nextPassword,
													confirm_password: form.confirmPassword,
												},
											);
											form.currentPassword = "";
											form.nextPassword = "";
											form.confirmPassword = "";
										})}
								>
									Update
								</button>
							</div>
							<div class="bc-stream-log">
								{#each (status?.audit ?? []).slice(-12).reverse() as entry, i (i)}
									<div class="bc-msg-line">
										<strong>{entry.event ?? "event"}</strong>
										<span>{entry.robot_id ?? ""}</span>
									</div>
								{/each}
							</div>
						</section>
					</div>
				{/if}
			</div>
		{/if}
	</div>
</div>

<style>
	.bc-backdrop {
		position: fixed;
		inset: 0;
		z-index: 95;
		background: rgba(3, 7, 15, 0.62);
		backdrop-filter: blur(6px);
		display: flex;
		align-items: center;
		justify-content: center;
		padding: 16px;
	}
	.bc-window {
		width: min(960px, 96vw);
		max-height: min(86vh, 840px);
		display: flex;
		flex-direction: column;
		background: rgba(9, 15, 26, 0.96);
		border: 1px solid rgba(56, 189, 248, 0.28);
		border-radius: 16px;
		box-shadow: 0 24px 64px rgba(0, 0, 0, 0.65);
		color: #e2e8f0;
		overflow: hidden;
		font-size: 13px;
	}
	.bc-header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		padding: 12px 16px;
		border-bottom: 1px solid rgba(148, 163, 184, 0.16);
		background: rgba(15, 23, 42, 0.75);
	}
	.bc-title-cluster {
		display: flex;
		align-items: center;
		gap: 10px;
	}
	.bc-title-cluster h2 {
		margin: 0;
		font-size: 15px;
		font-weight: 700;
		color: #f8fafc;
	}
	.bc-sub {
		font-size: 11.5px;
		color: #94a3b8;
	}
	.bc-pip {
		width: 10px;
		height: 10px;
		border-radius: 999px;
		background: #64748b;
		flex-shrink: 0;
	}
	.bc-pip.physical {
		background: #22c55e;
		box-shadow: 0 0 10px #22c55e;
	}
	.bc-pip.virtual {
		background: #38bdf8;
		box-shadow: 0 0 10px #38bdf8;
	}
	.bc-header-actions {
		display: flex;
		align-items: center;
		gap: 8px;
	}
	.bc-stop-btn {
		background: #dc2626;
		color: #fff;
		border: 1px solid #f87171;
		border-radius: 8px;
		padding: 5px 12px;
		font-weight: 800;
		letter-spacing: 0.04em;
		cursor: pointer;
	}
	.bc-close-btn {
		background: transparent;
		border: 1px solid rgba(148, 163, 184, 0.25);
		color: #cbd5e1;
		border-radius: 8px;
		padding: 5px;
		cursor: pointer;
		display: inline-flex;
	}
	.bc-banner {
		padding: 7px 16px;
		font-size: 12px;
	}
	.bc-banner.error {
		background: rgba(220, 38, 38, 0.2);
		color: #fca5a5;
		border-bottom: 1px solid rgba(248, 113, 113, 0.3);
	}
	.bc-banner.ok {
		background: rgba(16, 185, 129, 0.16);
		color: #6ee7b7;
		border-bottom: 1px solid rgba(52, 211, 153, 0.25);
	}
	.bc-login-card {
		padding: 18px;
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.bc-help,
	.bc-muted {
		margin: 0;
		font-size: 12px;
		color: #94a3b8;
		line-height: 1.45;
	}
	.bc-status-bar {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 8px;
		padding: 8px 16px;
		background: rgba(15, 23, 42, 0.5);
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
	}
	.bc-inline-select {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		font-size: 12px;
	}
	.bc-inline-select select,
	.bc-field input,
	.bc-field select,
	.bc-form-row input,
	.bc-inline-num input {
		background: rgba(15, 23, 42, 0.9);
		border: 1px solid rgba(148, 163, 184, 0.28);
		color: #f1f5f9;
		border-radius: 7px;
		padding: 5px 8px;
		font-size: 12px;
	}
	.bc-check-pill {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		padding: 4px 10px;
		border-radius: 999px;
		background: rgba(30, 41, 59, 0.75);
		border: 1px solid rgba(148, 163, 184, 0.22);
		font-size: 11.5px;
		cursor: pointer;
	}
	.bc-check-pill.accent {
		border-color: rgba(34, 197, 94, 0.45);
		background: rgba(20, 83, 45, 0.35);
	}
	.bc-tabs {
		display: flex;
		flex-wrap: wrap;
		gap: 4px;
		padding: 8px 16px;
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
	}
	.bc-tab {
		background: rgba(30, 41, 59, 0.55);
		border: 1px solid rgba(148, 163, 184, 0.18);
		color: #cbd5e1;
		border-radius: 8px;
		padding: 6px 11px;
		font-size: 12px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		gap: 5px;
	}
	.bc-tab.active {
		background: rgba(14, 165, 233, 0.22);
		border-color: rgba(56, 189, 248, 0.65);
		color: #38bdf8;
	}
	.bc-hw-tag {
		font-size: 9.5px;
		padding: 1px 4px;
		border-radius: 4px;
		background: rgba(148, 163, 184, 0.18);
		color: #94a3b8;
	}
	.bc-body {
		padding: 14px 16px;
		overflow-y: auto;
		flex: 1;
	}
	.bc-grid {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
		gap: 12px;
	}
	.bc-span-2 {
		grid-column: 1 / -1;
	}
	.bc-card {
		background: rgba(15, 23, 42, 0.62);
		border: 1px solid rgba(148, 163, 184, 0.16);
		border-radius: 12px;
		padding: 12px;
		display: flex;
		flex-direction: column;
		gap: 10px;
	}
	.bc-card h3 {
		margin: 0;
		font-size: 13px;
		font-weight: 700;
		color: #f1f5f9;
	}
	.bc-field {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 11.5px;
		color: #cbd5e1;
		flex: 1;
	}
	.bc-form-row,
	.bc-btn-row,
	.bc-preset-row {
		display: flex;
		flex-wrap: wrap;
		align-items: flex-end;
		gap: 8px;
	}
	.bc-flex-1 {
		flex: 1;
		min-width: 180px;
	}
	.bc-primary-btn {
		background: #0284c7;
		border: 1px solid #38bdf8;
		color: #fff;
		border-radius: 8px;
		padding: 6px 12px;
		font-size: 12px;
		font-weight: 600;
		cursor: pointer;
	}
	.bc-accent-btn {
		background: rgba(16, 185, 129, 0.22);
		border: 1px solid rgba(52, 211, 153, 0.55);
		color: #6ee7b7;
		border-radius: 8px;
		padding: 5px 11px;
		font-size: 12px;
		font-weight: 600;
		cursor: pointer;
	}
	.bc-ghost-btn,
	.bc-chip {
		background: rgba(30, 41, 59, 0.75);
		border: 1px solid rgba(148, 163, 184, 0.26);
		color: #e2e8f0;
		border-radius: 8px;
		padding: 5px 10px;
		font-size: 12px;
		cursor: pointer;
	}
	.bc-chip.active {
		border-color: #38bdf8;
		color: #38bdf8;
	}
	.bc-chip.danger {
		border-color: rgba(248, 113, 113, 0.5);
		color: #fca5a5;
	}
	.bc-primary-btn:disabled,
	.bc-ghost-btn:disabled,
	.bc-accent-btn:disabled,
	.bc-chip:disabled,
	.bc-stop-btn:disabled {
		opacity: 0.45;
		cursor: not-allowed;
	}
	.bc-check-row {
		display: flex;
		align-items: center;
		gap: 8px;
		font-size: 12px;
		cursor: pointer;
	}
	.bc-kv-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		font-size: 12px;
	}
	.bc-inline-num {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 11.5px;
	}
	.bc-inline-num input {
		width: 68px;
	}
	.bc-stream-log {
		max-height: 150px;
		overflow-y: auto;
		background: rgba(2, 6, 23, 0.65);
		border: 1px solid rgba(148, 163, 184, 0.14);
		border-radius: 8px;
		padding: 8px;
		display: flex;
		flex-direction: column;
		gap: 4px;
	}
	.bc-msg-line {
		display: flex;
		gap: 6px;
		font-size: 11.5px;
	}
	.bc-cam-box {
		aspect-ratio: 4 / 3;
		max-height: 240px;
		background: #020617;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.18);
		display: flex;
		align-items: center;
		justify-content: center;
		overflow: hidden;
	}
	.bc-cam-img {
		width: 100%;
		height: 100%;
		object-fit: contain;
	}
	.bc-pre {
		margin: 0;
		max-height: 150px;
		overflow: auto;
		background: rgba(2, 6, 23, 0.7);
		padding: 8px;
		border-radius: 8px;
		font-size: 11px;
	}
	.bc-token-box {
		background: rgba(16, 185, 129, 0.12);
		border: 1px solid rgba(52, 211, 153, 0.35);
		border-radius: 8px;
		padding: 6px 8px;
		font-size: 11.5px;
		display: flex;
		flex-direction: column;
		gap: 3px;
		word-break: break-all;
	}
	.bc-row-end {
		display: flex;
		justify-content: flex-end;
	}
</style>
