<script lang="ts">
import {
	type MultiplayerAccessMode,
	type MultiplayerHostConfigInput,
	type MultiplayerSnapshot,
	generateRoomKey,
	normalizeRoomName,
} from "../multiplayer/index.js";
import type { SimulatorLevelId } from "../sim/contracts";
import { SIMULATOR_LEVELS, getSimulatorLevel } from "../sim/levels";

type Props = {
	readonly snapshot: MultiplayerSnapshot;
	readonly localLevelId: SimulatorLevelId;
	readonly isMobile: boolean;
	readonly onCreateRoom: (
		roomName: string,
		displayName: string,
		hostConfig: MultiplayerHostConfigInput,
	) => void;
	readonly onJoinRoom: (
		roomName: string,
		displayName: string,
		roomKey?: string,
	) => void;
	readonly onLeaveRoom: () => void;
	readonly onSendChat: (text: string) => void;
	readonly onKickPeer: (peerId: string) => void;
	readonly onBanPeer: (peerId: string) => void;
	readonly onUnbanPeer: (peerId: string) => void;
	readonly onUpdateHostConfig: (patch: MultiplayerHostConfigInput) => void;
	readonly onSwitchLevel: (levelId: SimulatorLevelId) => void;
	readonly onClose: () => void;
};

const HOST_PREFS_STORAGE_KEY = "ainekio.sim.mp.hostPrefs.v1";
const VALID_LEVEL_SET = new Set<string>(SIMULATOR_LEVELS.map((l) => l.id));

type SavedHostPrefs = {
	readonly accessMode?: MultiplayerAccessMode;
	readonly maxPeers?: number;
	readonly allowChat?: boolean;
};

function loadHostPrefs(): SavedHostPrefs {
	if (typeof window === "undefined") {
		return {};
	}
	try {
		const raw = window.localStorage.getItem(HOST_PREFS_STORAGE_KEY);
		return raw ? (JSON.parse(raw) as SavedHostPrefs) : {};
	} catch {
		return {};
	}
}

function saveHostPrefs(prefs: SavedHostPrefs): void {
	if (typeof window === "undefined") {
		return;
	}
	try {
		window.localStorage.setItem(HOST_PREFS_STORAGE_KEY, JSON.stringify(prefs));
	} catch {
		// Ignore storage restrictions
	}
}

function initialFormTab(): "create" | "join" {
	if (typeof window === "undefined") {
		return "create";
	}
	const q = new URLSearchParams(window.location.search);
	return q.get("room") ? "join" : "create";
}

function initialRoomFromUrl(): string {
	if (typeof window === "undefined") {
		return "";
	}
	const q = new URLSearchParams(window.location.search);
	return q.get("room") ?? "";
}

const savedPrefs = loadHostPrefs();

const {
	snapshot,
	localLevelId,
	isMobile,
	onCreateRoom,
	onJoinRoom,
	onLeaveRoom,
	onSendChat,
	onKickPeer,
	onBanPeer,
	onUnbanPeer,
	onUpdateHostConfig,
	onSwitchLevel,
	onClose,
}: Props = $props();

const form = $state({
	formTab: initialFormTab(),
	roomInput: initialRoomFromUrl(),
	nameInput: "",
	accessMode: (savedPrefs.accessMode === "open" ||
	savedPrefs.accessMode === "passcode" ||
	savedPrefs.accessMode === "invite-key"
		? savedPrefs.accessMode
		: "invite-key") as MultiplayerAccessMode,
	passcodeInput: "",
	maxPeersInput:
		typeof savedPrefs.maxPeers === "number" ? savedPrefs.maxPeers : 8,
	allowChatInput: savedPrefs.allowChat ?? true,
	startLockedInput: false,
	joinKeyInput: "",
	chatInput: "",
	copiedLink: false,
	showHostKey: false,
	nameInitialized: false,
});

$effect(() => {
	if (!form.nameInitialized && snapshot.displayName) {
		form.nameInput = snapshot.displayName;
		form.nameInitialized = true;
	}
});

$effect(() => {
	if (!form.roomInput && snapshot.roomName) {
		form.roomInput = snapshot.roomName;
	}
});

const normalizedRoom = $derived(normalizeRoomName(form.roomInput));
const passcodeValid = $derived(
	form.accessMode !== "passcode" || form.passcodeInput.trim().length >= 3,
);
const canCreateRoom = $derived(
	normalizedRoom.length >= 3 &&
		passcodeValid &&
		snapshot.status !== "connecting",
);
const canJoinRoom = $derived(
	normalizedRoom.length >= 3 && snapshot.status !== "connecting",
);
const totalPeers = $derived(
	Math.max(snapshot.connectedPeers.length, snapshot.remotePlayers.length) + 1,
);

function randomizeRoomSlug(): void {
	const prefixes = ["rover", "scout", "mesa", "orbit", "forge", "nexus"];
	const pick = prefixes[Math.floor(Math.random() * prefixes.length)] ?? "rover";
	form.roomInput = `${pick}-${generateRoomKey(6)}`;
}

function handleCreate(event?: Event): void {
	event?.preventDefault();
	if (!canCreateRoom) {
		return;
	}
	saveHostPrefs({
		accessMode: form.accessMode,
		maxPeers: form.maxPeersInput,
		allowChat: form.allowChatInput,
	});
	onCreateRoom(normalizedRoom, form.nameInput, {
		accessMode: form.accessMode,
		...(form.accessMode === "passcode"
			? { roomKey: form.passcodeInput.trim() }
			: {}),
		maxPeers: form.maxPeersInput,
		allowChat: form.allowChatInput,
		locked: form.startLockedInput,
	});
}

function handleJoin(event?: Event): void {
	event?.preventDefault();
	if (!canJoinRoom) {
		return;
	}
	const key = form.joinKeyInput.trim();
	onJoinRoom(normalizedRoom, form.nameInput, key.length > 0 ? key : undefined);
}

function handleSendChat(event: Event): void {
	event.preventDefault();
	const text = form.chatInput.trim();
	if (!text) {
		return;
	}
	onSendChat(text);
	form.chatInput = "";
}

async function copyInviteLink(): Promise<void> {
	if (!snapshot.roomName || typeof window === "undefined") {
		return;
	}
	const key = snapshot.roomSettings?.roomKey;
	const hashPart = key ? `#roomKey=${encodeURIComponent(key)}` : "";
	const url = `${window.location.origin}${window.location.pathname}?room=${encodeURIComponent(snapshot.roomName)}${hashPart}`;
	try {
		await navigator.clipboard.writeText(url);
		form.copiedLink = true;
		window.setTimeout(() => {
			form.copiedLink = false;
		}, 2000);
	} catch {
		window.prompt("Copy room invite link:", url);
	}
}

function toggleRoomLock(): void {
	if (!snapshot.roomSettings) {
		return;
	}
	onUpdateHostConfig({ locked: !snapshot.roomSettings.locked });
}

function toggleGuestChat(): void {
	if (!snapshot.roomSettings) {
		return;
	}
	onUpdateHostConfig({ allowChat: !snapshot.roomSettings.allowChat });
}

function rotateInviteKey(): void {
	onUpdateHostConfig({
		accessMode: "invite-key",
		roomKey: generateRoomKey(12),
	});
}

function shortPeer(peerId: string): string {
	return peerId.length > 10 ? `${peerId.slice(0, 6)}…` : peerId;
}

function toValidLevelId(raw: string | undefined): SimulatorLevelId | undefined {
	return raw && VALID_LEVEL_SET.has(raw)
		? (raw as SimulatorLevelId)
		: undefined;
}

function levelShortName(levelId: SimulatorLevelId): string {
	return getSimulatorLevel(levelId).name.split("(")[0]?.trim() || levelId;
}

function roomBadgeLabel(): string {
	const rs = snapshot.roomSettings;
	if (!rs) {
		return "PEER";
	}
	if (rs.locked) {
		return "LOCKED";
	}
	if (rs.accessMode === "passcode") {
		return "PASSCODE";
	}
	if (rs.accessMode === "invite-key") {
		return "INVITE";
	}
	return "PUBLIC";
}
</script>

<div
	class="mp-popover"
	class:mobile={isMobile}
	role="dialog"
	aria-label="Multiplayer Room Menu"
	data-testid="multiplayer-popover"
>
	<div class="mp-head">
		<div class="mp-title-wrap">
			<span class="mp-eyebrow">MULTIPLAYER ROOMS</span>
			<span
				class="mp-status-pill"
				class:connected={snapshot.status === "connected"}
				class:connecting={snapshot.status === "connecting"}
				class:error={snapshot.status === "error"}
			>
				{#if snapshot.status === "connected"}
					{snapshot.mode === "host" ? "HOSTING" : "CONNECTED"}
				{:else if snapshot.status === "connecting"}
					CONNECTING…
				{:else if snapshot.status === "error"}
					ERROR
				{:else}
					OFFLINE
				{/if}
			</span>
		</div>
		<button
			type="button"
			class="mp-close"
			aria-label="Close multiplayer menu"
			onclick={onClose}
		>
			✕
		</button>
	</div>

	{#if snapshot.status === "connected"}
		<div class="mp-room-banner">
			<div class="mp-room-meta">
				<div class="mp-room-title-row">
					<strong data-testid="mp-room-name">{snapshot.roomName}</strong>
					{#if snapshot.mode === "host"}
						<span
							class="mp-access-tag"
							class:locked={Boolean(snapshot.roomSettings?.locked)}
							data-testid="mp-access-badge"
						>
							{roomBadgeLabel()}
						</span>
					{/if}
				</div>
				<span>
					{#if snapshot.roomSettings}
						{totalPeers} / {snapshot.roomSettings.maxPeers + 1} peers
					{:else}
						{totalPeers} {totalPeers === 1 ? "peer" : "peers"} online
					{/if}
				</span>
			</div>
			<button
				type="button"
				class="mp-mini-btn primary"
				data-testid="mp-copy-invite"
				title={snapshot.roomSettings?.roomKey
					? "Copy invite link with embedded room key"
					: "Copy room invite link"}
				onclick={copyInviteLink}
			>
				{form.copiedLink ? "Copied!" : "Copy Link"}
			</button>
		</div>

		{#if snapshot.mode === "host" && snapshot.roomSettings}
			<div class="mp-host-controls" data-testid="mp-host-controls">
				<div class="mp-host-btn-row">
					<button
						type="button"
						class="mp-chip-btn"
						class:warn={snapshot.roomSettings.locked}
						data-testid="mp-toggle-lock"
						title={snapshot.roomSettings.locked
							? "Unlock room so new peers can join"
							: "Lock room to block all new incoming connections"}
						onclick={toggleRoomLock}
					>
						{snapshot.roomSettings.locked ? "🔒 Locked" : "🔓 Open Gate"}
					</button>
					<button
						type="button"
						class="mp-chip-btn"
						class:muted={!snapshot.roomSettings.allowChat}
						data-testid="mp-toggle-chat"
						title={snapshot.roomSettings.allowChat
							? "Mute guest chat messages"
							: "Unmute guest chat messages"}
						onclick={toggleGuestChat}
					>
						{snapshot.roomSettings.allowChat ? "💬 Chat On" : "🔇 Chat Off"}
					</button>
					{#if snapshot.roomSettings.accessMode === "invite-key"}
						<button
							type="button"
							class="mp-chip-btn"
							data-testid="mp-rotate-key"
							title="Generate a new invite key (invalidates previously shared links)"
							onclick={rotateInviteKey}
						>
							↻ New Key
						</button>
					{/if}
				</div>
				{#if snapshot.roomSettings.roomKey}
					<div class="mp-key-row">
						<span class="mp-key-label">
							{snapshot.roomSettings.accessMode === "passcode"
								? "PIN:"
								: "Key:"}
						</span>
						<code class="mp-key-code" data-testid="mp-room-key">
							{form.showHostKey ? snapshot.roomSettings.roomKey : "••••••••"}
						</code>
						<button
							type="button"
							class="mp-link-btn"
							onclick={() => (form.showHostKey = !form.showHostKey)}
						>
							{form.showHostKey ? "Hide" : "Show"}
						</button>
					</div>
				{/if}
			</div>
		{/if}

		<div class="mp-section">
			<div class="mp-section-label">PEERS IN ROOM</div>
			<ul class="mp-peer-list" data-testid="mp-peer-list">
				<li class="mp-peer-item self">
					<span class="mp-peer-name">
						{snapshot.displayName || "You"} <small>(you)</small>
					</span>
					<span class="mp-peer-badge">
						{snapshot.mode === "host" ? "HOST" : "LOCAL"}
					</span>
				</li>
				{#each snapshot.remotePlayers as remote (remote.peerId)}
					{@const remoteLvl = toValidLevelId(remote.pose.levelId)}
					<li class="mp-peer-item" data-testid="mp-peer-row">
						<span class="mp-peer-name" title={remote.peerId}>
							{remote.pose.displayName || shortPeer(remote.peerId)}
						</span>
						<div class="mp-peer-tags">
							<span
								class="mp-peer-badge"
								class:robot={Boolean(remote.pose.robotModel)}
							>
								{remote.pose.robotModel
									? remote.pose.robotModel.toUpperCase()
									: "PLAYER"}
							</span>
							{#if remoteLvl && remoteLvl !== localLevelId}
								<button
									type="button"
									class="mp-world-jump"
									title={`Switch to ${levelShortName(remoteLvl)}`}
									onclick={() => onSwitchLevel(remoteLvl)}
								>
									→ {levelShortName(remoteLvl)}
								</button>
							{/if}
							{#if snapshot.mode === "host"}
								<button
									type="button"
									class="mp-mod-btn"
									data-testid="mp-kick-peer"
									title="Kick peer from room"
									onclick={() => onKickPeer(remote.peerId)}
								>
									Kick
								</button>
								<button
									type="button"
									class="mp-mod-btn danger"
									data-testid="mp-ban-peer"
									title="Ban this peer ID for the session"
									onclick={() => onBanPeer(remote.peerId)}
								>
									Ban
								</button>
							{/if}
						</div>
					</li>
				{/each}
			</ul>
			{#if snapshot.remotePlayers.length === 0}
				<p class="mp-hint">
					{#if snapshot.roomSettings?.accessMode === "invite-key"}
						Click <strong>Copy Link</strong> to invite friends — uninvited room scanners are blocked automatically.
					{:else if snapshot.roomSettings?.accessMode === "passcode"}
						Share the room name and PIN (or <strong>Copy Link</strong>) so invited peers can join.
					{:else}
						Share the room name or invite link so friends can join with their robot or from game.megameal.
					{/if}
				</p>
			{/if}
			{#if snapshot.mode === "host" && snapshot.bannedPeers.length > 0}
				<div class="mp-banned-box" data-testid="mp-banned-list">
					<span class="mp-banned-label">
						Blocked ({snapshot.bannedPeers.length}):
					</span>
					<div class="mp-banned-chips">
						{#each snapshot.bannedPeers as bannedId (bannedId)}
							<button
								type="button"
								class="mp-unban-chip"
								title={`Unban ${bannedId}`}
								onclick={() => onUnbanPeer(bannedId)}
							>
								{shortPeer(bannedId)} ✕
							</button>
						{/each}
					</div>
				</div>
			{/if}
		</div>

		<div class="mp-section">
			<div class="mp-section-label">ROOM CHAT</div>
			<div class="mp-chat-feed" data-testid="mp-chat-feed">
				{#if snapshot.chatMessages.length === 0}
					<p class="mp-chat-empty">No messages yet.</p>
				{:else}
					{#each snapshot.chatMessages.slice(-20) as msg (msg.id)}
						<p class="mp-chat-line">
							<strong>
								{msg.senderId === snapshot.localPeerId
									? snapshot.displayName || "You"
									: msg.senderName || shortPeer(msg.senderId)}:
							</strong>
							<span>{msg.text}</span>
						</p>
					{/each}
				{/if}
			</div>
			<form class="mp-chat-form" onsubmit={handleSendChat}>
				<input
					type="text"
					class="mp-input"
					data-testid="mp-chat-input"
					bind:value={form.chatInput}
					maxlength="200"
					placeholder="Say something..."
				/>
				<button
					type="submit"
					class="mp-mini-btn primary"
					data-testid="mp-chat-send"
					disabled={form.chatInput.trim().length === 0}
				>
					Send
				</button>
			</form>
		</div>

		<button
			type="button"
			class="mp-leave-btn"
			data-testid="mp-leave-btn"
			onclick={onLeaveRoom}
		>
			{snapshot.mode === "host" ? "Close Room" : "Leave Room"}
		</button>
	{:else}
		<div class="mp-mode-tabs" role="tablist" aria-label="Room Mode">
			<button
				type="button"
				role="tab"
				aria-selected={form.formTab === "create"}
				class="mp-tab-btn"
				class:active={form.formTab === "create"}
				data-testid="mp-tab-create"
				onclick={() => (form.formTab = "create")}
			>
				Create Room
			</button>
			<button
				type="button"
				role="tab"
				aria-selected={form.formTab === "join"}
				class="mp-tab-btn"
				class:active={form.formTab === "join"}
				data-testid="mp-tab-join"
				onclick={() => (form.formTab = "join")}
			>
				Join Room
			</button>
		</div>

		{#if form.formTab === "create"}
			<form class="mp-form" onsubmit={handleCreate}>
				<label class="mp-field">
					<span>Callsign (optional)</span>
					<input
						type="text"
						class="mp-input"
						data-testid="mp-name-input"
						bind:value={form.nameInput}
						maxlength="24"
						placeholder="e.g. Rover-1"
					/>
				</label>

				<div class="mp-field">
					<div class="mp-field-head">
						<label for="mp-create-room-name">Room name (3+ chars)</label>
						<button
							type="button"
							class="mp-link-btn"
							data-testid="mp-random-room"
							title="Generate a random unguessable room name"
							onclick={randomizeRoomSlug}
						>
							Randomize
						</button>
					</div>
					<input
						id="mp-create-room-name"
						type="text"
						class="mp-input"
						data-testid="mp-room-input"
						bind:value={form.roomInput}
						minlength="3"
						maxlength="40"
						placeholder="e.g. rover-bay-7k4m"
					/>
				</div>

				<div class="mp-config-card" data-testid="mp-room-config">
					<div class="mp-section-label">ROOM SECURITY &amp; LIMITS</div>

					<div class="mp-field">
						<span>Access control</span>
						<div class="mp-seg-3" role="radiogroup" aria-label="Room Access Mode">
							<button
								type="button"
								class="mp-seg-btn"
								class:active={form.accessMode === "invite-key"}
								data-testid="mp-access-invite"
								title="Generates a secret key in Copy Link — blocks bots and uninvited room scanners"
								onclick={() => (form.accessMode = "invite-key")}
							>
								Invite Link
							</button>
							<button
								type="button"
								class="mp-seg-btn"
								class:active={form.accessMode === "passcode"}
								data-testid="mp-access-passcode"
								title="Require guests to enter a custom PIN or passcode"
								onclick={() => (form.accessMode = "passcode")}
							>
								Passcode
							</button>
							<button
								type="button"
								class="mp-seg-btn"
								class:active={form.accessMode === "open"}
								data-testid="mp-access-open"
								title="Open room (compatible with game.megameal without a key)"
								onclick={() => (form.accessMode = "open")}
							>
								Public
							</button>
						</div>
					</div>

					{#if form.accessMode === "passcode"}
						<label class="mp-field">
							<span>Room PIN / Passcode (3+ chars)</span>
							<input
								type="text"
								class="mp-input"
								data-testid="mp-passcode-input"
								bind:value={form.passcodeInput}
								minlength="3"
								maxlength="32"
								placeholder="Enter room passcode..."
							/>
						</label>
					{/if}

					<div class="mp-config-grid">
						<label class="mp-field">
							<span>Max guests</span>
							<select
								class="mp-select"
								data-testid="mp-max-peers-select"
								bind:value={form.maxPeersInput}
							>
								<option value={2}>2 guests</option>
								<option value={4}>4 guests</option>
								<option value={8}>8 guests</option>
								<option value={12}>12 guests</option>
								<option value={16}>16 guests</option>
							</select>
						</label>

						<div class="mp-field">
							<span>Guest chat</span>
							<button
								type="button"
								class="mp-toggle-pill"
								class:on={form.allowChatInput}
								data-testid="mp-create-chat-toggle"
								onclick={() => (form.allowChatInput = !form.allowChatInput)}
							>
								{form.allowChatInput ? "Enabled" : "Muted"}
							</button>
						</div>
					</div>

					<label class="mp-check-row">
						<input
							type="checkbox"
							data-testid="mp-start-locked"
							bind:checked={form.startLockedInput}
						/>
						<span>Start room locked (unlock when ready)</span>
					</label>
				</div>

				<button
					type="submit"
					class="mp-action-btn primary full"
					data-testid="mp-create-btn"
					disabled={!canCreateRoom}
				>
					{snapshot.status === "connecting" && snapshot.mode === "host"
						? "Creating…"
						: "Create Room"}
				</button>
			</form>
		{:else}
			<form class="mp-form" onsubmit={handleJoin}>
				<label class="mp-field">
					<span>Callsign (optional)</span>
					<input
						type="text"
						class="mp-input"
						data-testid="mp-name-input"
						bind:value={form.nameInput}
						maxlength="24"
						placeholder="e.g. Rover-1"
					/>
				</label>
				<label class="mp-field">
					<span>Room name (3+ chars)</span>
					<input
						type="text"
						class="mp-input"
						data-testid="mp-room-input"
						bind:value={form.roomInput}
						minlength="3"
						maxlength="40"
						placeholder="e.g. ainekio-lab"
					/>
				</label>
				<label class="mp-field">
					<span>Passcode / Invite key (if protected)</span>
					<input
						type="password"
						class="mp-input"
						data-testid="mp-join-key-input"
						bind:value={form.joinKeyInput}
						maxlength="48"
						placeholder="Leave blank for public rooms"
					/>
				</label>
				<button
					type="submit"
					class="mp-action-btn primary full"
					data-testid="mp-join-btn"
					disabled={!canJoinRoom}
				>
					{snapshot.status === "connecting" && snapshot.mode === "client"
						? "Joining…"
						: "Join Room"}
				</button>
			</form>
		{/if}

		<p class="mp-hint">
			{#if form.formTab === "create" && form.accessMode === "invite-key"}
				Protected with an auto-generated invite key — only people with your <strong>Copy Link</strong> can enter.
			{:else if form.formTab === "create" && form.accessMode === "passcode"}
				Guests must enter your room PIN or use your invite link to connect.
			{:else}
				Peer-to-peer WebRTC rooms. Public mode supports keyless cross-play with game.megameal.
			{/if}
		</p>
	{/if}

	{#if snapshot.error}
		<p class="mp-error" data-testid="mp-error">{snapshot.error}</p>
	{/if}
</div>

<style>
	.mp-popover {
		position: absolute;
		top: calc(100% + 8px);
		right: 0;
		width: 328px;
		max-height: min(82vh, 620px);
		overflow-y: auto;
		scrollbar-width: thin;
		scrollbar-color: rgba(148, 163, 184, 0.32) transparent;
		padding: 12px;
		border-radius: 12px;
		background: rgba(9, 14, 26, 0.96);
		border: 1px solid rgba(56, 189, 248, 0.34);
		box-shadow: 0 18px 44px rgba(0, 0, 0, 0.62);
		backdrop-filter: blur(14px);
		display: flex;
		flex-direction: column;
		gap: 10px;
		z-index: 35;
		color: #e2e8f0;
	}
	.mp-popover.mobile {
		position: fixed;
		top: max(50px, calc(env(safe-area-inset-top) + 46px));
		left: max(8px, env(safe-area-inset-left));
		right: max(8px, env(safe-area-inset-right));
		width: auto;
		max-height: calc(100dvh - 114px - env(safe-area-inset-bottom));
	}
	.mp-popover.mobile .mp-input,
	.mp-popover.mobile .mp-select {
		font-size: 16px;
	}
	.mp-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
	}
	.mp-title-wrap {
		display: flex;
		align-items: center;
		gap: 8px;
	}
	.mp-eyebrow {
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.08em;
		color: #94a3b8;
	}
	.mp-status-pill {
		font-size: 9px;
		font-weight: 700;
		letter-spacing: 0.06em;
		padding: 2px 7px;
		border-radius: 999px;
		border: 1px solid rgba(148, 163, 184, 0.28);
		color: #94a3b8;
	}
	.mp-status-pill.connected {
		border-color: rgba(34, 197, 94, 0.5);
		background: rgba(21, 128, 61, 0.28);
		color: #86efac;
	}
	.mp-status-pill.connecting {
		border-color: rgba(56, 189, 248, 0.45);
		background: rgba(14, 116, 144, 0.25);
		color: #7dd3fc;
	}
	.mp-status-pill.error {
		border-color: rgba(248, 113, 113, 0.45);
		background: rgba(127, 29, 29, 0.35);
		color: #fca5a5;
	}
	.mp-close {
		border: none;
		background: transparent;
		color: #94a3b8;
		font-size: 13px;
		cursor: pointer;
		padding: 2px 5px;
		border-radius: 6px;
	}
	.mp-close:hover {
		color: #f8fafc;
		background: rgba(148, 163, 184, 0.16);
	}
	.mp-mode-tabs {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 4px;
		padding: 3px;
		border-radius: 8px;
		background: rgba(4, 8, 16, 0.78);
		border: 1px solid rgba(148, 163, 184, 0.18);
	}
	.mp-tab-btn {
		height: 28px;
		border: none;
		border-radius: 6px;
		background: transparent;
		color: #94a3b8;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
	}
	.mp-tab-btn.active {
		background: rgba(14, 116, 144, 0.48);
		color: #f0f9ff;
		box-shadow: inset 0 0 0 1px rgba(56, 189, 248, 0.42);
	}
	.mp-room-banner {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 8px 10px;
		border-radius: 9px;
		background: rgba(15, 23, 42, 0.85);
		border: 1px solid rgba(56, 189, 248, 0.24);
	}
	.mp-room-meta {
		display: flex;
		flex-direction: column;
		gap: 2px;
		min-width: 0;
	}
	.mp-room-title-row {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
	}
	.mp-room-meta strong {
		font-size: 13px;
		color: #f8fafc;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.mp-room-meta > span {
		font-size: 11px;
		color: #7dd3fc;
	}
	.mp-access-tag {
		font-size: 9px;
		font-weight: 700;
		letter-spacing: 0.05em;
		padding: 1px 6px;
		border-radius: 999px;
		background: rgba(14, 165, 233, 0.2);
		border: 1px solid rgba(56, 189, 248, 0.35);
		color: #bae6fd;
		flex-shrink: 0;
	}
	.mp-access-tag.locked {
		background: rgba(180, 83, 9, 0.32);
		border-color: rgba(251, 191, 36, 0.5);
		color: #fde68a;
	}
	.mp-host-controls {
		display: flex;
		flex-direction: column;
		gap: 6px;
		padding: 7px 8px;
		border-radius: 8px;
		background: rgba(15, 23, 42, 0.62);
		border: 1px solid rgba(148, 163, 184, 0.18);
	}
	.mp-host-btn-row {
		display: flex;
		flex-wrap: wrap;
		gap: 5px;
	}
	.mp-chip-btn {
		flex: 1 1 auto;
		height: 26px;
		padding: 0 8px;
		border-radius: 6px;
		border: 1px solid rgba(148, 163, 184, 0.26);
		background: rgba(30, 41, 59, 0.8);
		color: #e2e8f0;
		font-size: 10.5px;
		font-weight: 600;
		cursor: pointer;
	}
	.mp-chip-btn.warn {
		border-color: rgba(251, 191, 36, 0.55);
		background: rgba(146, 64, 14, 0.42);
		color: #fef3c7;
	}
	.mp-chip-btn.muted {
		border-color: rgba(248, 113, 113, 0.4);
		background: rgba(127, 29, 29, 0.3);
		color: #fecaca;
	}
	.mp-key-row {
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 11px;
	}
	.mp-key-label {
		color: #94a3b8;
	}
	.mp-key-code {
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		font-size: 11px;
		padding: 1px 6px;
		border-radius: 4px;
		background: rgba(4, 8, 16, 0.78);
		color: #7dd3fc;
		flex: 1;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.mp-link-btn {
		border: none;
		background: transparent;
		color: #38bdf8;
		font-size: 10.5px;
		font-weight: 600;
		padding: 0 2px;
		cursor: pointer;
	}
	.mp-link-btn:hover {
		text-decoration: underline;
	}
	.mp-section {
		display: flex;
		flex-direction: column;
		gap: 6px;
	}
	.mp-section-label {
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.07em;
		color: #94a3b8;
	}
	.mp-peer-list {
		list-style: none;
		margin: 0;
		padding: 0;
		display: flex;
		flex-direction: column;
		gap: 5px;
		max-height: 128px;
		overflow-y: auto;
	}
	.mp-peer-item {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 6px;
		padding: 5px 8px;
		border-radius: 7px;
		background: rgba(15, 23, 42, 0.65);
		font-size: 11px;
	}
	.mp-peer-item.self {
		border: 1px solid rgba(56, 189, 248, 0.2);
	}
	.mp-peer-name {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		color: #e2e8f0;
		min-width: 0;
	}
	.mp-peer-name small {
		color: #94a3b8;
	}
	.mp-peer-tags {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		flex-shrink: 0;
	}
	.mp-peer-badge {
		font-size: 9px;
		font-weight: 700;
		padding: 2px 6px;
		border-radius: 999px;
		background: rgba(148, 163, 184, 0.16);
		color: #cbd5e1;
	}
	.mp-peer-badge.robot {
		background: rgba(14, 165, 233, 0.22);
		color: #7dd3fc;
	}
	.mp-world-jump {
		font-size: 9px;
		font-weight: 600;
		padding: 2px 6px;
		border-radius: 6px;
		border: 1px solid rgba(56, 189, 248, 0.35);
		background: rgba(14, 116, 144, 0.25);
		color: #bae6fd;
		cursor: pointer;
	}
	.mp-mod-btn {
		font-size: 9.5px;
		font-weight: 700;
		padding: 2px 6px;
		border-radius: 5px;
		border: 1px solid rgba(251, 191, 36, 0.42);
		background: rgba(120, 53, 15, 0.38);
		color: #fde68a;
		cursor: pointer;
	}
	.mp-mod-btn.danger {
		border-color: rgba(248, 113, 113, 0.48);
		background: rgba(127, 29, 29, 0.45);
		color: #fecaca;
	}
	.mp-banned-box {
		display: flex;
		align-items: center;
		flex-wrap: wrap;
		gap: 5px;
		padding-top: 2px;
		font-size: 10px;
	}
	.mp-banned-label {
		color: #fca5a5;
		font-weight: 600;
	}
	.mp-banned-chips {
		display: flex;
		flex-wrap: wrap;
		gap: 4px;
	}
	.mp-unban-chip {
		font-size: 9.5px;
		padding: 1px 6px;
		border-radius: 999px;
		border: 1px solid rgba(248, 113, 113, 0.35);
		background: rgba(127, 29, 29, 0.28);
		color: #fecaca;
		cursor: pointer;
	}
	.mp-chat-feed {
		max-height: 108px;
		overflow-y: auto;
		padding: 7px 8px;
		border-radius: 8px;
		background: rgba(4, 8, 16, 0.72);
		border: 1px solid rgba(148, 163, 184, 0.16);
		display: flex;
		flex-direction: column;
		gap: 4px;
	}
	.mp-chat-empty {
		margin: 0;
		font-size: 11px;
		color: #64748b;
	}
	.mp-chat-line {
		margin: 0;
		font-size: 11px;
		line-height: 1.35;
		overflow-wrap: anywhere;
	}
	.mp-chat-line strong {
		color: #7dd3fc;
		margin-right: 4px;
	}
	.mp-chat-form {
		display: flex;
		gap: 6px;
	}
	.mp-form {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.mp-field {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 11px;
		color: #cbd5e1;
	}
	.mp-field-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 6px;
	}
	.mp-config-card {
		display: flex;
		flex-direction: column;
		gap: 8px;
		padding: 9px;
		border-radius: 9px;
		background: rgba(15, 23, 42, 0.62);
		border: 1px solid rgba(56, 189, 248, 0.18);
	}
	.mp-seg-3 {
		display: grid;
		grid-template-columns: repeat(3, 1fr);
		gap: 4px;
		padding: 2px;
		border-radius: 7px;
		background: rgba(4, 8, 16, 0.82);
		border: 1px solid rgba(148, 163, 184, 0.2);
	}
	.mp-seg-btn {
		height: 26px;
		border: none;
		border-radius: 5px;
		background: transparent;
		color: #94a3b8;
		font-size: 10.5px;
		font-weight: 600;
		cursor: pointer;
		padding: 0 4px;
	}
	.mp-seg-btn.active {
		background: rgba(14, 116, 144, 0.55);
		color: #f0f9ff;
		box-shadow: inset 0 0 0 1px rgba(56, 189, 248, 0.45);
	}
	.mp-config-grid {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 8px;
	}
	.mp-input,
	.mp-select {
		width: 100%;
		min-width: 0;
		box-sizing: border-box;
		height: 32px;
		padding: 0 9px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.26);
		background: rgba(4, 8, 16, 0.82);
		color: #f8fafc;
		font-size: 12px;
	}
	.mp-input:focus,
	.mp-select:focus {
		outline: none;
		border-color: rgba(56, 189, 248, 0.65);
	}
	.mp-toggle-pill {
		height: 32px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.26);
		background: rgba(30, 41, 59, 0.72);
		color: #94a3b8;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
	}
	.mp-toggle-pill.on {
		border-color: rgba(34, 197, 94, 0.45);
		background: rgba(21, 128, 61, 0.28);
		color: #bbf7d0;
	}
	.mp-check-row {
		display: flex;
		align-items: center;
		gap: 7px;
		font-size: 11px;
		color: #cbd5e1;
		cursor: pointer;
	}
	.mp-action-btn,
	.mp-mini-btn,
	.mp-leave-btn {
		height: 32px;
		padding: 0 10px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.26);
		background: rgba(30, 41, 59, 0.85);
		color: #e2e8f0;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
	}
	.mp-action-btn.full {
		width: 100%;
	}
	.mp-action-btn.primary,
	.mp-mini-btn.primary {
		border-color: rgba(56, 189, 248, 0.5);
		background: rgba(14, 116, 144, 0.52);
		color: #e0f2fe;
	}
	.mp-action-btn:disabled,
	.mp-mini-btn:disabled {
		opacity: 0.45;
		cursor: not-allowed;
	}
	.mp-leave-btn {
		border-color: rgba(248, 113, 113, 0.42);
		background: rgba(127, 29, 29, 0.35);
		color: #fecaca;
	}
	.mp-hint {
		margin: 0;
		font-size: 11px;
		line-height: 1.4;
		color: #94a3b8;
	}
	.mp-error {
		margin: 0;
		padding: 7px 9px;
		border-radius: 7px;
		background: rgba(127, 29, 29, 0.35);
		border: 1px solid rgba(248, 113, 113, 0.4);
		color: #fecaca;
		font-size: 11px;
		overflow-wrap: anywhere;
	}
</style>
