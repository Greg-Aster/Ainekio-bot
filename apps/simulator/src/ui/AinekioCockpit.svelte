<script lang="ts">
import type {
	HudWorkspaceController,
	HudWorkspaceSnapshot,
} from "@ainekio/engine/modules/ui";
import { onMount } from "svelte";
import {
	BODY_CONTROL_MENUS,
	type BodyControlSectionId,
	type BodyControlStatusSnapshot,
	BodyControlWebClient,
	isBodyControlOperatorEntrypoint,
	isVirtualBodyEntry,
	selectPreferredBodyRobotId,
} from "../sim/bodyControlClient";
import {
	type LocomotionEngineMode,
	ROBOT_MODEL_CATALOG,
	type RobotModelId,
	SIM_FACE_HEIGHT,
	SIM_FACE_WIDTH,
	type SimulatorCameraMode,
	type SimulatorLevelId,
	type SimulatorUiSnapshot,
	V2_FACE_EXPRESSIONS,
	decodeBodyControlPairingCode,
	getRobotModelDescriptor,
	normalizeBodyControlUrl,
} from "../sim/contracts";
import {
	GamepadPoller,
	type GamepadProfile,
	computeGamepadWalkSpeed,
	pulseGamepadRumble,
} from "../sim/gamepadInput";
import {
	SIMULATOR_DOCS_URL,
	SIMULATOR_GITHUB_BOT_URL,
	SIMULATOR_GITHUB_ENGINE_URL,
	SIMULATOR_HUD_PANELS,
	SIMULATOR_HUD_PRESETS,
	type SimulatorPanelId,
	createSimulatorHudWorkspace,
	faceIconForExpression,
	poseIconForMotion,
} from "../sim/hudLayout";
import { SIMULATOR_LEVELS } from "../sim/levels";
import {
	AinekioSimulatorController,
	type WalkGaitMode,
} from "../sim/simulatorController";
import BodyControlDrawer from "./BodyControlDrawer.svelte";
import HudIcon from "./HudIcon.svelte";
import MultiplayerMenu from "./MultiplayerMenu.svelte";

type Props = {
	readonly operatorMode?: boolean;
};

const { operatorMode = false }: Props = $props();
const isOperatorMode = $derived(
	Boolean(operatorMode) || isBodyControlOperatorEntrypoint(),
);

type MobileTab = "drive" | "poses" | "servos" | "sandbox" | "none";

const defaultHudSnap: HudWorkspaceSnapshot<SimulatorPanelId> = {
	hudVisible: true,
	showLabels: false,
	labelMode: "icons",
	menuOpen: false,
	openPanels: {
		drive: true,
		poses: true,
		vision: false,
		telemetry: false,
		sandbox: false,
		comms: true,
	},
	unreadCounts: {
		drive: 0,
		poses: 0,
		vision: 0,
		telemetry: 0,
		sandbox: 0,
		comms: 0,
	},
	activePresetId: "default",
};

const ui = $state<{
	snapshot: SimulatorUiSnapshot;
	hud: HudWorkspaceSnapshot<SimulatorPanelId>;
	gait: WalkGaitMode;
	speed: number;
	balanceEnabled: boolean;
	isMobile: boolean;
	mobileTab: MobileTab;
	showConnectModal: boolean;
	showAchievementsModal: boolean;
	showAudioMenu: boolean;
	showMultiplayerMenu: boolean;
	mpSeenChatCount: number;
	commsInput: string;
	bcUrl: string;
	bcRobotId: string;
	bcToken: string;
	bcAutoReconnect: boolean;
	bcPairingCode: string;
	bcPairingError: string;
	rolloutLabel: string;
	joyX: number;
	joyY: number;
	joyDragging: boolean;
	gamepadProfile: GamepadProfile | null;
	mobileCommsExpanded: boolean;
	showBodyControlDrawer: boolean;
	bcActiveSection: BodyControlSectionId;
	bcAuthenticated: boolean;
	bcStatus: BodyControlStatusSnapshot | null;
	bcSelectedRobotId: string | null;
	pinPhysicalCamera: boolean;
	drivePhysicalFromCockpit: boolean;
	bcCameraFrameUrl: string | null;
	bcStandbyRoomKey: string;
	bcSessionProbing: boolean;
	gateApiUrl: string;
	gatePassword: string;
	gateBusy: boolean;
	gateError: string;
}>({
	snapshot: {
		ready: false,
		loadingMessage: "Initializing MuJoCo WASM + Neural Gait & Neural Pose...",
		robotModel: "v2",
		levelId: "v2_lab",
		cameraMode: "follow",
		engineMode: "neural",
		neuralGaitModelId: "microduck-v22-pure-turn-p4",
		neuralPoseModelId: "neural-pose-v9-studya",
		neuralMotions: [],
		control: {
			mode: "standalone",
			url: "ws://127.0.0.1:8790/robot",
			robotId: "ainekio-v2-sim",
			connected: false,
			epoch: null,
		},
		micActive: false,
		micSupported: false,
		audio: {
			enabled: true,
			unlocked: false,
			playing: false,
			musicVolume: 0.16,
			ambienceVolume: 0.45,
			sfxVolume: 0.8,
			footstepsEnabled: true,
			activeTrackLabel: "Portal Deck",
		},
		multiplayer: {
			enabled: true,
			mode: "idle",
			status: "idle",
			displayName: "",
			connectedPeers: [],
			bannedPeers: [],
			remotePlayers: [],
			chatMessages: [],
			logs: [],
		},
		interactions: {
			achievements: [],
			unlockedCount: 0,
			totalCount: 0,
			humansRescuedCount: 0,
			humansTotalCount: 0,
			rescuedSurvivorIds: [],
			destroyButtonPressed: false,
			plantWatered: false,
			waterSpillActive: false,
			shortCircuitActive: false,
		},
		commsMessages: [],
		lastCommandLog: "Booting simulator...",
		availableClips: [
			"stand",
			"neutral",
			"sit",
			"lay",
			"wave",
			"bow",
			"stretch",
			"shake",
			"dance",
		],
	},
	hud: defaultHudSnap,
	gait: "walk",
	speed: 100,
	balanceEnabled: true,
	isMobile: false,
	mobileTab: "drive",
	showConnectModal: false,
	showAchievementsModal: false,
	showAudioMenu: false,
	showMultiplayerMenu: false,
	mpSeenChatCount: 0,
	commsInput: "",
	bcUrl: "ws://127.0.0.1:8790/robot",
	bcRobotId: "ainekio-v2-sim",
	bcToken: "",
	bcAutoReconnect: true,
	bcPairingCode: "",
	bcPairingError: "",
	rolloutLabel: "ainekio_v2_rollout",
	joyX: 0,
	joyY: 0,
	joyDragging: false,
	gamepadProfile: null,
	mobileCommsExpanded: false,
	showBodyControlDrawer: false,
	bcActiveSection: "operate",
	bcAuthenticated: false,
	bcStatus: null,
	bcSelectedRobotId: null,
	pinPhysicalCamera: false,
	drivePhysicalFromCockpit: false,
	bcCameraFrameUrl: null,
	bcStandbyRoomKey: "",
	bcSessionProbing: true,
	gateApiUrl: "",
	gatePassword: "",
	gateBusy: false,
	gateError: "",
});

const bcClient = new BodyControlWebClient();
ui.gateApiUrl = bcClient.apiUrl;
let prevPhysicalOnline = false;
let simulatorStarted = false;
let simulatorEngineReady = false;
let autoJoinedStandbyOnce = false;
let autoPairingInFlight = false;

let viewportEl: HTMLDivElement | undefined;
let faceCanvasEl: HTMLCanvasElement | undefined;
let joystickEl: HTMLDivElement | undefined;
let controller: AinekioSimulatorController | undefined;
let hudWorkspace: HudWorkspaceController<SimulatorPanelId> | undefined;
let lastWalkDispatchMs = 0;

const ROBOT_DRIVE_CODES = new Set([
	"KeyW",
	"KeyS",
	"KeyA",
	"KeyD",
	"KeyQ",
	"KeyE",
	"ArrowUp",
	"ArrowDown",
	"ArrowLeft",
	"ArrowRight",
]);
const ROTORCRAFT_VERTICAL_CODES = new Set([
	"Space",
	"KeyR",
	"PageUp",
	"KeyC",
	"KeyF",
	"PageDown",
]);
const heldDriveKeys = new Set<string>();
let heldVerticalHudAxis = $state(0);
let keyboardDriving = false;
let keyboardLeaseTimer: number | undefined;

function isRotorcraftModel(id: RobotModelId): boolean {
	return id === "ingenuity" || id === "crazyflie2";
}

function clearKeyboardLeaseTimer(): void {
	if (keyboardLeaseTimer !== undefined) {
		window.clearInterval(keyboardLeaseTimer);
		keyboardLeaseTimer = undefined;
	}
}

function dispatchKeyboardDrive(): void {
	if (
		!ui.snapshot.ready ||
		ui.snapshot.cameraMode === "orbit" ||
		ui.joyDragging
	) {
		if (keyboardDriving) {
			keyboardDriving = false;
			clearKeyboardLeaseTimer();
			if (!ui.joyDragging) {
				ui.joyX = 0;
				ui.joyY = 0;
			}
			controller?.sendStop(false);
		}
		return;
	}

	const fwdAxis =
		(heldDriveKeys.has("KeyW") || heldDriveKeys.has("ArrowUp") ? 1 : 0) -
		(heldDriveKeys.has("KeyS") || heldDriveKeys.has("ArrowDown") ? 1 : 0);
	const steerAxis =
		(heldDriveKeys.has("KeyA") || heldDriveKeys.has("ArrowLeft") ? 1 : 0) -
		(heldDriveKeys.has("KeyD") || heldDriveKeys.has("ArrowRight") ? 1 : 0);
	const strafeKeyAxis =
		(heldDriveKeys.has("KeyQ") ? 1 : 0) - (heldDriveKeys.has("KeyE") ? 1 : 0);
	const keyVertAxis = isRotorcraftModel(ui.snapshot.robotModel)
		? (heldDriveKeys.has("Space") ||
			heldDriveKeys.has("KeyR") ||
			heldDriveKeys.has("PageUp")
				? 1
				: 0) -
			(heldDriveKeys.has("KeyC") ||
			heldDriveKeys.has("KeyF") ||
			heldDriveKeys.has("PageDown")
				? 1
				: 0)
		: 0;
	const vertAxis = Math.max(
		-1,
		Math.min(1, keyVertAxis !== 0 ? keyVertAxis : heldVerticalHudAxis),
	);

	if (
		fwdAxis === 0 &&
		steerAxis === 0 &&
		strafeKeyAxis === 0 &&
		vertAxis === 0
	) {
		if (keyboardDriving) {
			keyboardDriving = false;
			clearKeyboardLeaseTimer();
			ui.joyX = 0;
			ui.joyY = 0;
			controller?.sendStop(false);
		}
		return;
	}

	keyboardDriving = true;
	const rawX = -(steerAxis !== 0 ? steerAxis : strafeKeyAxis);
	const rawY = -fwdAxis;
	const mag = Math.hypot(rawX, rawY);
	ui.joyX = mag > 1 ? rawX / mag : rawX;
	ui.joyY = mag > 1 ? rawY / mag : rawY;

	const forward = fwdAxis * 100;
	const vertical = vertAxis * 100;
	if (ui.gait === "crab") {
		const lateral = (steerAxis !== 0 ? steerAxis : strafeKeyAxis) * 100;
		controller?.sendWalkCommand({
			forward,
			turn: 0,
			lateral,
			vertical,
			speed: Math.min(100, ui.speed),
			gait: "crab",
		});
	} else if (
		strafeKeyAxis !== 0 &&
		fwdAxis === 0 &&
		steerAxis === 0 &&
		vertAxis === 0 &&
		ui.snapshot.engineMode === "native"
	) {
		controller?.sendWalkCommand({
			forward: 0,
			turn: 0,
			lateral: strafeKeyAxis * 100,
			speed: Math.min(100, ui.speed),
			gait: "crab",
		});
	} else {
		controller?.sendWalkCommand({
			forward,
			turn: steerAxis * 100,
			lateral: strafeKeyAxis * 100,
			vertical,
			speed: ui.speed,
			gait: ui.gait,
		});
	}

	if (keyboardLeaseTimer === undefined) {
		keyboardLeaseTimer = window.setInterval(() => {
			if (keyboardDriving) {
				dispatchKeyboardDrive();
			}
		}, 400);
	}
}

function releaseAllKeyboardDrive(sendStop = true): void {
	heldDriveKeys.clear();
	heldVerticalHudAxis = 0;
	clearKeyboardLeaseTimer();
	if (keyboardDriving) {
		keyboardDriving = false;
		if (!ui.joyDragging) {
			ui.joyX = 0;
			ui.joyY = 0;
		}
		if (sendStop) {
			controller?.sendStop(false);
		}
	}
}

function startEngineOnce(): void {
	if (simulatorStarted || !controller) return;
	simulatorStarted = true;
	const activeCtrl = controller;
	void activeCtrl.start().then(() => {
		simulatorEngineReady = true;
		activeCtrl.setCameraMode("follow");
		activeCtrl.focusRobot();
		void ensureOnlineSimulatedBody();
	});
}

function paintFaceToHud(width: number, height: number, rgba: Uint8Array): void {
	if (!faceCanvasEl || width !== SIM_FACE_WIDTH || height !== SIM_FACE_HEIGHT) {
		return;
	}
	const ctx = faceCanvasEl.getContext("2d");
	if (!ctx) {
		return;
	}
	const img = ctx.createImageData(width, height);
	img.data.set(rgba);
	ctx.putImageData(img, 0, 0);
}

function repaintCachedFace(): void {
	requestAnimationFrame(() => {
		const cached = controller?.getLastFaceFrame();
		if (cached) {
			paintFaceToHud(cached.width, cached.height, cached.rgba);
		}
	});
}

function scrollCommsToBottom(): void {
	requestAnimationFrame(() => {
		const el = document.querySelector<HTMLElement>(
			'[data-testid="comms-messages"]',
		);
		if (el) {
			el.scrollTop = el.scrollHeight;
		}
	});
}

onMount(() => {
	if (!viewportEl) {
		return;
	}

	const workspace = createSimulatorHudWorkspace();
	hudWorkspace = workspace;
	ui.hud = workspace.snapshot();
	const unsubHud = workspace.subscribe((nextHud) => {
		const wasVisionOpen = ui.hud.hudVisible && ui.hud.openPanels.vision;
		const wasCommsOpen = ui.hud.hudVisible && ui.hud.openPanels.comms;
		ui.hud = nextHud;
		if (!wasVisionOpen && nextHud.hudVisible && nextHud.openPanels.vision) {
			repaintCachedFace();
		}
		if (!wasCommsOpen && nextHud.hudVisible && nextHud.openPanels.comms) {
			scrollCommsToBottom();
		}
	});

	const mobileQuery = window.matchMedia(
		"(max-width: 900px), ((max-height: 520px) and (pointer: coarse))",
	);
	const syncMobileLayout = () => {
		const nextMobile = mobileQuery.matches;
		if (ui.isMobile !== nextMobile) {
			ui.isMobile = nextMobile;
			repaintCachedFace();
		}
	};
	ui.isMobile = mobileQuery.matches;
	mobileQuery.addEventListener("change", syncMobileLayout);

	const ctrl = new AinekioSimulatorController(viewportEl, {
		onSnapshot: (snap) => {
			const prevLen = ui.snapshot.commsMessages.length;
			const prevBannerId = ui.snapshot.interactions.activeBanner?.id;
			const nextBanner = snap.interactions.activeBanner;
			ui.snapshot = snap;
			if (nextBanner && nextBanner.id !== prevBannerId && ui.gamepadProfile) {
				const pads =
					typeof navigator.getGamepads === "function"
						? navigator.getGamepads()
						: null;
				if (nextBanner.kind === "hazard") {
					pulseGamepadRumble(pads, 250, 0.72, 0.55);
				} else if (nextBanner.kind === "achievement") {
					pulseGamepadRumble(pads, 125, 0.36, 0.2);
				}
			}
			if (ui.showMultiplayerMenu) {
				ui.mpSeenChatCount = snap.multiplayer.chatMessages.length;
			}
			workspace.notifyActivity("comms", snap.commsMessages.length);
			if (
				(ui.isMobile || ui.hud.hudVisible) &&
				ui.hud.openPanels.comms &&
				snap.commsMessages.length > prevLen
			) {
				scrollCommsToBottom();
			}
		},
		onFaceRgba: (w, h, rgba) => {
			paintFaceToHud(w, h, rgba);
		},
	});
	controller = ctrl;
	const savedBc = ctrl.getSavedBodyControlSettings();
	ui.bcUrl = savedBc.url;
	ui.bcRobotId = savedBc.robotId;
	ui.bcAutoReconnect = savedBc.autoReconnect;
	if (savedBc.token) {
		ui.bcToken = savedBc.token;
	}

	// Expose clean debug hook for browser verification & power users
	(
		window as unknown as {
			__ainekioSim?: {
				getSnapshot: () => SimulatorUiSnapshot;
				getHudSnapshot: () => HudWorkspaceSnapshot<SimulatorPanelId>;
				controller: AinekioSimulatorController;
				hud: HudWorkspaceController<SimulatorPanelId>;
			};
		}
	).__ainekioSim = {
		getSnapshot: () => $state.snapshot(ui.snapshot),
		getHudSnapshot: () => $state.snapshot(ui.hud),
		controller: ctrl,
		hud: workspace,
	};

	if (!isOperatorMode) {
		ui.bcSessionProbing = false;
		startEngineOnce();
	}

	const isEditableTarget = (target: EventTarget | null): boolean => {
		const el = target as HTMLElement | null;
		if (!el) {
			return false;
		}
		return (
			el.tagName === "INPUT" ||
			el.tagName === "TEXTAREA" ||
			el.tagName === "SELECT" ||
			el.isContentEditable
		);
	};

	const onDocumentPointerDown = (event: PointerEvent) => {
		const target = event.target as HTMLElement | null;
		if (!target) {
			return;
		}
		if (ui.hud.menuOpen && !target.closest(".hamburger-wrap")) {
			workspace.setMenuOpen(false);
		}
		if (ui.showAudioMenu && !target.closest(".audio-control")) {
			ui.showAudioMenu = false;
		}
		if (
			ui.showMultiplayerMenu &&
			!target.closest(".mp-control, .mp-popover, .mp-mobile-btn")
		) {
			ui.showMultiplayerMenu = false;
		}
	};

	const onWindowKeyDown = (event: KeyboardEvent) => {
		if (event.key === "Escape") {
			if (ui.hud.menuOpen) {
				workspace.setMenuOpen(false);
			}
			ui.showAudioMenu = false;
			ui.showMultiplayerMenu = false;
			ui.showConnectModal = false;
			ui.showAchievementsModal = false;
			ui.showBodyControlDrawer = false;
			return;
		}
		if (
			event.metaKey ||
			event.ctrlKey ||
			event.altKey ||
			ui.showConnectModal ||
			ui.showBodyControlDrawer ||
			(isOperatorMode && !ui.bcAuthenticated) ||
			isEditableTarget(event.target)
		) {
			return;
		}
		const isVertCode =
			isRotorcraftModel(ui.snapshot.robotModel) &&
			ROTORCRAFT_VERTICAL_CODES.has(event.code);
		if (
			ui.snapshot.cameraMode === "orbit" ||
			(!ROBOT_DRIVE_CODES.has(event.code) && !isVertCode)
		) {
			return;
		}
		if (
			event.code.startsWith("Arrow") ||
			(isVertCode &&
				(event.code === "Space" ||
					event.code === "PageUp" ||
					event.code === "PageDown"))
		) {
			event.preventDefault();
		}
		if (!heldDriveKeys.has(event.code)) {
			heldDriveKeys.add(event.code);
			dispatchKeyboardDrive();
		}
	};

	const onWindowKeyUp = (event: KeyboardEvent) => {
		if (!heldDriveKeys.has(event.code)) {
			return;
		}
		heldDriveKeys.delete(event.code);
		dispatchKeyboardDrive();
	};

	const onWindowBlur = () => {
		releaseAllKeyboardDrive(true);
	};

	const onVisibilityChange = () => {
		if (document.hidden) {
			releaseAllKeyboardDrive(true);
		}
	};

	const onAudioUnlockGesture = (event: Event) => {
		const target = event.target as HTMLElement | null;
		if (target?.closest?.('[data-testid="audio-toggle"]')) {
			return;
		}
		if (
			!ui.snapshot.audio.unlocked ||
			(ui.snapshot.audio.enabled && !ui.snapshot.audio.playing)
		) {
			ctrl.unlockAudio();
		}
	};

	const gestureEvents = [
		"pointerdown",
		"pointerup",
		"click",
		"keydown",
		"touchend",
	] as const;
	for (const evName of gestureEvents) {
		window.addEventListener(evName, onAudioUnlockGesture, {
			capture: true,
			passive: true,
		});
	}
	document.addEventListener("pointerdown", onDocumentPointerDown);
	window.addEventListener("keydown", onWindowKeyDown);
	window.addEventListener("keyup", onWindowKeyUp);
	window.addEventListener("blur", onWindowBlur);
	document.addEventListener("visibilitychange", onVisibilityChange);

	// ---- Native HTML5 Gamepad (PS4 DualShock 4 / PS5 DualSense / Xbox / Switch) Loop ----
	const gamepadPoller = new GamepadPoller();
	let gamepadDriving = false;
	let lastGamepadWalkMs = 0;
	let lastGamepadTickMs = performance.now();
	let gamepadRafId = 0;

	const onGamepadDisconnected = () => {
		const pads =
			typeof navigator.getGamepads === "function"
				? navigator.getGamepads()
				: null;
		const stillHasPad = Boolean(pads?.some((p) => p?.connected));
		if (!stillHasPad) {
			ui.gamepadProfile = null;
			gamepadPoller.reset();
			if (gamepadDriving) {
				gamepadDriving = false;
				if (!ui.joyDragging && !keyboardDriving) {
					ui.joyX = 0;
					ui.joyY = 0;
				}
				ctrl.sendStop(false);
			}
		}
	};
	window.addEventListener("gamepaddisconnected", onGamepadDisconnected);

	const tickGamepad = (nowMs: number) => {
		const dtSec = Math.min(
			0.1,
			Math.max(0.001, (nowMs - lastGamepadTickMs) / 1000),
		);
		lastGamepadTickMs = nowMs;

		const pads =
			typeof navigator.getGamepads === "function"
				? navigator.getGamepads()
				: null;
		const frame = gamepadPoller.poll(pads);

		if (!frame) {
			if (ui.gamepadProfile !== null) {
				ui.gamepadProfile = null;
			}
			if (gamepadDriving) {
				gamepadDriving = false;
				if (!ui.joyDragging && !keyboardDriving) {
					ui.joyX = 0;
					ui.joyY = 0;
				}
				ctrl.sendStop(false);
			}
			gamepadRafId = window.requestAnimationFrame(tickGamepad);
			return;
		}

		if (
			ui.gamepadProfile?.index !== frame.profile.index ||
			ui.gamepadProfile?.rawId !== frame.profile.rawId
		) {
			ui.gamepadProfile = frame.profile;
			pulseGamepadRumble(pads, 85, 0.25, 0.15);
		}

		// Right Stick smoothly orbits / looks around in Follow & Orbit modes
		if (Math.abs(frame.rightX) > 0.01 || Math.abs(frame.rightY) > 0.01) {
			ctrl.rotateCameraFromGamepad(frame.rightX, frame.rightY, dtSec);
		}

		if (ui.snapshot.ready && !ui.showConnectModal) {
			for (const btn of frame.justPressed) {
				if (btn === "south") {
					ctrl.sendClipOrPosture("stand");
				} else if (btn === "east") {
					if (gamepadDriving) {
						gamepadDriving = false;
						ui.joyX = 0;
						ui.joyY = 0;
						ctrl.sendStop(true);
					} else {
						ctrl.sendClipOrPosture("sit");
					}
				} else if (btn === "west") {
					ctrl.sendClipOrPosture("wave");
				} else if (btn === "north") {
					const order: readonly SimulatorCameraMode[] = [
						"follow",
						"orbit",
						"robot-pov",
					];
					const idx = order.indexOf(ui.snapshot.cameraMode);
					const nextCam = order[(idx + 1) % order.length] ?? "follow";
					setCamera(nextCam);
				} else if (btn === "r3") {
					ctrl.focusRobot();
				} else if (btn === "options") {
					ctrl.resetPose();
				} else if (btn === "share") {
					const models = ROBOT_MODEL_CATALOG.map((m) => m.id);
					const mIdx = models.indexOf(ui.snapshot.robotModel);
					const nextModel = models[(mIdx + 1) % models.length] ?? "v2";
					void ctrl.setRobotModel(nextModel);
				} else if (btn === "dpadLeft" || btn === "dpadRight") {
					const gaits: readonly WalkGaitMode[] = ["walk", "trot", "crab"];
					const gIdx = gaits.indexOf(ui.gait);
					const step = btn === "dpadRight" ? 1 : gaits.length - 1;
					ui.gait = gaits[(gIdx + step) % gaits.length] ?? "walk";
					ctrl.playUiSfx("soft");
				} else if (btn === "dpadUp") {
					ctrl.sendClipOrPosture("dance");
				} else if (btn === "dpadDown") {
					ctrl.sendClipOrPosture("bow");
				}
			}

			const bumperLat =
				(frame.pressed.l1 ? 100 : 0) + (frame.pressed.r1 ? -100 : 0);
			const triggerVert = isRotorcraftModel(ui.snapshot.robotModel)
				? Math.round((frame.r2 - frame.l2) * 100)
				: 0;
			const stickMag = Math.hypot(frame.leftX, frame.leftY);
			if (stickMag > 0.01 || bumperLat !== 0 || Math.abs(triggerVert) >= 8) {
				if (!ui.joyDragging) {
					ui.joyX = frame.leftX;
					ui.joyY = frame.leftY;
				}
				if (!gamepadDriving || nowMs - lastGamepadWalkMs >= 80) {
					lastGamepadWalkMs = nowMs;
					const fwd = Math.round(-frame.leftY * 100);
					const steer = Math.round(-frame.leftX * 100);
					const forceCrab =
						ui.gait === "crab" ||
						(bumperLat !== 0 && ui.snapshot.engineMode !== "neural");
					const gait: WalkGaitMode = forceCrab ? "crab" : ui.gait;
					const speed = isRotorcraftModel(ui.snapshot.robotModel)
						? ui.speed
						: computeGamepadWalkSpeed(
								ui.speed,
								frame.l2,
								frame.r2,
								gait === "crab",
							);
					const lateral =
						ui.gait === "crab"
							? bumperLat !== 0
								? bumperLat
								: steer
							: bumperLat;
					const turn =
						ui.gait === "crab" ? (bumperLat !== 0 ? steer : 0) : steer;
					ctrl.sendWalkCommand({
						forward: fwd,
						turn,
						lateral,
						vertical: triggerVert,
						speed,
						gait,
					});
				}
				gamepadDriving = true;
			} else if (gamepadDriving) {
				gamepadDriving = false;
				if (!ui.joyDragging && !keyboardDriving) {
					ui.joyX = 0;
					ui.joyY = 0;
				}
				ctrl.sendStop(false);
			}
		}

		gamepadRafId = window.requestAnimationFrame(tickGamepad);
	};
	gamepadRafId = window.requestAnimationFrame(tickGamepad);

	let bcDisposed = false;
	let bcCameraLoopActive = false;

	const pollBcStatus = async () => {
		if (bcDisposed || !ui.bcAuthenticated) return;
		try {
			const snap = await bcClient.getStatus();
			if (bcDisposed) return;
			ui.bcStatus = snap;
			const nextRobot = selectPreferredBodyRobotId(snap, ui.bcSelectedRobotId);
			ui.bcSelectedRobotId = nextRobot;
			const entry = nextRobot ? snap.robots?.[nextRobot] : null;
			const isPhys = Boolean(
				nextRobot && entry?.connected && !isVirtualBodyEntry(nextRobot, entry),
			);
			if (isPhys && !prevPhysicalOnline) {
				ui.pinPhysicalCamera = true;
				ui.drivePhysicalFromCockpit = true;
				if (ui.snapshot.control.connected || ui.snapshot.control.reconnecting) {
					ctrl.disconnectBodyControl(true);
				}
			} else if (!isPhys && prevPhysicalOnline) {
				ui.pinPhysicalCamera = false;
				ui.drivePhysicalFromCockpit = false;
				autoJoinedStandbyOnce = false;
			}
			prevPhysicalOnline = isPhys;
			void ensureOnlineSimulatedBody();
		} catch {
			if (!bcClient.isAuthenticated) {
				ui.bcAuthenticated = false;
				ui.bcStatus = null;
			}
		}
	};

	const runBcCameraLoop = async () => {
		if (bcCameraLoopActive) return;
		bcCameraLoopActive = true;
		let lastCounter: number | null = null;
		while (!bcDisposed) {
			const wantCam =
				ui.bcAuthenticated &&
				Boolean(ui.bcSelectedRobotId) &&
				(ui.pinPhysicalCamera ||
					(ui.showBodyControlDrawer && ui.bcActiveSection === "camera"));
			if (!wantCam || !ui.bcSelectedRobotId) {
				lastCounter = null;
				await new Promise((r) => window.setTimeout(r, 400));
				continue;
			}
			try {
				const res = await bcClient.fetchCameraFrame(
					ui.bcSelectedRobotId,
					lastCounter,
				);
				if (bcDisposed) break;
				if (res) {
					lastCounter = res.counter;
					const nextUrl = URL.createObjectURL(res.blob);
					const oldUrl = ui.bcCameraFrameUrl;
					ui.bcCameraFrameUrl = nextUrl;
					if (oldUrl) URL.revokeObjectURL(oldUrl);
				}
			} catch {
				await new Promise((r) => window.setTimeout(r, 800));
			}
		}
		bcCameraLoopActive = false;
	};

	if (isOperatorMode) {
		void bcClient.probeSession().then(async (ok) => {
			if (bcDisposed) return;
			ui.bcAuthenticated = ok;
			ui.bcSessionProbing = false;
			if (ok) {
				startEngineOnce();
				await pollBcStatus();
			}
		});
		if (window.location.hash.includes("bc=open")) {
			ui.showBodyControlDrawer = true;
		}
		void runBcCameraLoop();
	}
	const bcStatusTimer = window.setInterval(() => {
		if (isOperatorMode && !document.hidden && ui.bcAuthenticated) {
			void pollBcStatus();
		}
	}, 2000);

	return () => {
		bcDisposed = true;
		window.clearInterval(bcStatusTimer);
		if (ui.bcCameraFrameUrl) {
			URL.revokeObjectURL(ui.bcCameraFrameUrl);
			ui.bcCameraFrameUrl = null;
		}
		window.cancelAnimationFrame(gamepadRafId);
		window.removeEventListener("gamepaddisconnected", onGamepadDisconnected);
		unsubHud();
		mobileQuery.removeEventListener("change", syncMobileLayout);
		releaseAllKeyboardDrive(false);
		for (const evName of gestureEvents) {
			window.removeEventListener(evName, onAudioUnlockGesture, {
				capture: true,
			});
		}
		document.removeEventListener("pointerdown", onDocumentPointerDown);
		window.removeEventListener("keydown", onWindowKeyDown);
		window.removeEventListener("keyup", onWindowKeyUp);
		window.removeEventListener("blur", onWindowBlur);
		document.removeEventListener("visibilitychange", onVisibilityChange);
		ctrl.dispose();
		controller = undefined;
		hudWorkspace = undefined;
	};
});

function handleRobotChange(event: Event): void {
	const selectEl = event.currentTarget as HTMLSelectElement;
	const value = selectEl.value as RobotModelId;
	releaseAllKeyboardDrive(false);
	selectEl.blur();
	void controller?.setRobotModel(value);
}

function handleLevelChange(event: Event): void {
	const selectEl = event.currentTarget as HTMLSelectElement;
	const value = selectEl.value as SimulatorLevelId;
	releaseAllKeyboardDrive(false);
	selectEl.blur();
	void controller?.setLevel(value);
}

function formatMobileLevelName(name: string): string {
	const base = name.split("(")[0]?.trim();
	return base && base.length > 0 ? base : name;
}

function toggleHamburgerMenu(): void {
	const next = !ui.hud.menuOpen;
	hudWorkspace?.setMenuOpen(next);
	if (next) {
		ui.showAudioMenu = false;
		ui.showMultiplayerMenu = false;
	}
}

function toggleMultiplayerMenu(): void {
	ui.showMultiplayerMenu = !ui.showMultiplayerMenu;
	if (ui.showMultiplayerMenu) {
		ui.showAudioMenu = false;
		hudWorkspace?.setMenuOpen(false);
		ui.mpSeenChatCount = ui.snapshot.multiplayer.chatMessages.length;
	}
}

function togglePanel(panelId: SimulatorPanelId): void {
	hudWorkspace?.togglePanel(panelId);
}

function closePanel(panelId: SimulatorPanelId): void {
	hudWorkspace?.setPanelOpen(panelId, false);
}

function toggleCommsFeed(): void {
	hudWorkspace?.togglePanel("comms");
}

function handleCommsSubmit(event: Event): void {
	event.preventDefault();
	const text = ui.commsInput.trim();
	if (!text) {
		return;
	}
	controller?.sendCommsText(text);
	ui.commsInput = "";
}

const mpUnreadChat = $derived(
	Math.max(0, ui.snapshot.multiplayer.chatMessages.length - ui.mpSeenChatCount),
);
const commsUnreadCount = $derived(ui.hud.unreadCounts.comms ?? 0);
const mpPeerTotal = $derived(
	Math.max(
		ui.snapshot.multiplayer.connectedPeers.length,
		ui.snapshot.multiplayer.remotePlayers.length,
	) + 1,
);

function setCamera(mode: SimulatorCameraMode): void {
	if (mode === "orbit") {
		releaseAllKeyboardDrive(true);
	}
	controller?.setCameraMode(mode);
}

function setEngine(mode: LocomotionEngineMode): void {
	releaseAllKeyboardDrive(false);
	controller?.setEngineMode(mode);
}

function handleAudioToggle(): void {
	const audio = ui.snapshot.audio;
	if (!audio.unlocked) {
		controller?.setAudioEnabled(true);
		return;
	}
	controller?.setAudioEnabled(!audio.enabled);
}

function sendWalkFromJoystick(nx: number, ny: number, force = false): void {
	const now = performance.now();
	if (!force && now - lastWalkDispatchMs < 90) {
		return;
	}
	lastWalkDispatchMs = now;
	const forward = Math.round(-ny * 100);
	const steer = Math.round(-nx * 100);
	const vertical = isRotorcraftModel(ui.snapshot.robotModel)
		? heldVerticalHudAxis * 100
		: 0;
	if (ui.gait === "crab") {
		controller?.sendWalkCommand({
			forward,
			turn: 0,
			lateral: steer,
			vertical,
			speed: Math.min(100, ui.speed),
			gait: "crab",
		});
	} else {
		controller?.sendWalkCommand({
			forward,
			turn: steer,
			vertical,
			speed: ui.speed,
			gait: ui.gait,
		});
	}
}

function updateJoystickPointer(event: PointerEvent, force = false): void {
	if (!joystickEl) {
		return;
	}
	const rect = joystickEl.getBoundingClientRect();
	const cx = rect.left + rect.width / 2;
	const cy = rect.top + rect.height / 2;
	const radius = rect.width * 0.42;
	let dx = (event.clientX - cx) / radius;
	let dy = (event.clientY - cy) / radius;
	const mag = Math.hypot(dx, dy);
	if (mag > 1) {
		dx /= mag;
		dy /= mag;
	}
	ui.joyX = dx;
	ui.joyY = dy;
	sendWalkFromJoystick(dx, dy, force);
}

function onJoystickDown(event: PointerEvent): void {
	if (!ui.snapshot.ready) {
		return;
	}
	ui.joyDragging = true;
	try {
		(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
	} catch {
		// Ignore synthetic or non-capturable pointers
	}
	updateJoystickPointer(event, true);
}

function onJoystickMove(event: PointerEvent): void {
	if (!ui.joyDragging) {
		return;
	}
	updateJoystickPointer(event, false);
}

function onJoystickUp(event: PointerEvent): void {
	if (!ui.joyDragging) {
		return;
	}
	ui.joyDragging = false;
	const el = event.currentTarget as HTMLElement;
	try {
		if (el.hasPointerCapture(event.pointerId)) {
			el.releasePointerCapture(event.pointerId);
		}
	} catch {
		// Firefox may auto-release capture before pointerup/pointercancel
	}
	ui.joyX = 0;
	ui.joyY = 0;
	if (heldVerticalHudAxis !== 0) {
		dispatchKeyboardDrive();
	} else {
		controller?.sendStop(false);
	}
}

function startDroneAltitudeHold(dir: 1 | -1, event?: PointerEvent): void {
	if (!ui.snapshot.ready || !isRotorcraftModel(ui.snapshot.robotModel)) {
		return;
	}
	if (event) {
		try {
			(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
		} catch {
			// ignore synthetic pointers
		}
	}
	heldVerticalHudAxis = dir;
	if (ui.joyDragging) {
		sendWalkFromJoystick(ui.joyX, ui.joyY, true);
	} else {
		dispatchKeyboardDrive();
	}
}

function stopDroneAltitudeHold(event?: PointerEvent): void {
	if (event) {
		const el = event.currentTarget as HTMLElement;
		try {
			if (el.hasPointerCapture(event.pointerId)) {
				el.releasePointerCapture(event.pointerId);
			}
		} catch {
			// ignore
		}
	}
	if (heldVerticalHudAxis === 0) {
		return;
	}
	heldVerticalHudAxis = 0;
	if (ui.joyDragging) {
		sendWalkFromJoystick(ui.joyX, ui.joyY, true);
	} else {
		dispatchKeyboardDrive();
	}
}

function triggerSandboxPush(kind: "+X" | "+Y" | "-Y" | "shake"): void {
	const mKg = Math.max(0.025, activeRobot.massKg);
	const hM = Math.max(0.06, activeRobot.spawnZ);
	const weightN = mKg * 9.81;
	const durMs = Math.round(
		Math.max(240, Math.min(900, 780 * Math.sqrt(hM / 9.81))),
	);
	if (kind === "shake") {
		const fLift = weightN * 1.72;
		const tShake = weightN * hM * 0.25;
		controller?.applyWrench(
			[0, 0, fLift],
			[tShake, -tShake * 0.8, tShake * 0.5],
			Math.max(420, durMs),
			"Pick Up & Shake",
		);
		return;
	}
	const fPush = Math.max(weightN * 1.25, mKg < 0.7 ? 4.5 : 0);
	const fUp = weightN * 0.06;
	const tTip = weightN * hM * 0.14;
	if (kind === "+X") {
		controller?.applyWrench([fPush, 0, fUp], [0, tTip, 0], durMs, "Push +X");
	} else if (kind === "+Y") {
		controller?.applyWrench([0, fPush, fUp], [-tTip, 0, 0], durMs, "Push +Y");
	} else {
		controller?.applyWrench([0, -fPush, fUp], [tTip, 0, 0], durMs, "Push -Y");
	}
}

function triggerQuickWalk(forward: number, turn: number): void {
	if (
		ui.bcAuthenticated &&
		bcPhysicalOnline &&
		ui.drivePhysicalFromCockpit &&
		bcEffectiveRobotId
	) {
		void bcClient
			.requestJson("POST", "/api/intent", {
				robot_id: bcEffectiveRobotId,
				name: "walk",
				params: {
					forward,
					turn,
					speed: ui.gait === "crab" ? Math.min(100, ui.speed) : ui.speed,
					gait: ui.gait,
				},
			})
			.catch(() => {});
		return;
	}
	controller?.sendWalkCommand({
		forward,
		turn,
		lateral: ui.gait === "crab" ? turn : 0,
		speed: ui.gait === "crab" ? Math.min(100, ui.speed) : ui.speed,
		gait: ui.gait,
	});
}

function openBodyControlSection(section: BodyControlSectionId): void {
	ui.bcActiveSection = section;
	ui.showBodyControlDrawer = true;
	hudWorkspace?.setMenuOpen(false);
}

function joinStandbyWorldRoom(
	roomName = "ainekio-world",
	levelId?: string,
	roomKey?: string,
): void {
	if (
		levelId &&
		SIMULATOR_LEVELS.some((l) => l.id === levelId) &&
		levelId !== ui.snapshot.levelId
	) {
		void controller?.setLevel(levelId as SimulatorLevelId);
	}
	void controller?.joinMultiplayerRoom(
		roomName,
		"Operator",
		roomKey || ui.bcStandbyRoomKey || undefined,
	);
	hudWorkspace?.setMenuOpen(false);
}

async function ensureOnlineSimulatedBody(): Promise<void> {
	if (
		!isOperatorMode ||
		!ui.bcAuthenticated ||
		!simulatorEngineReady ||
		autoJoinedStandbyOnce ||
		autoPairingInFlight ||
		prevPhysicalOnline ||
		!controller
	) {
		return;
	}
	if (ui.bcStatus?.simulation?.settings?.auto_standby === false) {
		return;
	}
	autoPairingInFlight = true;
	try {
		const simSec = await bcClient.getSimulationSecrets();
		if (simSec.launch?.room_key) {
			ui.bcStandbyRoomKey = simSec.launch.room_key;
		}
		if (!ui.bcAuthenticated || prevPhysicalOnline || !controller) {
			return;
		}
		const room =
			simSec.headless?.config?.room || simSec.settings?.room || "ainekio-world";
		const rawLevel =
			simSec.headless?.config?.level || simSec.settings?.level || "";
		const validLevel = SIMULATOR_LEVELS.some((l) => l.id === rawLevel)
			? (rawLevel as SimulatorLevelId)
			: undefined;
		const rawModel = simSec.settings?.model || "";
		const validModel = ROBOT_MODEL_CATALOG.some((m) => m.id === rawModel)
			? (rawModel as RobotModelId)
			: undefined;

		if (
			!simSec.robot_connected &&
			!simSec.headless?.running &&
			simSec.launch?.robot_token &&
			ui.snapshot.control.mode !== "body-control" &&
			!ui.snapshot.control.connected &&
			!ui.snapshot.control.reconnecting
		) {
			const wsUrl = normalizeBodyControlUrl(
				simSec.links?.remote_ws_url || "wss://body.ainek.io/robot",
			);
			const robotId =
				simSec.launch.robot_id || simSec.robot_id || "ainekio-v2-sim";
			const robotToken = simSec.launch.robot_token;
			ui.bcUrl = wsUrl;
			ui.bcRobotId = robotId;
			ui.bcToken = robotToken;
			await controller.applyPairingBundle(
				{
					bc: wsUrl,
					robotId,
					token: robotToken,
					...(validLevel ? { level: validLevel } : {}),
					...(validModel ? { model: validModel } : {}),
					mp: "host",
					room,
					...(simSec.launch.room_key
						? { roomKey: simSec.launch.room_key }
						: {}),
					name: "Operator",
				},
				true,
			);
			autoJoinedStandbyOnce = true;
			controller.setCameraMode("follow");
			controller.focusRobot();
			return;
		}

		if (
			(simSec.robot_connected || simSec.headless?.running) &&
			!ui.snapshot.control.connected &&
			ui.snapshot.multiplayer.status === "idle"
		) {
			autoJoinedStandbyOnce = true;
			joinStandbyWorldRoom(room, validLevel, simSec.launch?.room_key);
		}
	} catch {
		// Ignore transient simulation query error; next status poll will retry
	} finally {
		autoPairingInFlight = false;
	}
}

async function handleOperatorGateLogin(e: SubmitEvent): Promise<void> {
	e.preventDefault();
	if (ui.gateBusy) return;
	ui.gateBusy = true;
	ui.gateError = "";
	try {
		bcClient.setApiUrl(ui.gateApiUrl);
		ui.gateApiUrl = bcClient.apiUrl;
		await bcClient.login(ui.gatePassword);
		ui.gatePassword = "";
		ui.bcAuthenticated = true;
		startEngineOnce();
		await refreshBodyControlNow();
		void ensureOnlineSimulatedBody();
	} catch (err) {
		ui.gateError = err instanceof Error ? err.message : String(err);
		ui.bcAuthenticated = false;
	} finally {
		ui.gateBusy = false;
	}
}

async function refreshBodyControlNow(): Promise<void> {
	if (!ui.bcAuthenticated) return;
	const snap = await bcClient.getStatus();
	ui.bcStatus = snap;
	ui.bcSelectedRobotId = selectPreferredBodyRobotId(snap, ui.bcSelectedRobotId);
}

function toggleBalance(): void {
	ui.balanceEnabled = !ui.balanceEnabled;
	controller?.setBalanceEnabled(ui.balanceEnabled);
}

function handleConnectBodyControl(): void {
	ui.bcPairingError = "";
	ui.bcUrl = normalizeBodyControlUrl(ui.bcUrl);
	controller?.connectBodyControl(
		ui.bcUrl,
		ui.bcRobotId,
		ui.bcToken,
		ui.bcAutoReconnect,
	);
}

function handleApplyPairingCode(): void {
	ui.bcPairingError = "";
	const bundle = decodeBodyControlPairingCode(ui.bcPairingCode);
	if (!bundle || (!bundle.bc && !bundle.token)) {
		ui.bcPairingError =
			"Paste a valid Pairing Code (ainekio-pair:...) or Launch Link from Body Control.";
		return;
	}
	if (bundle.bc) {
		ui.bcUrl = bundle.bc;
	}
	if (bundle.robotId) {
		ui.bcRobotId = bundle.robotId;
	}
	if (bundle.token) {
		ui.bcToken = bundle.token;
	}
	ui.bcPairingCode = "";
	void controller?.applyPairingBundle(bundle, true);
}

function handleDisconnectBodyControl(): void {
	controller?.disconnectBodyControl(true);
}

function toggleHud(): void {
	hudWorkspace?.toggleHudVisible();
}

function setMobileTab(tab: MobileTab): void {
	if (tab !== "drive" && ui.mobileTab === tab) {
		ui.mobileTab = "drive";
		return;
	}
	ui.mobileTab = tab;
	if (tab === "poses") {
		repaintCachedFace();
	}
}

function cycleCameraMode(): void {
	const order: SimulatorCameraMode[] = ["orbit", "follow", "robot-pov"];
	const idx = order.indexOf(ui.snapshot.cameraMode);
	const next = order[(idx + 1) % order.length] ?? "orbit";
	setCamera(next);
}

function formatDeg(val: number | undefined): string {
	return val === undefined ? "--" : `${val.toFixed(1)}°`;
}

function servoBarPct(deg: number | undefined): number {
	if (deg === undefined) {
		return 50;
	}
	return Math.max(4, Math.min(96, ((deg + 90) / 180) * 100));
}

const ROBOT_CATEGORY_GROUPS = (() => {
	const groups: Array<{
		readonly category: string;
		readonly items: typeof ROBOT_MODEL_CATALOG;
	}> = [];
	const seen = new Map<string, (typeof ROBOT_MODEL_CATALOG)[number][]>();
	for (const r of ROBOT_MODEL_CATALOG) {
		let bucket = seen.get(r.category);
		if (!bucket) {
			bucket = [];
			seen.set(r.category, bucket);
			groups.push({ category: r.category, items: bucket });
		}
		bucket.push(r);
	}
	return groups;
})();

const activeRobot = $derived(getRobotModelDescriptor(ui.snapshot.robotModel));
const isRotorcraft = $derived(isRotorcraftModel(ui.snapshot.robotModel));
const isNeuralEngine = $derived(ui.snapshot.engineMode === "neural");
const telemetry = $derived(ui.snapshot.state);
const showLabels = $derived(ui.hud.showLabels);
const leftDockHasOpenPanels = $derived(
	ui.hud.openPanels.vision ||
		ui.hud.openPanels.drive ||
		ui.hud.openPanels.poses,
);
const rightDockHasOpenPanels = $derived(
	ui.hud.openPanels.telemetry || ui.hud.openPanels.sandbox,
);
const mobileCameraIcon = $derived(
	ui.snapshot.cameraMode === "orbit"
		? "orbit"
		: ui.snapshot.cameraMode === "follow"
			? "follow"
			: "pov",
);
const mobileCameraLabel = $derived(
	ui.snapshot.cameraMode === "orbit"
		? "Orbit"
		: ui.snapshot.cameraMode === "follow"
			? "Follow"
			: "POV",
);
const waveMotionId = $derived(
	activeRobot.id === "v1" || activeRobot.id === "v3" ? "wave_fr" : "wave",
);
const clipButtons = $derived(
	ui.snapshot.availableClips.filter(
		(clip) => clip !== "stand" && clip !== "neutral",
	),
);
const neuralMotionButtons = $derived(
	ui.snapshot.neuralMotions.filter((m) => m.id !== "stand"),
);
const mobileEmotes = $derived(
	isNeuralEngine && neuralMotionButtons.length > 0
		? neuralMotionButtons.map((m) => ({
				id: m.id,
				label: m.label,
			}))
		: clipButtons.map((id) => ({
				id,
				label: id.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
			})),
);
const bodyControlStatusText = $derived(
	ui.snapshot.control.connected
		? `Body Control: ${ui.snapshot.control.robotId}`
		: ui.snapshot.control.reconnecting
			? "Reconnecting Body Control..."
			: ui.snapshot.control.mode === "body-control"
				? "Connecting Body Control..."
				: "Protocol-v1 Direct Link",
);
const bcEffectiveRobotId = $derived(
	selectPreferredBodyRobotId(ui.bcStatus, ui.bcSelectedRobotId),
);
const bcActiveEntry = $derived(
	bcEffectiveRobotId && ui.bcStatus?.robots
		? ui.bcStatus.robots[bcEffectiveRobotId] ?? null
		: null,
);
const bcPhysicalOnline = $derived(
	Boolean(
		bcEffectiveRobotId &&
			bcActiveEntry?.connected &&
			!isVirtualBodyEntry(bcEffectiveRobotId, bcActiveEntry),
	),
);
const bcStandbyRoom = $derived(
	ui.bcStatus?.simulation?.headless?.config?.room ||
		ui.bcStatus?.simulation?.settings?.room ||
		"ainekio-world",
);
const bcStandbyLevel = $derived(
	ui.bcStatus?.simulation?.headless?.config?.level ||
		ui.bcStatus?.simulation?.settings?.level ||
		"v2_lab",
);
</script>

<div class="sim-root" data-label-mode={ui.hud.labelMode}>
	<!-- Full-viewport Three.js WebGL Stage -->
	<div class="viewport-host" bind:this={viewportEl}></div>

	<!-- Full-Screen Operator Login Gate (Closed-Off Body Control & Multiplayer Space) -->
	{#if isOperatorMode && !ui.bcAuthenticated}
		<div class="operator-gate-overlay" data-testid="operator-login-gate">
			<div class="operator-gate-card">
				<div class="operator-gate-badge">RESTRICTED OPERATOR WORKSPACE</div>
				<h1>AINEKIO BODY CONTROL</h1>
				<p class="operator-gate-desc">
					Private 24/7 multiplayer world, Ainekio OS autonomy supervision, and
					automatic physical ESP32-P4 robot handover.
				</p>

				{#if ui.bcSessionProbing}
					<div class="operator-gate-probing">Verifying operator session…</div>
				{:else}
					{#if ui.gateError}
						<div class="operator-gate-error" role="alert">{ui.gateError}</div>
					{/if}
					<form class="operator-gate-form" onsubmit={handleOperatorGateLogin}>
						<label class="operator-gate-field">
							<span>Operator Password</span>
							<input
								type="password"
								bind:value={ui.gatePassword}
								placeholder="Enter Body Control password"
								required
							/>
						</label>
						<details class="operator-gate-advanced">
							<summary>Gateway Endpoint ({ui.gateApiUrl})</summary>
							<input
								type="text"
								bind:value={ui.gateApiUrl}
								placeholder="https://body.ainek.io"
							/>
						</details>
						<button
							type="submit"
							class="operator-gate-submit"
							disabled={ui.gateBusy || !ui.gatePassword}
						>
							{ui.gateBusy ? "Signing In…" : "Unlock Body Control & 24/7 World"}
						</button>
					</form>
					<a class="operator-gate-public-link" href="https://simulator.ainek.io/">
						Looking for the public single-player demo? Open Public Simulator →
					</a>
				{/if}
			</div>
		</div>
	{:else if !ui.snapshot.ready}
		<div class="loading-overlay" data-testid="loading-overlay">
			<div class="loading-card">
				<div class="spinner"></div>
				<h1>AINEKIO {activeRobot.shortName} SIMULATOR</h1>
				<p>{ui.snapshot.loadingMessage || "Booting MuJoCo WASM + ESP32-P4 Firmware..."}</p>
				<div class="loading-sub">
					500 Hz MuJoCo Physics · 50 Hz Compiled C Firmware · @ainekio/engine
				</div>
				{#if ui.snapshot.lastError}
					<div class="error-banner">{ui.snapshot.lastError}</div>
				{/if}
			</div>
		</div>
	{/if}

	<!-- Top Navigation Bar -->
	<header class="top-bar" class:mobile={ui.isMobile}>
		{#if !ui.isMobile}
			<div
				class="brand-group"
				title={`MuJoCo 500 Hz · ${activeRobot.dimensionsLabel} · ${activeRobot.jointCount} DOF · License: ${activeRobot.license}${telemetry ? ` · ${telemetry.stepMs.toFixed(2)} ms/step` : ""}`}
			>
				<span class="brand-dot" class:online={ui.snapshot.ready}></span>
				<div>
					<div class="brand-title">
						{activeRobot.isOpenRobot
							? activeRobot.shortName.toUpperCase()
							: `AINEKIO ${activeRobot.shortName}`}
					</div>
					{#if showLabels}
						<div class="brand-sub">
							{activeRobot.dimensionsLabel} · {activeRobot.jointCount}J
							{#if telemetry}
								· {telemetry.stepMs.toFixed(1)} ms
							{/if}
						</div>
					{/if}
				</div>
			</div>

			<div class="top-selectors">
				<label class="level-picker robot-picker" title="Select Robot Model (Lazy-Loaded)">
					<span class="sr-only">Robot Model</span>
					<select
						data-testid="robot-select"
						value={ui.snapshot.robotModel}
						onchange={handleRobotChange}
					>
						{#each ROBOT_CATEGORY_GROUPS as grp}
							<optgroup label={grp.category}>
								{#each grp.items as robot}
									<option value={robot.id} disabled={!robot.ready}>
										{showLabels
											? robot.name
											: robot.isOpenRobot
												? robot.shortName
												: `Ainekio ${robot.shortName}`}
									</option>
								{/each}
							</optgroup>
						{/each}
					</select>
				</label>

				<label class="level-picker" title="Select World / Proving Ground">
					<span class="sr-only">Arena Level</span>
					<select
						data-testid="level-select"
						value={ui.snapshot.levelId}
						onchange={handleLevelChange}
					>
						{#each SIMULATOR_LEVELS as level}
							<option value={level.id}>{level.name}</option>
						{/each}
					</select>
				</label>
			</div>

			<div class="top-controls">
				<!-- Camera Mode Icon Strip -->
				<div class="segmented" role="group" aria-label="Camera View">
					<button
						type="button"
						class="seg-icon-btn"
						data-testid="cam-orbit"
						class:active={ui.snapshot.cameraMode === "orbit"}
						title="Orbit / Free Fly Camera"
						aria-label="Orbit Camera"
						onclick={() => setCamera("orbit")}
					>
						<HudIcon name="orbit" size={15} />
						{#if showLabels}<span>Orbit</span>{/if}
					</button>
					<button
						type="button"
						class="seg-icon-btn"
						data-testid="cam-follow"
						class:active={ui.snapshot.cameraMode === "follow"}
						title={`Follow Ainekio ${activeRobot.shortName} (WASD drives robot)`}
						aria-label={`Follow ${activeRobot.shortName}`}
						onclick={() => setCamera("follow")}
					>
						<HudIcon name="follow" size={15} />
						{#if showLabels}<span>Follow</span>{/if}
					</button>
					<button
						type="button"
						class="seg-icon-btn"
						data-testid="cam-pov"
						class:active={ui.snapshot.cameraMode === "robot-pov"}
						title="Robot Chin Camera POV (WASD drives robot)"
						aria-label="Robot POV"
						onclick={() => setCamera("robot-pov")}
					>
						<HudIcon name="pov" size={15} />
						{#if showLabels}<span>POV</span>{/if}
					</button>
					<button
						type="button"
						class="seg-icon-btn"
						title={`Recenter camera on Ainekio ${activeRobot.shortName}`}
						aria-label="Focus Robot"
						onclick={() => controller?.focusRobot()}
					>
						<HudIcon name="focus" size={15} />
						{#if showLabels}<span>Focus</span>{/if}
					</button>
				</div>

				<!-- Workspace Window Toggles -->
				<div class="segmented window-strip" role="group" aria-label="Workspace Windows">
					{#each SIMULATOR_HUD_PANELS as panel (panel.id)}
						{@const isOpen = ui.hud.hudVisible && ui.hud.openPanels[panel.id]}
						{@const unread = panel.id === "comms" ? commsUnreadCount : 0}
						{@const isRecording = panel.id === "sandbox" && Boolean(telemetry?.recording.active)}
						<button
							type="button"
							class="seg-icon-btn win-btn"
							class:active={isOpen}
							class:recording={isRecording}
							data-testid={panel.id === "comms" ? "top-comms-btn" : `win-toggle-${panel.id}`}
							title={`${isOpen ? "Hide" : "Show"} ${panel.title} — ${panel.description ?? ""}`}
							aria-label={`Toggle ${panel.title}`}
							aria-pressed={isOpen}
							onclick={() => togglePanel(panel.id)}
						>
							<HudIcon name={panel.icon} size={15} />
							{#if showLabels}<span>{panel.title.split(" ")[0]}</span>{/if}
							{#if unread > 0 && !isOpen}
								<span class="mini-badge">{unread}</span>
							{/if}
							{#if isRecording}
								<span class="rec-pip" title="50 Hz RL recording active"></span>
							{/if}
						</button>
					{/each}
				</div>

				<!-- Audio + Mixer -->
				<div class="audio-control">
					<button
						type="button"
						class="audio-btn"
						class:active={ui.snapshot.audio.enabled && ui.snapshot.audio.unlocked}
						class:muted={!ui.snapshot.audio.enabled}
						data-testid="audio-toggle"
						title={ui.snapshot.audio.enabled
							? ui.snapshot.audio.unlocked
								? `Mute audio (${ui.snapshot.audio.activeTrackLabel || "Soundscape"})`
								: "Click to enable level music & sound effects"
							: "Unmute level music & sound effects"}
						aria-label="Toggle Audio"
						onclick={handleAudioToggle}
					>
						{#if !ui.snapshot.audio.enabled}
							<HudIcon name="volume-mute" size={15} />
						{:else if ui.snapshot.audio.unlocked}
							<HudIcon name="volume" size={15} />
						{:else}
							<HudIcon name="music" size={15} />
						{/if}
						{#if showLabels}
							<span class="audio-label">
								{#if !ui.snapshot.audio.enabled}
									Muted
								{:else if ui.snapshot.audio.unlocked}
									{ui.snapshot.audio.activeTrackLabel || "Audio"}
								{:else}
									Audio
								{/if}
							</span>
						{/if}
					</button>
					<button
						type="button"
						class="audio-caret"
						data-testid="audio-mixer-btn"
						title="Audio mixer (music, SFX, footsteps)"
						aria-label="Audio Mixer"
						aria-expanded={ui.showAudioMenu}
						onclick={() => {
							ui.showAudioMenu = !ui.showAudioMenu;
							if (ui.showAudioMenu) {
								ui.showMultiplayerMenu = false;
								hudWorkspace?.setMenuOpen(false);
							}
						}}
					>
						<HudIcon name="chevron-down" size={12} />
					</button>
					{#if ui.showAudioMenu}
						<div
							class="audio-popover"
							role="dialog"
							aria-label="Audio Mixer"
							data-testid="audio-popover"
						>
							<div class="audio-pop-head">
								<span>WORLD AUDIO &amp; SFX</span>
								<span class="audio-now-playing">
									{ui.snapshot.audio.activeTrackLabel || "Silent"}
								</span>
							</div>
							<label class="audio-slider-row">
								<span>Music {Math.round(ui.snapshot.audio.musicVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.musicVolume * 100)}
									oninput={(e) =>
										controller?.setMusicVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-slider-row">
								<span>Ambience {Math.round(ui.snapshot.audio.ambienceVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.ambienceVolume * 100)}
									oninput={(e) =>
										controller?.setAmbienceVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-slider-row">
								<span>SFX {Math.round(ui.snapshot.audio.sfxVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.sfxVolume * 100)}
									oninput={(e) =>
										controller?.setSfxVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-check-row">
								<input
									type="checkbox"
									checked={ui.snapshot.audio.footstepsEnabled}
									onchange={(e) =>
										controller?.setFootstepsEnabled(
											(e.currentTarget as HTMLInputElement).checked,
										)}
								/>
								<span>MuJoCo foot-contact taps</span>
							</label>
						</div>
					{/if}
				</div>

				<!-- Microphone Push-to-Talk -->
				<button
					type="button"
					class="icon-pill-btn"
					class:listening={ui.snapshot.micActive}
					data-testid="top-talk-btn"
					title={ui.snapshot.micSupported
						? ui.snapshot.micActive
							? "Finish speaking & send to Ainekio OS"
							: "Tap to speak directly to Ainekio OS"
						: "Browser microphone requires https:// or http://127.0.0.1 (typed chat works everywhere)"}
					aria-label="Tap to Talk"
					onclick={() => void controller?.toggleMicrophone()}
				>
					<HudIcon name={ui.snapshot.micActive ? "mic-active" : "mic"} size={15} />
					{#if showLabels || ui.snapshot.micActive}
						<span>{ui.snapshot.micActive ? "Send" : "Talk"}</span>
					{/if}
				</button>

				<!-- Multiplayer Rooms (Operator Workspace Only) -->
				{#if isOperatorMode && ui.snapshot.multiplayer.enabled}
					<div class="mp-control">
						<button
							type="button"
							class="icon-pill-btn"
							class:connected={ui.snapshot.multiplayer.status === "connected"}
							class:connecting={ui.snapshot.multiplayer.status === "connecting"}
							data-testid="multiplayer-menu-btn"
							aria-expanded={ui.showMultiplayerMenu}
							title={ui.snapshot.multiplayer.status === "connected"
								? `Multiplayer Room: ${ui.snapshot.multiplayer.roomName} (${mpPeerTotal} online)`
								: "Multiplayer rooms (Create or Join a P2P room)"}
							aria-label="Multiplayer Rooms"
							onclick={toggleMultiplayerMenu}
						>
							<span class="status-pip" class:live={ui.snapshot.multiplayer.status === "connected"}></span>
							<HudIcon name="users" size={15} />
							{#if ui.snapshot.multiplayer.status === "connected"}
								<span class="mp-peer-count">{mpPeerTotal}</span>
							{:else if showLabels}
								<span>Rooms</span>
							{/if}
							{#if mpUnreadChat > 0 && !ui.showMultiplayerMenu}
								<span class="mini-badge">{mpUnreadChat}</span>
							{/if}
						</button>
						{#if ui.showMultiplayerMenu}
							<MultiplayerMenu
								snapshot={ui.snapshot.multiplayer}
								localLevelId={ui.snapshot.levelId}
								isMobile={false}
								onCreateRoom={(room, name, cfg) =>
									void controller?.hostMultiplayerRoom(room, name, cfg)}
								onJoinRoom={(room, name, key) =>
									void controller?.joinMultiplayerRoom(room, name, key)}
								onLeaveRoom={() => controller?.leaveMultiplayerRoom()}
								onSendChat={(text) => controller?.sendMultiplayerChat(text)}
								onKickPeer={(peerId) => controller?.kickMultiplayerPeer(peerId)}
								onBanPeer={(peerId) => controller?.banMultiplayerPeer(peerId)}
								onUnbanPeer={(peerId) =>
									controller?.unbanMultiplayerPeer(peerId)}
								onUpdateHostConfig={(patch) =>
									controller?.updateMultiplayerHostConfig(patch)}
								onSwitchLevel={(lvl) => void controller?.setLevel(lvl)}
								onClose={() => (ui.showMultiplayerMenu = false)}
							/>
						{/if}
					</div>
				{/if}

				<!-- Achievements & Challenges -->
				<button
					type="button"
					class="icon-pill-btn achv-top-btn"
					class:active={ui.showAchievementsModal}
					data-testid="top-achievements-btn"
					title="Optional Level Challenges, Interactive Obstacles &amp; Achievements"
					aria-label="Achievements"
					onclick={() => (ui.showAchievementsModal = !ui.showAchievementsModal)}
				>
					<HudIcon name="trophy" size={15} />
					{#if showLabels}<span>Challenges</span>{/if}
					<span class="achv-count-pill">
						{ui.snapshot.interactions.unlockedCount}/{ui.snapshot.interactions.totalCount}
					</span>
				</button>

				<!-- Body Control Status Icon (Operator Workspace Only) -->
				{#if isOperatorMode}
					<button
						type="button"
						class="icon-pill-btn connect-icon-btn"
						class:connected={ui.bcAuthenticated || ui.snapshot.control.connected}
						data-testid="open-connect-modal"
						title={bcPhysicalOnline
							? `Physical Robot Online (${bcEffectiveRobotId}) — Open Body Control`
							: `Body Control Online (24/7 Room: ${bcStandbyRoom})`}
						aria-label="Open Body Control Console"
						onclick={() => (ui.showBodyControlDrawer = !ui.showBodyControlDrawer)}
					>
						<span
							class="status-pip"
							class:live={bcPhysicalOnline || ui.bcAuthenticated || ui.snapshot.control.connected}
						></span>
						<HudIcon name="cpu" size={15} />
						{#if showLabels}
							<span>{bcPhysicalOnline ? bcEffectiveRobotId : "Body Control"}</span>
						{/if}
					</button>
				{/if}

				<!-- Top-Right Hamburger Menu -->
				<div class="hamburger-wrap">
					<button
						type="button"
						class="icon-pill-btn hamburger-btn"
						class:active={ui.hud.menuOpen}
						data-testid="hamburger-menu-btn"
						aria-expanded={ui.hud.menuOpen}
						aria-label="Workspace, Preferences, Docs &amp; GitHub Menu"
						title="Workspace Windows, Icon/Label Mode, Docs &amp; Star on GitHub"
						onclick={toggleHamburgerMenu}
					>
						<HudIcon name={ui.hud.menuOpen ? "close" : "menu"} size={17} />
					</button>
				</div>
			</div>
		{:else}
			<div class="mobile-top-row">
				<span class="brand-dot" class:online={ui.snapshot.ready}></span>

				<label class="mobile-select-wrap robot">
					<span class="sr-only">Robot Model</span>
					<select
						data-testid="robot-select"
						value={ui.snapshot.robotModel}
						onchange={handleRobotChange}
					>
						{#each ROBOT_CATEGORY_GROUPS as grp}
							<optgroup label={grp.category}>
								{#each grp.items as robot}
									<option value={robot.id} disabled={!robot.ready}>
										{robot.shortName}
									</option>
								{/each}
							</optgroup>
						{/each}
					</select>
				</label>

				<label class="mobile-select-wrap level">
					<span class="sr-only">Arena Level</span>
					<select
						data-testid="level-select"
						value={ui.snapshot.levelId}
						onchange={handleLevelChange}
					>
						{#each SIMULATOR_LEVELS as level}
							<option value={level.id}>{formatMobileLevelName(level.name)}</option>
						{/each}
					</select>
				</label>

				<button
					type="button"
					class="mobile-top-btn icon"
					data-testid="mobile-cam-cycle"
					title={`Camera: ${mobileCameraLabel} (tap to cycle)`}
					aria-label={`Cycle Camera (${mobileCameraLabel})`}
					onclick={cycleCameraMode}
				>
					<HudIcon name={mobileCameraIcon} size={15} />
				</button>

				{#if isOperatorMode && ui.snapshot.multiplayer.enabled}
					<button
						type="button"
						class="mobile-top-btn icon mp-mobile-btn"
						class:active={ui.snapshot.multiplayer.status === "connected" || ui.showMultiplayerMenu}
						class:mp-live={ui.snapshot.multiplayer.status === "connected"}
						data-testid="multiplayer-menu-btn"
						aria-expanded={ui.showMultiplayerMenu}
						title="Multiplayer rooms"
						aria-label="Multiplayer rooms"
						onclick={toggleMultiplayerMenu}
					>
						<HudIcon name="users" size={15} />
						{#if mpUnreadChat > 0 && !ui.showMultiplayerMenu}
							<span class="mp-mobile-dot"></span>
						{/if}
					</button>
				{/if}

				<button
					type="button"
					class="mobile-top-btn icon"
					class:active={ui.showAchievementsModal}
					data-testid="mobile-achievements-btn"
					title="Achievements &amp; Challenges"
					aria-label="Achievements &amp; Challenges"
					onclick={() => (ui.showAchievementsModal = !ui.showAchievementsModal)}
				>
					<HudIcon name="trophy" size={15} />
				</button>

				<div class="hamburger-wrap">
					<button
						type="button"
						class="mobile-top-btn icon"
						class:active={ui.hud.menuOpen}
						data-testid="hamburger-menu-btn"
						aria-expanded={ui.hud.menuOpen}
						aria-label="Menu"
						title="Menu, Audio, Preferences &amp; Links"
						onclick={toggleHamburgerMenu}
					>
						<HudIcon name={ui.hud.menuOpen ? "close" : "menu"} size={16} />
					</button>
				</div>
			</div>
			{#if ui.showMultiplayerMenu && ui.snapshot.multiplayer.enabled}
				<MultiplayerMenu
					snapshot={ui.snapshot.multiplayer}
					localLevelId={ui.snapshot.levelId}
					isMobile={true}
					onCreateRoom={(room, name, cfg) =>
						void controller?.hostMultiplayerRoom(room, name, cfg)}
					onJoinRoom={(room, name, key) =>
						void controller?.joinMultiplayerRoom(room, name, key)}
					onLeaveRoom={() => controller?.leaveMultiplayerRoom()}
					onSendChat={(text) => controller?.sendMultiplayerChat(text)}
					onKickPeer={(peerId) => controller?.kickMultiplayerPeer(peerId)}
					onBanPeer={(peerId) => controller?.banMultiplayerPeer(peerId)}
					onUnbanPeer={(peerId) => controller?.unbanMultiplayerPeer(peerId)}
					onUpdateHostConfig={(patch) =>
						controller?.updateMultiplayerHostConfig(patch)}
					onSwitchLevel={(lvl) => void controller?.setLevel(lvl)}
					onClose={() => (ui.showMultiplayerMenu = false)}
				/>
			{/if}
		{/if}

		<!-- Top-Right Hamburger Popover Menu (Desktop & Mobile) -->
		{#if ui.hud.menuOpen}
			<div
				class="hamburger-wrap hamburger-popover"
				class:mobile={ui.isMobile}
				role="dialog"
				aria-label="Workspace, Preferences &amp; Project Links"
				data-testid="hamburger-menu"
			>
				<div class="menu-section">
					<div class="menu-section-head">
						<HudIcon name="layout" size={13} />
						<span>{ui.isMobile ? "QUICK SETTINGS" : "INTERFACE & PRESETS"}</span>
					</div>

					{#if ui.isMobile}
						<button
							type="button"
							class="menu-toggle-row"
							data-testid="audio-toggle"
							aria-pressed={ui.snapshot.audio.enabled && ui.snapshot.audio.unlocked}
							onclick={handleAudioToggle}
						>
							<span class="menu-row-left">
								{#if !ui.snapshot.audio.enabled}
									<HudIcon name="volume-mute" size={15} />
								{:else if ui.snapshot.audio.unlocked}
									<HudIcon name="volume" size={15} />
								{:else}
									<HudIcon name="music" size={15} />
								{/if}
								<span>Level Audio &amp; SFX</span>
							</span>
							<span
								class="switch-pill"
								class:on={ui.snapshot.audio.enabled && ui.snapshot.audio.unlocked}
							>
								{!ui.snapshot.audio.enabled
									? "MUTED"
									: ui.snapshot.audio.unlocked
										? "ON"
										: "TAP"}
							</span>
						</button>

						{#if ui.snapshot.audio.enabled}
							<div class="menu-audio-mixer" data-testid="mobile-audio-mixer">
								<label class="menu-audio-row">
									<span class="menu-audio-lbl">Music</span>
									<input
										type="range"
										min="0"
										max="100"
										value={Math.round(ui.snapshot.audio.musicVolume * 100)}
										oninput={(e) =>
											controller?.setMusicVolume(
												Number((e.currentTarget as HTMLInputElement).value) /
													100,
											)}
									/>
									<span class="menu-audio-pct">
										{Math.round(ui.snapshot.audio.musicVolume * 100)}%
									</span>
								</label>
								<label class="menu-audio-row">
									<span class="menu-audio-lbl">Ambience</span>
									<input
										type="range"
										min="0"
										max="100"
										value={Math.round(ui.snapshot.audio.ambienceVolume * 100)}
										oninput={(e) =>
											controller?.setAmbienceVolume(
												Number((e.currentTarget as HTMLInputElement).value) /
													100,
											)}
									/>
									<span class="menu-audio-pct">
										{Math.round(ui.snapshot.audio.ambienceVolume * 100)}%
									</span>
								</label>
								<label class="menu-audio-row">
									<span class="menu-audio-lbl">SFX</span>
									<input
										type="range"
										min="0"
										max="100"
										value={Math.round(ui.snapshot.audio.sfxVolume * 100)}
										oninput={(e) =>
											controller?.setSfxVolume(
												Number((e.currentTarget as HTMLInputElement).value) /
													100,
											)}
									/>
									<span class="menu-audio-pct">
										{Math.round(ui.snapshot.audio.sfxVolume * 100)}%
									</span>
								</label>
								<div class="menu-audio-foot">
									<label class="audio-check-row">
										<input
											type="checkbox"
											checked={ui.snapshot.audio.footstepsEnabled}
											onchange={(e) =>
												controller?.setFootstepsEnabled(
													(e.currentTarget as HTMLInputElement).checked,
												)}
										/>
										<span>Footstep taps</span>
									</label>
									{#if ui.snapshot.audio.activeTrackLabel}
										<span class="menu-audio-track">
											{ui.snapshot.audio.activeTrackLabel}
										</span>
									{/if}
								</div>
							</div>
						{/if}

						<button
							type="button"
							class="menu-toggle-row"
							data-testid="mobile-comms-btn"
							aria-pressed={ui.hud.openPanels.comms}
							onclick={toggleCommsFeed}
						>
							<span class="menu-row-left">
								<HudIcon name="chat" size={15} />
								<span>Compact Chat Bar</span>
							</span>
							<span class="switch-pill" class:on={ui.hud.openPanels.comms}>
								{ui.hud.openPanels.comms ? "ON" : "HIDDEN"}
							</span>
						</button>

						<button
							type="button"
							class="menu-link-row"
							data-testid="mobile-cam-focus"
							onclick={() => {
								controller?.focusRobot();
								hudWorkspace?.setMenuOpen(false);
							}}
						>
							<span class="menu-row-left">
								<HudIcon name="focus" size={15} />
								<span>Recenter Camera on {activeRobot.shortName}</span>
							</span>
						</button>
					{/if}

					<button
						type="button"
						class="menu-toggle-row"
						data-testid="toggle-show-labels"
						aria-pressed={showLabels}
						onclick={() => hudWorkspace?.toggleShowLabels()}
					>
						<span class="menu-row-left">
							<HudIcon name="labels" size={15} />
							<span>Show Text Labels</span>
						</span>
						<span class="switch-pill" class:on={showLabels}>
							{showLabels ? "ON" : "ICONS"}
						</span>
					</button>

					{#if !ui.isMobile}
						<button
							type="button"
							class="menu-toggle-row"
							data-testid="toggle-hud-visible"
							aria-pressed={ui.hud.hudVisible}
							onclick={toggleHud}
						>
							<span class="menu-row-left">
								<HudIcon name={ui.hud.hudVisible ? "eye" : "eye-off"} size={15} />
								<span>Floating HUD Windows</span>
							</span>
							<span class="switch-pill" class:on={ui.hud.hudVisible}>
								{ui.hud.hudVisible ? "ON" : "OFF"}
							</span>
						</button>

						<div class="preset-strip">
							{#each SIMULATOR_HUD_PRESETS as preset (preset.id)}
								<button
									type="button"
									class="preset-chip"
									class:active={ui.hud.activePresetId === preset.id}
									data-testid={`preset-${preset.id}`}
									title={preset.description}
									onclick={() => hudWorkspace?.applyPreset(preset.id)}
								>
									{preset.label}
								</button>
							{/each}
							<button
								type="button"
								class="preset-chip icon-only"
								data-testid="reset-hud-layout"
								title="Reset windows &amp; icon preferences to defaults"
								aria-label="Reset Layout"
								onclick={() => hudWorkspace?.resetLayout({ resetPreferences: true })}
							>
								<HudIcon name="reset" size={13} />
							</button>
						</div>
					{/if}
				</div>

				{#if ui.isMobile}
					<div class="menu-section">
						<div class="menu-section-head">
							<HudIcon name="sliders" size={13} />
							<span>PANELS &amp; INSPECTORS</span>
						</div>
						<div class="menu-window-grid">
							<button
								type="button"
								class="menu-win-item"
								class:active={ui.mobileTab === "poses"}
								data-testid="mobile-tab-poses"
								onclick={() => {
									setMobileTab("poses");
									hudWorkspace?.setMenuOpen(false);
								}}
							>
								<HudIcon name="sparkles" size={14} />
								<span>Face &amp; Gait</span>
							</button>
							<button
								type="button"
								class="menu-win-item"
								class:active={ui.mobileTab === "servos"}
								data-testid="mobile-tab-servos"
								onclick={() => {
									setMobileTab("servos");
									hudWorkspace?.setMenuOpen(false);
								}}
							>
								<HudIcon name="sliders" size={14} />
								<span>Servos</span>
							</button>
							<button
								type="button"
								class="menu-win-item"
								class:active={ui.mobileTab === "sandbox"}
								data-testid="mobile-tab-sandbox"
								onclick={() => {
									setMobileTab("sandbox");
									hudWorkspace?.setMenuOpen(false);
								}}
							>
								<HudIcon name="flask" size={14} />
								<span>Sandbox</span>
							</button>
							<button
								type="button"
								class="menu-win-item"
								class:active={ui.mobileTab === "none"}
								data-testid="mobile-tab-none"
								onclick={() => {
									setMobileTab("none");
									hudWorkspace?.setMenuOpen(false);
								}}
							>
								<HudIcon name="eye" size={14} />
								<span>Clean View</span>
							</button>
						</div>
					</div>
				{:else}
					<div class="menu-section">
						<div class="menu-section-head">
							<HudIcon name="sliders" size={13} />
							<span>WINDOWS</span>
						</div>
						<div class="menu-window-grid">
							{#each SIMULATOR_HUD_PANELS as panel (panel.id)}
								{@const open = ui.hud.hudVisible && ui.hud.openPanels[panel.id]}
								<button
									type="button"
									class="menu-win-item"
									class:active={open}
									data-testid={`menu-win-${panel.id}`}
									title={panel.description}
									aria-pressed={open}
									onclick={() => togglePanel(panel.id)}
								>
									<HudIcon name={panel.icon} size={14} />
									<span>{panel.title}</span>
								</button>
							{/each}
						</div>
					</div>
				{/if}

				{#if isOperatorMode}
					<div class="menu-section">
						<div class="menu-section-head">
							<HudIcon name="cpu" size={13} />
							<span>BODY CONTROL &amp; 24/7 BRAIN</span>
						</div>

						<button
							type="button"
							class="menu-link-row"
							data-testid="menu-watch-247-room"
							onclick={() => joinStandbyWorldRoom(bcStandbyRoom, bcStandbyLevel, ui.bcStandbyRoomKey)}
						>
							<span class="menu-row-left">
								<span
									class="status-pip"
									class:live={ui.snapshot.multiplayer.roomName === bcStandbyRoom && ui.snapshot.multiplayer.status === "connected"}
								></span>
								<HudIcon name="users" size={15} />
								<span>
									{bcPhysicalOnline
										? `Physical Active (${bcEffectiveRobotId})`
										: `Watch Live 24/7 World (${bcStandbyRoom})`}
								</span>
							</span>
						</button>

						<div class="menu-window-grid" data-testid="menu-body-control-grid">
							{#each BODY_CONTROL_MENUS as bcMenu (bcMenu.id)}
								<button
									type="button"
									class="menu-win-item"
									class:active={ui.showBodyControlDrawer && ui.bcActiveSection === bcMenu.id}
									data-testid={`menu-bc-${bcMenu.id}`}
									title={bcMenu.description}
									onclick={() => openBodyControlSection(bcMenu.id)}
								>
									<HudIcon
										name={bcMenu.id === "operate"
											? "cpu"
											: bcMenu.id === "camera"
												? "camera"
												: bcMenu.id === "audio"
													? "mic"
													: bcMenu.id === "calibration"
														? "sliders"
														: bcMenu.id === "storage"
															? "record"
															: "plug"}
										size={14}
									/>
									<span>{bcMenu.shortTitle}</span>
								</button>
							{/each}
						</div>

						<button
							type="button"
							class="menu-link-row"
							data-testid="menu-protocol-direct-link"
							onclick={() => {
								hudWorkspace?.setMenuOpen(false);
								ui.showConnectModal = true;
							}}
						>
							<span class="menu-row-left">
								<span class="status-pip" class:live={ui.snapshot.control.connected}></span>
								<HudIcon name="plug" size={15} />
								<span>{bodyControlStatusText}</span>
							</span>
						</button>
					</div>
				{/if}

				<div class="menu-section">
					<div class="menu-section-head">
						<HudIcon name="book" size={13} />
						<span>DOCS &amp; OPEN SOURCE</span>
					</div>

					<a
						class="menu-link-row"
						href={SIMULATOR_DOCS_URL}
						target="_blank"
						rel="noopener noreferrer"
						data-testid="docs-site-link"
						onclick={() => hudWorkspace?.setMenuOpen(false)}
					>
						<span class="menu-row-left">
							<HudIcon name="book" size={15} />
							<span>Documentation &amp; Build Journal</span>
						</span>
						<HudIcon name="external" size={13} />
					</a>

					<a
						class="menu-link-row star-row"
						href={SIMULATOR_GITHUB_ENGINE_URL}
						target="_blank"
						rel="noopener noreferrer"
						data-testid="github-engine-star-link"
						onclick={() => hudWorkspace?.setMenuOpen(false)}
					>
						<span class="menu-row-left">
							<HudIcon name="github" size={15} />
							<span>Star <strong>@ainekio/engine</strong> on GitHub</span>
						</span>
						<span class="star-accent"><HudIcon name="star" size={13} /></span>
					</a>

					<a
						class="menu-link-row star-row"
						href={SIMULATOR_GITHUB_BOT_URL}
						target="_blank"
						rel="noopener noreferrer"
						data-testid="github-star-link"
						onclick={() => hudWorkspace?.setMenuOpen(false)}
					>
						<span class="menu-row-left">
							<HudIcon name="github" size={15} />
							<span>Star <strong>Ainekio-bot</strong> on GitHub</span>
						</span>
						<span class="star-accent"><HudIcon name="star" size={13} /></span>
					</a>
				</div>
			</div>
		{/if}
	</header>

	<!-- Live Achievement / Joke / Short-Circuit Hazard Toast Banner -->
	{#if ui.snapshot.interactions.activeBanner}
		{@const banner = ui.snapshot.interactions.activeBanner}
		<div
			class="interaction-toast"
			data-kind={banner.kind}
			data-testid="interaction-toast"
			role="status"
			aria-live="polite"
		>
			<span class="toast-icon" aria-hidden="true">{banner.icon}</span>
			<div class="toast-body">
				<div class="toast-title">{banner.title}</div>
				<div class="toast-msg">{banner.message}</div>
			</div>
			<button
				type="button"
				class="toast-close"
				aria-label="Dismiss notification"
				onclick={() => controller?.dismissInteractionBanner()}
			>
				<HudIcon name="close" size={14} />
			</button>
		</div>
	{/if}

	<!-- Optional Achievements & Interactive Challenges Window -->
	{#if ui.showAchievementsModal}
		{@const activeLevel = SIMULATOR_LEVELS.find((l) => l.id === ui.snapshot.levelId)}
		{@const inter = ui.snapshot.interactions}
		{@const pct = inter.totalCount > 0 ? Math.round((inter.unlockedCount / inter.totalCount) * 100) : 0}
		<div
			class="modal-backdrop achv-backdrop"
			role="presentation"
			onclick={() => (ui.showAchievementsModal = false)}
		>
			<div
				class="modal-card achv-card"
				data-testid="achievements-window"
				role="dialog"
				aria-label="Level Achievements &amp; Interactive Challenges"
				onclick={(e) => e.stopPropagation()}
			>
				<div class="modal-header">
					<div>
						<h2>
							<HudIcon name="trophy" size={16} />
							{activeLevel?.name ?? "Arena"} · Challenges
						</h2>
						<div class="achv-sub">
							Optional real-physics obstacles, movable props &amp; model-specific trials
						</div>
					</div>
					<button
						type="button"
						class="close-btn"
						data-testid="close-achievements-btn"
						aria-label="Close Achievements"
						onclick={() => (ui.showAchievementsModal = false)}
					>
						<HudIcon name="close" size={16} />
					</button>
				</div>

				<div class="achv-progress-bar-row">
					<div class="achv-progress-track">
						<div class="achv-progress-fill" style={`width: ${pct}%`}></div>
					</div>
					<span class="achv-progress-text">
						{inter.unlockedCount} / {inter.totalCount} ({pct}%)
					</span>
				</div>

				{#if inter.humansTotalCount > 0}
					<div
						class="achv-rescue-counter-card"
						data-testid="humans-rescued-counter"
					>
						<div class="achv-rescue-icon" aria-hidden="true">🛟</div>
						<div class="achv-rescue-copy">
							<div class="achv-rescue-headline">
								<span>Humans Rescued</span>
								<strong class="achv-rescue-num">
									{inter.humansRescuedCount} / {inter.humansTotalCount}
								</strong>
							</div>
							<div class="achv-rescue-sub">
								{inter.humansRescuedCount >= inter.humansTotalCount
									? "All living survivors tagged — heavy-lift rescue drones inbound!"
									: "Locate living survivors in the ruins to summon larger rescue drones."}
							</div>
						</div>
					</div>
				{/if}

				<div class="achv-toolbar">
					<button
						type="button"
						class="btn primary icon-text-btn"
						data-testid="achv-reset-level-btn"
						onclick={() => controller?.resetPose()}
					>
						<HudIcon name="reset" size={14} />
						<span>Reset Robot &amp; Level Props</span>
					</button>
					{#if inter.unlockedCount > 0 || inter.humansRescuedCount > 0}
						<button
							type="button"
							class="btn icon-text-btn"
							data-testid="achv-clear-saved-btn"
							onclick={() => controller?.clearSavedAchievements()}
						>
							<HudIcon name="clear" size={14} />
							<span>Clear Saved Badges</span>
						</button>
					{/if}
				</div>

				<div class="achv-list" data-testid="achievements-list">
					{#each inter.achievements as achv (achv.id)}
						{@const mismatch =
							(achv.suitability === "v1-v2-compact" && activeRobot.id === "v3") ||
							(achv.suitability === "v3-heavyweight" && activeRobot.id !== "v3") ||
							achv.suitability === "future-extreme"}
						<div
							class="achv-item"
							class:unlocked={achv.unlocked}
							class:mismatch={mismatch && !achv.unlocked}
							data-testid={`achv-item-${achv.id}`}
						>
							<div class="achv-icon" aria-hidden="true">{achv.icon}</div>
							<div class="achv-content">
								<div class="achv-title-row">
									<span class="achv-title">{achv.title}</span>
									{#if achv.suitabilityLabel}
										<span
											class="achv-suit-pill"
											data-suit={achv.suitability}
										>
											{achv.suitabilityLabel}
										</span>
									{/if}
									{#if achv.unlocked}
										<span class="achv-unlocked-pill">
											✓ {achv.unlockedByModel?.toUpperCase() ?? "DONE"}
										</span>
									{/if}
								</div>
								<div class="achv-desc">{achv.description}</div>
								{#if achv.progressText && !achv.unlocked}
									<div class="achv-progress-live">{achv.progressText}</div>
								{/if}
								{#if achv.jokeQuote && achv.unlocked}
									<div class="achv-quote">“{achv.jokeQuote}”</div>
								{/if}
							</div>
						</div>
					{/each}
				</div>
			</div>
		</div>
	{/if}

	<!-- Pinned Physical Robot Live Camera HUD (auto-shown when physical hardware connects) -->
	{#if ui.bcAuthenticated && bcPhysicalOnline && ui.pinPhysicalCamera}
		<div class="phys-cam-hud" data-testid="physical-camera-hud">
			<div class="phys-cam-head">
				<span class="phys-cam-title">
					<span class="phys-live-dot"></span>
					LIVE PHYSICAL · {bcEffectiveRobotId}
				</span>
				<div class="phys-cam-actions">
					<button
						type="button"
						class="phys-cam-btn"
						onclick={() => {
							if (!bcEffectiveRobotId) return;
							void bcClient.requestJson("POST", "/api/snap", {
								robot_id: bcEffectiveRobotId,
							});
						}}
					>
						Snap
					</button>
					<button
						type="button"
						class="phys-cam-btn stop"
						onclick={() => {
							if (!bcEffectiveRobotId) return;
							void bcClient.requestJson("POST", "/api/stop", {
								robot_id: bcEffectiveRobotId,
							});
						}}
					>
						STOP
					</button>
					<button
						type="button"
						class="phys-cam-btn"
						onclick={() => openBodyControlSection("camera")}
					>
						Menu
					</button>
					<button
						type="button"
						class="phys-cam-btn"
						aria-label="Hide physical camera HUD"
						onclick={() => (ui.pinPhysicalCamera = false)}
					>
						✕
					</button>
				</div>
			</div>
			<div class="phys-cam-stage">
				{#if ui.bcCameraFrameUrl}
					<img src={ui.bcCameraFrameUrl} alt="Live physical robot camera" />
				{:else}
					<div class="phys-cam-empty">
						Waiting for CSI camera frames from {bcEffectiveRobotId}…
					</div>
				{/if}
			</div>
		</div>
	{/if}

	<!-- Unified Static Body Control Console Drawer -->
	{#if ui.showBodyControlDrawer}
		<BodyControlDrawer
			client={bcClient}
			status={ui.bcStatus}
			authenticated={ui.bcAuthenticated}
			activeSection={ui.bcActiveSection}
			selectedRobotId={ui.bcSelectedRobotId}
			pinPhysicalCamera={ui.pinPhysicalCamera}
			drivePhysicalFromCockpit={ui.drivePhysicalFromCockpit}
			cameraFrameUrl={ui.bcCameraFrameUrl}
			onChangeSection={(sec) => (ui.bcActiveSection = sec)}
			onSelectRobot={(rid) => (ui.bcSelectedRobotId = rid)}
			onTogglePinPhysicalCamera={(next) => (ui.pinPhysicalCamera = next)}
			onToggleDrivePhysical={(next) => (ui.drivePhysicalFromCockpit = next)}
			onJoinLiveStandbyRoom={(room, lvl) => joinStandbyWorldRoom(room, lvl)}
			onRefreshStatus={refreshBodyControlNow}
			onAuthChanged={(auth) => {
				ui.bcAuthenticated = auth;
				if (auth) {
					startEngineOnce();
					void refreshBodyControlNow().then(() => ensureOnlineSimulatedBody());
				} else {
					ui.bcStatus = null;
				}
			}}
			onClose={() => (ui.showBodyControlDrawer = false)}
		/>
	{/if}

	<!-- External Body Control Connection Modal -->
	{#if ui.showConnectModal}
		<div class="modal-backdrop" role="presentation" onclick={() => (ui.showConnectModal = false)}>
			<div
				class="modal-card"
				role="dialog"
				aria-label="Connect External Body Control"
				onclick={(e) => e.stopPropagation()}
			>
				<div class="modal-header">
					<h2>
						<HudIcon name="plug" size={16} />
						External Body Control Link
					</h2>
					<button
						type="button"
						class="close-btn"
						aria-label="Close"
						onclick={() => (ui.showConnectModal = false)}
					>
						<HudIcon name="close" size={16} />
					</button>
				</div>
				<p class="modal-desc">
					Connect this browser-hosted MuJoCo {activeRobot.shortName} robot directly to your
					local or remote Ainekio Body Control server over native <code>protocol-v1</code>
					WebSocket — while keeping the local Cockpit active simultaneously.
				</p>

				<div class="field-group">
					<label for="bc-pair-code">Quick Pair Code or Launch Link (from Body Control)</label>
					<div class="field-row">
						<input
							id="bc-pair-code"
							data-testid="bc-pair-input"
							type="text"
							bind:value={ui.bcPairingCode}
							placeholder="Paste ainekio-pair:... or simulator launch link"
						/>
						<button
							type="button"
							class="btn primary"
							data-testid="bc-pair-apply-btn"
							disabled={!ui.bcPairingCode.trim()}
							onclick={handleApplyPairingCode}
						>
							Apply &amp; Link
						</button>
					</div>
				</div>

				{#if ui.bcPairingError}
					<div class="error-banner">{ui.bcPairingError}</div>
				{/if}

				<div class="bc-presets">
					<button
						type="button"
						class="chip"
						data-testid="bc-preset-local"
						onclick={() => (ui.bcUrl = "ws://127.0.0.1:8790/robot")}
					>
						Local (127.0.0.1:8790)
					</button>
					<button
						type="button"
						class="chip"
						data-testid="bc-preset-relay"
						onclick={() => (ui.bcUrl = "wss://robot-gateway.ainek.io/robot")}
					>
						Cloudflare Relay (wss://robot-gateway.ainek.io/robot)
					</button>
				</div>

				<div class="field-group">
					<label for="bc-url">Body Control Host or WebSocket URL</label>
					<input
						id="bc-url"
						data-testid="bc-url-input"
						type="text"
						bind:value={ui.bcUrl}
						placeholder="robot-gateway.ainek.io or ws://127.0.0.1:8790/robot"
					/>
				</div>

				<div class="field-row">
					<div class="field-group">
						<label for="bc-id">Robot ID</label>
						<input
							id="bc-id"
							data-testid="bc-id-input"
							type="text"
							bind:value={ui.bcRobotId}
							placeholder="ainekio-v2-sim"
						/>
					</div>
					<div class="field-group">
						<label for="bc-token">Robot Auth Token</label>
						<input
							id="bc-token"
							data-testid="bc-token-input"
							type="password"
							bind:value={ui.bcToken}
							placeholder="Required: token from robot-tokens.json"
						/>
					</div>
				</div>

				<label class="audio-check-row bc-reconnect-row">
					<input
						type="checkbox"
						data-testid="bc-autoreconnect-checkbox"
						bind:checked={ui.bcAutoReconnect}
					/>
					<span>Auto-reconnect on transient disconnect (URL &amp; Robot ID saved locally; token stays in memory only)</span>
				</label>

				{#if ui.snapshot.control.error}
					<div class="error-banner">{ui.snapshot.control.error}</div>
				{/if}

				<div class="modal-note">
					<strong>Local vs Remote:</strong> Same-machine browsers allow
					<code>ws://127.0.0.1:8790/robot</code> from <code>https://simulator.ainek.io</code>.
					From a phone or remote computer, start <code>./Master/start-physical-relay.sh</code>
					and connect to <code>wss://robot-gateway.ainek.io/robot</code>.
				</div>

				<div class="modal-actions">
					{#if ui.snapshot.control.mode === "body-control"}
						<button
							type="button"
							class="btn danger"
							data-testid="bc-disconnect-btn"
							onclick={handleDisconnectBodyControl}
						>
							Disconnect &amp; Return to Standalone
						</button>
					{:else}
						<button
							type="button"
							class="btn primary"
							data-testid="bc-connect-btn"
							onclick={handleConnectBodyControl}
						>
							Connect to Body Control
						</button>
					{/if}
					<button
						type="button"
						class="btn"
						onclick={() => (ui.showConnectModal = false)}
					>
						Close
					</button>
				</div>
			</div>
		</div>
	{/if}

	<!-- Main Configurable Floating Cockpit HUD (Desktop) -->
	{#if !ui.isMobile && ui.hud.hudVisible}
		<!-- LEFT DOCK: Vision (optional), Compact Drive, Poses & Expressions -->
		{#if leftDockHasOpenPanels}
			<aside class="dock dock-left">
				{#if ui.hud.openPanels.vision}
					<section class="panel" data-testid="panel-vision">
						<div class="panel-header">
							<span class="panel-title-group">
								<HudIcon name="vision" size={13} />
								<span>
									{#if activeRobot.id === "v1"}
										OLED &amp; ARDUCAM
									{:else if activeRobot.id === "v3"}
										ILI9341 &amp; ARDUCAM
									{:else}
										ST7789 &amp; OV5647
									{/if}
								</span>
							</span>
							<div class="panel-header-right">
								<span class="tag">{telemetry?.face.name ?? "default"}</span>
								<button
									type="button"
									class="panel-close-btn"
									title="Hide Face &amp; Chin Camera window"
									aria-label="Close Face &amp; Chin Camera"
									onclick={() => closePanel("vision")}
								>
									<HudIcon name="close" size={12} />
								</button>
							</div>
						</div>
						<div class="media-grid">
							<div class="face-box">
								<canvas
									bind:this={faceCanvasEl}
									width={SIM_FACE_WIDTH}
									height={SIM_FACE_HEIGHT}
									data-testid="face-mirror"
								></canvas>
								<span class="media-label">{activeRobot.displayLabel}</span>
							</div>
							<div class="cam-box">
								{#if ui.snapshot.cameraPreviewDataUrl}
									<img
										src={ui.snapshot.cameraPreviewDataUrl}
										alt="Robot Chin Camera"
										data-testid="camera-pip"
									/>
								{:else}
									<div class="cam-placeholder">Chin Cam Ready</div>
								{/if}
								<button
									type="button"
									class="snap-btn"
									data-testid="btn-snap"
									title="Capture chin camera snapshot"
									aria-label="Capture Snapshot"
									onclick={() => void controller?.captureSnapshot()}
								>
									<HudIcon name="camera" size={12} />
									{#if showLabels}<span>Snap</span>{/if}
								</button>
							</div>
						</div>
					</section>
				{/if}

				{#if ui.hud.openPanels.drive}
					<section class="panel" data-testid="panel-drive">
						<div class="panel-header">
							<span class="panel-title-group">
								<HudIcon name="gamepad" size={13} />
								<span>DRIVE</span>
							</span>
							<div class="panel-header-right">
								<span
									class="tag"
									class:ok={isNeuralEngine}
									data-testid="engine-badge"
									title={isNeuralEngine
										? `Neural Gait (${ui.snapshot.neuralGaitModelId})`
										: "Legacy Native Firmware Gait"}
								>
									{isNeuralEngine ? "NEURAL" : "NATIVE"}
								</span>
								<button
									type="button"
									class="panel-close-btn"
									title="Hide Drive Pad window"
									aria-label="Close Drive Pad"
									onclick={() => closePanel("drive")}
								>
									<HudIcon name="close" size={12} />
								</button>
							</div>
						</div>

						<div class="drive-toolbar">
							<div class="segmented mini-seg" role="group" aria-label="Locomotion Engine">
								<button
									type="button"
									class="seg-icon-btn"
									data-testid="engine-neural"
									class:active={isNeuralEngine}
									title={`Neural Gait + Pose (${ui.snapshot.neuralGaitModelId})`}
									aria-label="Neural Engine"
									onclick={() => setEngine("neural")}
								>
									<HudIcon name="cpu" size={13} />
									{#if showLabels}<span>Neural</span>{/if}
								</button>
								<button
									type="button"
									class="seg-icon-btn"
									data-testid="engine-native"
									class:active={!isNeuralEngine}
									title="Legacy Native Firmware Gait"
									aria-label="Legacy Native Engine"
									onclick={() => setEngine("native")}
								>
									<HudIcon name="cog" size={13} />
									{#if showLabels}<span>Native</span>{/if}
								</button>
							</div>

							<div class="segmented mini-seg" role="group" aria-label="Steering Mode">
								{#if isNeuralEngine}
									<button
										type="button"
										class="seg-icon-btn"
										class:active={ui.gait !== "crab"}
										title="Turn / Yaw Steer Mode"
										aria-label="Turn Mode"
										onclick={() => (ui.gait = "walk")}
									>
										<HudIcon name="turn" size={13} />
										{#if showLabels}<span>Turn</span>{/if}
									</button>
									<button
										type="button"
										class="seg-icon-btn"
										class:active={ui.gait === "crab"}
										title="Lateral Crab Strafe Mode"
										aria-label="Strafe Mode"
										onclick={() => (ui.gait = "crab")}
									>
										<HudIcon name="strafe" size={13} />
										{#if showLabels}<span>Strafe</span>{/if}
									</button>
								{:else}
									{#each ["walk", "run", "crab"] as g}
										<button
											type="button"
											class="seg-icon-btn"
											class:active={ui.gait === g}
											title={`${g.toUpperCase()} gait`}
											onclick={() => (ui.gait = g as WalkGaitMode)}
										>
											<span>{g === "crab" ? "CRB" : g === "run" ? "RUN" : "WLK"}</span>
										</button>
									{/each}
								{/if}
							</div>

							<label class="speed-slider" title={`Target speed: ${ui.speed}%`}>
								<span>{ui.speed}%</span>
								<input
									type="range"
									min="25"
									max={ui.gait === "crab" ? 100 : isNeuralEngine ? 150 : 180}
									step="5"
									bind:value={ui.speed}
								/>
							</label>
						</div>

						<div class="drive-area">
							<div
								class="joystick"
								bind:this={joystickEl}
								onpointerdown={onJoystickDown}
								onpointermove={onJoystickMove}
								onpointerup={onJoystickUp}
								onpointercancel={onJoystickUp}
								role="slider"
								tabindex="0"
								aria-label="Walk and steer joystick"
								aria-valuenow={Math.round(-ui.joyY * 100)}
							>
								<div class="joy-cross-h"></div>
								<div class="joy-cross-v"></div>
								<div
									class="joy-knob"
									style={`transform: translate(${ui.joyX * 38}px, ${ui.joyY * 38}px)`}
								></div>
								<span class="joy-label top">▲</span>
								<span class="joy-label bottom">▼</span>
								<span class="joy-label left">◀</span>
								<span class="joy-label right">▶</span>
							</div>

							<div class="quick-drive">
								<div class="dpad-row">
									<button
										type="button"
										class="btn sm icon-drive-btn"
										data-testid="btn-walk-fwd"
										title="Walk Forward"
										aria-label="Walk Forward"
										onclick={() => triggerQuickWalk(85, 0)}
									>
										<HudIcon name="arrow-up" size={14} />
										{#if showLabels}<span>Walk</span>{/if}
									</button>
								</div>
								<div class="dpad-row">
									<button
										type="button"
										class="btn sm icon-drive-btn"
										title={ui.gait === "crab" ? "Strafe Left" : "Turn Left"}
										aria-label="Left"
										onclick={() => triggerQuickWalk(0, 85)}
									>
										<HudIcon name="arrow-left" size={14} />
										{#if showLabels}<span>Left</span>{/if}
									</button>
									<button
										type="button"
										class="btn sm stop-btn icon-drive-btn"
										data-testid="btn-stop"
										title="Stop Motion"
										aria-label="Stop"
										onclick={() => controller?.sendStop(false)}
									>
										<HudIcon name="stop" size={13} />
										{#if showLabels}<span>Stop</span>{/if}
									</button>
									<button
										type="button"
										class="btn sm icon-drive-btn"
										title={ui.gait === "crab" ? "Strafe Right" : "Turn Right"}
										aria-label="Right"
										onclick={() => triggerQuickWalk(0, -85)}
									>
										<HudIcon name="arrow-right" size={14} />
										{#if showLabels}<span>Right</span>{/if}
									</button>
								</div>
								<div class="dpad-row">
									<button
										type="button"
										class="btn sm icon-drive-btn"
										title="Walk Backward"
										aria-label="Walk Backward"
										onclick={() => triggerQuickWalk(-80, 0)}
									>
										<HudIcon name="arrow-down" size={14} />
										{#if showLabels}<span>Back</span>{/if}
									</button>
								</div>

								{#if isRotorcraft}
									<div class="drone-alt-row" data-testid="drone-alt-controls">
										<button
											type="button"
											class="btn sm icon-drive-btn drone-alt-btn"
											class:active={heldVerticalHudAxis > 0 ||
												heldDriveKeys.has("Space") ||
												heldDriveKeys.has("KeyR") ||
												heldDriveKeys.has("PageUp")}
											data-testid="btn-drone-up"
											title="Hold to Climb Up (Space / R / PgUp)"
											aria-label="Climb Up"
											onpointerdown={(e) => startDroneAltitudeHold(1, e)}
											onpointerup={stopDroneAltitudeHold}
											onpointercancel={stopDroneAltitudeHold}
										>
											<span>▲ Up</span>
										</button>
										<span class="drone-alt-readout" data-testid="drone-alt-readout">
											Alt {telemetry ? `${telemetry.rootPosMj[2].toFixed(2)}m` : "--"}
										</span>
										<button
											type="button"
											class="btn sm icon-drive-btn drone-alt-btn"
											class:active={heldVerticalHudAxis < 0 ||
												heldDriveKeys.has("KeyC") ||
												heldDriveKeys.has("KeyF") ||
												heldDriveKeys.has("PageDown")}
											data-testid="btn-drone-down"
											title="Hold to Descend / Land (C / F / PgDn)"
											aria-label="Descend Down"
											onpointerdown={(e) => startDroneAltitudeHold(-1, e)}
											onpointerup={stopDroneAltitudeHold}
											onpointercancel={stopDroneAltitudeHold}
										>
											<span>▼ Down</span>
										</button>
									</div>
								{/if}

								<div class="posture-row">
									<button
										type="button"
										class="btn primary sm icon-drive-btn"
										data-testid="btn-stand"
										title="Stand Upright"
										aria-label="Stand"
										onclick={() => controller?.sendClipOrPosture("stand")}
									>
										<HudIcon name="pose-stand" size={14} />
										{#if showLabels}<span>Stand</span>{/if}
									</button>
									<button
										type="button"
										class="btn sm icon-drive-btn"
										data-testid="btn-neutral"
										title="Neutral Calibration Stance"
										aria-label="Neutral"
										onclick={() => controller?.sendClipOrPosture("neutral")}
									>
										<HudIcon name="pose-neutral" size={14} />
										{#if showLabels}<span>Neutral</span>{/if}
									</button>
									<button
										type="button"
										class="btn danger sm icon-drive-btn"
										data-testid="btn-estop"
										title="Emergency Stop &amp; Detach Servos"
										aria-label="E-Stop"
										onclick={() => controller?.sendStop(true)}
									>
										<HudIcon name="estop" size={14} />
										{#if showLabels}<span>E-Stop</span>{/if}
									</button>
								</div>
							</div>
						</div>
					</section>
				{/if}

				{#if ui.hud.openPanels.poses}
					<section class="panel" data-testid="panel-poses">
						<div class="panel-header">
							<span class="panel-title-group">
								<HudIcon name="sparkles" size={13} />
								<span>{isNeuralEngine ? "POSES & EXPRESSIONS" : "CLIPS & EXPRESSIONS"}</span>
							</span>
							<div class="panel-header-right">
								<span class="tag">{telemetry?.face.name ?? "default"}</span>
								<button
									type="button"
									class="panel-close-btn"
									title="Hide Poses &amp; Expressions window"
									aria-label="Close Poses &amp; Expressions"
									onclick={() => closePanel("poses")}
								>
									<HudIcon name="close" size={12} />
								</button>
							</div>
						</div>

						<div class="icon-tile-grid" class:with-labels={showLabels}>
							{#if isNeuralEngine && neuralMotionButtons.length > 0}
								{#each neuralMotionButtons as motion (motion.id)}
									<button
										type="button"
										class="icon-tile"
										class:active={telemetry?.neural.activeMotionId === motion.id}
										data-testid={`clip-${motion.id}`}
										title={`${motion.label} — ${motion.sourceTitle}`}
										aria-label={motion.label}
										onclick={() => controller?.sendClipOrPosture(motion.id)}
									>
										<HudIcon name={poseIconForMotion(motion.id)} size={15} />
										{#if showLabels}<span>{motion.label}</span>{/if}
									</button>
								{/each}
							{:else}
								{#each clipButtons as clip (clip)}
									<button
										type="button"
										class="icon-tile"
										data-testid={`clip-${clip}`}
										title={`Pose: ${clip}`}
										aria-label={clip}
										onclick={() => controller?.sendClipOrPosture(clip)}
									>
										<HudIcon name={poseIconForMotion(clip)} size={15} />
										{#if showLabels}<span>{clip}</span>{/if}
									</button>
								{/each}
							{/if}
						</div>

						<div class="sub-divider"></div>

						<div class="icon-tile-grid" class:with-labels={showLabels}>
							{#each V2_FACE_EXPRESSIONS as expr (expr)}
								<button
									type="button"
									class="icon-tile face-tile"
									data-testid={`face-${expr}`}
									class:active={telemetry?.face.name === expr}
									title={`Visor Expression: ${expr}`}
									aria-label={`Face: ${expr}`}
									onclick={() => controller?.sendFaceExpression(expr)}
								>
									<HudIcon name={faceIconForExpression(expr)} size={16} />
									{#if showLabels}<span>{expr}</span>{/if}
								</button>
							{/each}
						</div>
					</section>
				{/if}
			</aside>
		{/if}

		<!-- RIGHT DOCK: Optional Telemetry/Servos & Physics/RL Windows -->
		{#if rightDockHasOpenPanels}
			<aside class="dock dock-right">
				{#if ui.hud.openPanels.telemetry}
					<section class="panel" data-testid="panel-telemetry">
						<div class="panel-header">
							<span class="panel-title-group">
								<HudIcon name="sliders" size={13} />
								<span>TELEMETRY &amp; {activeRobot.jointCount} SERVOS</span>
							</span>
							<div class="panel-header-right">
								<span class="tag" class:ok={telemetry?.armed}>
									{telemetry?.armed ? "ARMED" : "IDLE"}
								</span>
								{#if (telemetry?.pinnedJoints.length ?? 0) > 0}
									<button
										type="button"
										class="link-btn"
										title="Release all pinned/jammed joints"
										onclick={() => controller?.clearPins()}
									>
										Unpin ({telemetry?.pinnedJoints.length})
									</button>
								{/if}
								<button
									type="button"
									class="panel-close-btn"
									title="Hide Telemetry &amp; Servos window"
									aria-label="Close Telemetry &amp; Servos"
									onclick={() => closePanel("telemetry")}
								>
									<HudIcon name="close" size={12} />
								</button>
							</div>
						</div>

						<div class="metric-grid">
							<div class="metric">
								<span>Roll</span>
								<strong>{formatDeg(telemetry?.imu.rollDeg)}</strong>
							</div>
							<div class="metric">
								<span>Pitch</span>
								<strong>{formatDeg(telemetry?.imu.pitchDeg)}</strong>
							</div>
							<div class="metric">
								<span>Yaw</span>
								<strong>{formatDeg(telemetry?.imu.yawDeg)}</strong>
							</div>
							<div class="metric">
								<span>Batt</span>
								<strong>{telemetry ? `${telemetry.batteryVoltage.toFixed(2)} V` : "--"}</strong>
							</div>
						</div>

						<div class="foot-row">
							{#each activeRobot.footLabels as label, idx}
								<div
									class="foot-pill"
									class:contact={telemetry?.footContacts[idx] === true}
									title={`Foot contact: ${label}`}
								>
									{label}
								</div>
							{/each}
						</div>

						{#if telemetry?.neural}
							<div class="neural-meta" data-testid="neural-telemetry">
								<span><strong>{telemetry.neural.activeRole.toUpperCase()}</strong></span>
								<span><strong>{telemetry.neural.lastInferMs.toFixed(2)} ms</strong></span>
								<span>TX <strong>{telemetry.neural.hostSamplesSent}</strong> · NAK {telemetry.neural.hostNakCount}</span>
							</div>
						{/if}

						<div class="servo-list">
							{#each activeRobot.jointLabels as label, idx}
								{@const deg = telemetry?.jointsDeg[idx] ?? 0}
								{@const cmdDeg = telemetry?.commandedDeg[idx] ?? 0}
								{@const pinned = telemetry?.pinnedJoints.includes(idx) ?? false}
								{@const stalled = ((telemetry?.stalledMask ?? 0) & (1 << idx)) !== 0}
								<button
									type="button"
									class="servo-row"
									data-testid={`servo-pin-${idx}`}
									title={`Click to ${pinned ? "unpin" : "pin/jam"} J${idx} ${label} (cmd ${cmdDeg.toFixed(1)}°, meas ${deg.toFixed(1)}°)`}
									class:pinned
									class:stalled
									onclick={() => controller?.toggleJointPin(idx)}
								>
									<span class="servo-name">J{idx} {label}</span>
									<div class="servo-bar">
										<div
											class="servo-cmd"
											style={`left: ${servoBarPct(cmdDeg)}%`}
										></div>
										<div
											class="servo-fill"
											style={`width: ${servoBarPct(deg)}%`}
										></div>
									</div>
									<span class="servo-val">
										{pinned ? "PIN" : stalled ? "STALL" : `${deg.toFixed(0)}°`}
									</span>
								</button>
							{/each}
						</div>
					</section>
				{/if}

				{#if ui.hud.openPanels.sandbox}
					<section class="panel" data-testid="panel-sandbox">
						<div class="panel-header">
							<span class="panel-title-group">
								<HudIcon name="flask" size={13} />
								<span>PHYSICS &amp; 50 HZ RL</span>
							</span>
							<div class="panel-header-right">
								{#if telemetry?.recording.active}
									<span class="tag warn">REC {telemetry.recording.steps}</span>
								{/if}
								<button
									type="button"
									class="panel-close-btn"
									title="Hide Physics &amp; RL Recorder window"
									aria-label="Close Physics &amp; RL Recorder"
									onclick={() => closePanel("sandbox")}
								>
									<HudIcon name="close" size={12} />
								</button>
							</div>
						</div>

						<div class="action-grid">
							<button
								type="button"
								class="btn sm icon-text-btn"
								data-testid="btn-push-x"
								title="Apply forward +X impulse wrench"
								onclick={() => triggerSandboxPush("+X")}
							>
								<HudIcon name="push" size={13} />
								<span>+X</span>
							</button>
							<button
								type="button"
								class="btn sm icon-text-btn"
								data-testid="btn-push-y"
								title="Apply lateral +Y impulse wrench"
								onclick={() => triggerSandboxPush("+Y")}
							>
								<HudIcon name="push" size={13} />
								<span>+Y</span>
							</button>
							<button
								type="button"
								class="btn sm icon-text-btn"
								data-testid="btn-push-ny"
								title="Apply lateral -Y impulse wrench"
								onclick={() => triggerSandboxPush("-Y")}
							>
								<HudIcon name="push" size={13} />
								<span>-Y</span>
							</button>
							<button
								type="button"
								class="btn sm icon-text-btn"
								data-testid="btn-shake"
								title="Lift and shake robot body"
								onclick={() => triggerSandboxPush("shake")}
							>
								<HudIcon name="shake-wrench" size={13} />
								<span>Shake</span>
							</button>
							<button
								type="button"
								class="btn sm icon-text-btn"
								data-testid="btn-reset-pose"
								title="Reset robot pose &amp; level props"
								onclick={() => controller?.resetPose()}
							>
								<HudIcon name="reset" size={13} />
								<span>Reset</span>
							</button>
							<button
								type="button"
								class="btn sm icon-text-btn"
								class:primary={ui.balanceEnabled}
								title="Toggle IMU self-leveling balance controller"
								onclick={toggleBalance}
							>
								<HudIcon name="balance" size={13} />
								<span>{ui.balanceEnabled ? "Level ON" : "Level OFF"}</span>
							</button>
						</div>

						<div class="sub-divider"></div>

						<input
							class="text-input"
							type="text"
							bind:value={ui.rolloutLabel}
							placeholder="rollout_name"
							title="50 Hz .jsonl rollout filename prefix"
						/>
						<div class="record-row">
							{#if telemetry?.recording.active}
								<button
									type="button"
									class="btn danger sm icon-text-btn"
									onclick={() => controller?.stopRecording()}
								>
									<HudIcon name="stop" size={13} />
									<span>Save .jsonl ({telemetry.recording.steps})</span>
								</button>
							{:else}
								<button
									type="button"
									class="btn primary sm icon-text-btn"
									onclick={() => controller?.startRecording(ui.rolloutLabel)}
								>
									<HudIcon name="record" size={12} />
									<span>Record 50 Hz .jsonl</span>
								</button>
							{/if}
						</div>
					</section>
				{/if}
			</aside>
		{/if}
	{/if}

	<!-- Desktop Comms / Chat Feed (Auto-opens on unread or manual click) -->
	{#if !ui.isMobile && ui.hud.hudVisible && ui.hud.openPanels.comms}
		<aside
			class="comms-hud"
			data-testid="comms-hud"
			aria-label="Ainekio OS and Multiplayer Text Feed"
		>
			<div class="comms-head">
				<div class="comms-title-group">
					<span
						class="comms-status-dot"
						class:online={ui.snapshot.control.connected ||
							ui.snapshot.multiplayer.status === "connected"}
					></span>
					<HudIcon name="chat" size={13} />
					<strong>COMMS</strong>
					<span class="comms-sub">
						{#if ui.snapshot.control.connected && ui.snapshot.multiplayer.status === "connected"}
							Ainekio OS + {ui.snapshot.multiplayer.roomName}
						{:else if ui.snapshot.control.connected}
							Ainekio OS
						{:else if ui.snapshot.multiplayer.status === "connected"}
							{ui.snapshot.multiplayer.roomName}
						{:else}
							Standalone
						{/if}
					</span>
				</div>
				<div class="comms-head-actions">
					{#if ui.snapshot.commsMessages.length > 0}
						<button
							type="button"
							class="comms-mini-btn"
							title="Clear chat history"
							aria-label="Clear chat"
							onclick={() => controller?.clearCommsMessages()}
						>
							<HudIcon name="clear" size={12} />
						</button>
					{/if}
					<button
						type="button"
						class="comms-mini-btn"
						title="Minimize Comms Feed"
						aria-label="Minimize chat feed"
						onclick={() => closePanel("comms")}
					>
						<HudIcon name="close" size={12} />
					</button>
				</div>
			</div>

			<div class="comms-messages" data-testid="comms-messages">
				{#if ui.snapshot.commsMessages.length === 0}
					<p class="comms-empty">
						{#if ui.snapshot.control.connected}
							Type a message or tap the mic — Ainekio OS replies appear here.
						{:else if ui.snapshot.multiplayer.status === "connected"}
							Connected to room <strong>{ui.snapshot.multiplayer.roomName}</strong>. Say hello!
						{:else}
							Link Body Control or join a Multiplayer Room to chat with Ainekio OS &amp; visitors.
						{/if}
					</p>
				{:else}
					{#each ui.snapshot.commsMessages as msg (msg.id)}
						<div class="comms-line" data-role={msg.role}>
							<span class="comms-sender" data-role={msg.role}>
								{msg.sender}:
							</span>
							<span class="comms-text">{msg.text}</span>
						</div>
					{/each}
				{/if}
			</div>

			<form class="comms-form" onsubmit={handleCommsSubmit}>
				<button
					type="button"
					class="comms-mic-btn"
					class:listening={ui.snapshot.micActive}
					title={ui.snapshot.micActive
						? "Tap to finish speaking and send"
						: "Tap to Talk"}
					aria-label="Tap to Talk"
					onclick={() => void controller?.toggleMicrophone()}
				>
					<HudIcon name={ui.snapshot.micActive ? "mic-active" : "mic"} size={14} />
				</button>
				<input
					type="text"
					class="comms-input"
					data-testid="comms-input"
					bind:value={ui.commsInput}
					maxlength="400"
					placeholder={ui.snapshot.control.connected
						? "Message Ainekio OS..."
						: "Type a message..."}
				/>
				<button
					type="submit"
					class="comms-send-btn"
					data-testid="comms-send"
					title="Send Message"
					aria-label="Send Message"
					disabled={ui.commsInput.trim().length === 0}
				>
					<HudIcon name="send" size={13} />
					{#if showLabels}<span>Send</span>{/if}
				</button>
			</form>
		</aside>
	{/if}

	<!-- Compact Bottom Status Pill (Desktop) -->
	{#if !ui.isMobile && ui.hud.hudVisible}
		<footer
			class="bottom-pill"
			title={ui.snapshot.cameraMode === "orbit"
				? "Orbit: Drag · Pan: Shift+Drag · Zoom: Wheel · Fly: WASD / Arrows / QE"
				: "Drive Robot: WASD / Arrow Keys · Strafe: Q/E · Stop: Release"}
		>
			<span class="status-log" data-testid="status-log">{ui.snapshot.lastCommandLog}</span>
			{#if showLabels}
				<span class="controls-hint">
					{#if ui.snapshot.cameraMode === "orbit"}
						Drag Orbit · Shift+Drag Pan · WASD Fly
					{:else if isRotorcraft}
						WASD / Arrows Fly · Space/R Up · C/F Down · Q/E Strafe
					{:else}
						WASD / Arrows Drive · Q/E Strafe
					{/if}
				</span>
			{/if}
		</footer>
	{/if}

	<!-- Dedicated Mobile Layout HUD -->
	{#if ui.isMobile}
		{#if ui.mobileTab === "drive"}
			<div
				class="mobile-cockpit-dock"
				class:comms-closed={!ui.hud.openPanels.comms}
				data-testid="mobile-cockpit-dock"
			>
				<div class="mobile-drive-pad" data-testid="mobile-drive-pad">
					<div
						class="joystick mobile-joystick"
						bind:this={joystickEl}
						onpointerdown={onJoystickDown}
						onpointermove={onJoystickMove}
						onpointerup={onJoystickUp}
						onpointercancel={onJoystickUp}
						role="slider"
						tabindex="0"
						aria-label="Walk and steer joystick"
						aria-valuenow={Math.round(-ui.joyY * 100)}
					>
						<div class="joy-cross-h"></div>
						<div class="joy-cross-v"></div>
						<div
							class="joy-knob mobile-joy-knob"
							style={`transform: translate(${ui.joyX * 29}px, ${ui.joyY * 29}px)`}
						></div>
						<span class="joy-label top">▲</span>
						<span class="joy-label bottom">▼</span>
						<span class="joy-label left">◀</span>
						<span class="joy-label right">▶</span>
					</div>
					{#if isRotorcraft}
						<div class="mobile-drone-alt-col" data-testid="drone-alt-controls">
							<button
								type="button"
								class="mobile-drone-alt-btn"
								class:active={heldVerticalHudAxis > 0}
								data-testid="btn-drone-up"
								aria-label="Climb Up"
								onpointerdown={(e) => startDroneAltitudeHold(1, e)}
								onpointerup={stopDroneAltitudeHold}
								onpointercancel={stopDroneAltitudeHold}
							>
								▲
							</button>
							<span class="mobile-drone-alt-val" data-testid="drone-alt-readout">
								{telemetry ? `${telemetry.rootPosMj[2].toFixed(1)}m` : "--"}
							</span>
							<button
								type="button"
								class="mobile-drone-alt-btn"
								class:active={heldVerticalHudAxis < 0}
								data-testid="btn-drone-down"
								aria-label="Descend Down"
								onpointerdown={(e) => startDroneAltitudeHold(-1, e)}
								onpointerup={stopDroneAltitudeHold}
								onpointercancel={stopDroneAltitudeHold}
							>
								▼
							</button>
						</div>
					{/if}
				</div>

				{#if ui.hud.openPanels.comms}
					<aside
						class="mobile-comms-bar"
						class:expanded={ui.mobileCommsExpanded}
						data-testid="comms-hud"
						aria-label="Ainekio OS and Multiplayer Text Feed"
					>
						<div class="mobile-comms-feed-wrap">
							<div
								class="comms-messages mobile-comms-messages"
								class:expanded={ui.mobileCommsExpanded}
								data-testid="comms-messages"
							>
								{#if ui.snapshot.commsMessages.length === 0}
									<div class="mobile-comms-empty">
										<span
											class="comms-status-dot"
											class:online={ui.snapshot.control.connected ||
												ui.snapshot.multiplayer.status === "connected"}
										></span>
										<span>
											{#if ui.snapshot.control.connected}
												Ainekio OS · Tap mic or type below
											{:else if ui.snapshot.multiplayer.status === "connected"}
												Room {ui.snapshot.multiplayer.roomName} · Say hello!
											{:else}
												Comms ready · Tap mic or message
											{/if}
										</span>
									</div>
								{:else}
									{#each ui.snapshot.commsMessages as msg (msg.id)}
										<div class="comms-line" data-role={msg.role}>
											<span class="comms-sender" data-role={msg.role}>
												{msg.sender}:
											</span>
											<span class="comms-text">{msg.text}</span>
										</div>
									{/each}
								{/if}
							</div>
							<div class="mobile-comms-feed-tools">
								{#if ui.snapshot.commsMessages.length > 1 || ui.mobileCommsExpanded}
									<button
										type="button"
										class="comms-mini-btn mobile-expand-btn"
										title={ui.mobileCommsExpanded
											? "Compact chat view"
											: "Expand chat history"}
										aria-label={ui.mobileCommsExpanded
											? "Compact chat view"
											: "Expand chat history"}
										onclick={() =>
											(ui.mobileCommsExpanded = !ui.mobileCommsExpanded)}
									>
										<span>{ui.mobileCommsExpanded ? "▾" : "▴"}</span>
									</button>
								{/if}
								{#if ui.snapshot.commsMessages.length > 0}
									<button
										type="button"
										class="comms-mini-btn"
										title="Clear chat history"
										aria-label="Clear chat"
										onclick={() => {
											controller?.clearCommsMessages();
											ui.mobileCommsExpanded = false;
										}}
									>
										<HudIcon name="clear" size={11} />
									</button>
								{/if}
								<button
									type="button"
									class="comms-mini-btn mobile-hide-btn"
									title="Minimize chat box"
									aria-label="Minimize chat box"
									onclick={() => closePanel("comms")}
								>
									<HudIcon name="close" size={11} />
								</button>
							</div>
						</div>

						<form class="mobile-comms-form" onsubmit={handleCommsSubmit}>
							<button
								type="button"
								class="comms-mic-btn mobile"
								class:listening={ui.snapshot.micActive}
								data-testid="mobile-talk-btn"
								title={ui.snapshot.micActive
									? "Tap to finish speaking and send"
									: "Tap to Talk"}
								aria-label="Tap to Talk"
								onclick={() => void controller?.toggleMicrophone()}
							>
								<HudIcon
									name={ui.snapshot.micActive ? "mic-active" : "mic"}
									size={14}
								/>
							</button>
							<input
								type="text"
								class="comms-input mobile"
								data-testid="comms-input"
								bind:value={ui.commsInput}
								maxlength="400"
								placeholder={ui.snapshot.control.connected
									? "Message Ainekio OS…"
									: ui.snapshot.multiplayer.status === "connected"
										? `Chat in ${ui.snapshot.multiplayer.roomName}…`
										: "Message Ainekio…"}
							/>
							<button
								type="submit"
								class="comms-send-btn mobile"
								data-testid="comms-send"
								title="Send Message"
								aria-label="Send Message"
								disabled={ui.commsInput.trim().length === 0}
							>
								<HudIcon name="send" size={13} />
							</button>
						</form>
					</aside>
				{:else}
					<button
						type="button"
						class="mobile-reopen-comms-pill"
						data-testid="mobile-reopen-comms"
						title="Show chat &amp; voice box"
						aria-label="Show chat &amp; voice box"
						onclick={toggleCommsFeed}
					>
						<HudIcon name="chat" size={13} />
						<span>Chat</span>
						{#if commsUnreadCount > 0}
							<span class="mp-mobile-dot"></span>
						{/if}
					</button>
				{/if}
			</div>
		{/if}

		<!-- Scrollable Translucent Bottom Sheet (Poses / Servos / Sandbox) -->
		{#if ui.mobileTab === "poses" || ui.mobileTab === "servos" || ui.mobileTab === "sandbox"}
			<section class="mobile-sheet" data-testid="mobile-sheet" aria-label="Mobile Controls">
				<div class="mobile-sheet-head">
					<div class="mobile-sheet-title">
						{#if ui.mobileTab === "poses"}
							<HudIcon name="sparkles" size={13} />
							<span>POSES, FACE &amp; GAIT</span>
							<span class="tag ok">{isNeuralEngine ? "NEURAL" : "NATIVE"}</span>
						{:else if ui.mobileTab === "servos"}
							<HudIcon name="sliders" size={13} />
							<span>{activeRobot.shortName} TELEMETRY &amp; {activeRobot.jointCount} SERVOS</span>
							<span class="tag" class:ok={telemetry?.armed}>
								{telemetry?.armed ? "ARMED" : "IDLE"}
							</span>
						{:else}
							<HudIcon name="flask" size={13} />
							<span>SANDBOX, AUDIO &amp; RL</span>
							{#if telemetry?.recording.active}
								<span class="tag warn">REC {telemetry.recording.steps}</span>
							{/if}
						{/if}
					</div>
					<button
						type="button"
						class="mobile-sheet-close"
						aria-label="Close panel"
						onclick={() => (ui.mobileTab = "drive")}
					>
						<HudIcon name="close" size={13} />
					</button>
				</div>

				<div class="mobile-sheet-body">
					{#if ui.mobileTab === "poses"}
						<div class="mobile-engine-strip">
							<button
								type="button"
								class="chip m-chip"
								data-testid="engine-neural"
								class:active={isNeuralEngine}
								onclick={() => setEngine("neural")}
							>
								<HudIcon name="cpu" size={13} />
								<span>Neural</span>
							</button>
							<button
								type="button"
								class="chip m-chip"
								data-testid="engine-native"
								class:active={!isNeuralEngine}
								onclick={() => setEngine("native")}
							>
								<HudIcon name="cog" size={13} />
								<span>Native</span>
							</button>
							<label class="mobile-speed-wrap">
								<span>{ui.speed}%</span>
								<input
									type="range"
									min="25"
									max={ui.gait === "crab" ? 100 : isNeuralEngine ? 150 : 180}
									step="5"
									bind:value={ui.speed}
								/>
							</label>
						</div>

						<div class="mobile-media-row">
							<div class="face-box mobile-media-box">
								<canvas
									bind:this={faceCanvasEl}
									width={SIM_FACE_WIDTH}
									height={SIM_FACE_HEIGHT}
									data-testid="face-mirror"
								></canvas>
								<span class="media-label">{activeRobot.displayLabel}</span>
							</div>
							<div class="cam-box mobile-media-box">
								{#if ui.snapshot.cameraPreviewDataUrl}
									<img
										src={ui.snapshot.cameraPreviewDataUrl}
										alt="Robot Chin Camera"
										data-testid="camera-pip"
									/>
								{:else}
									<div class="cam-placeholder">Chin Cam Ready</div>
								{/if}
								<button
									type="button"
									class="snap-btn"
									data-testid="btn-snap"
									title="Snapshot"
									onclick={() => void controller?.captureSnapshot()}
								>
									<HudIcon name="camera" size={12} />
								</button>
							</div>
						</div>

						<div class="icon-tile-grid" class:with-labels={showLabels}>
							<button
								type="button"
								class="icon-tile"
								data-testid="btn-stand"
								title="Stand"
								onclick={() => controller?.sendClipOrPosture("stand")}
							>
								<HudIcon name="pose-stand" size={15} />
								{#if showLabels}<span>Stand</span>{/if}
							</button>
							{#if isNeuralEngine && neuralMotionButtons.length > 0}
								{#each neuralMotionButtons as motion (motion.id)}
									<button
										type="button"
										class="icon-tile"
										class:active={telemetry?.neural.activeMotionId === motion.id}
										data-testid={`clip-${motion.id}`}
										title={motion.label}
										onclick={() => controller?.sendClipOrPosture(motion.id)}
									>
										<HudIcon name={poseIconForMotion(motion.id)} size={15} />
										{#if showLabels}<span>{motion.label}</span>{/if}
									</button>
								{/each}
							{:else}
								{#each clipButtons as clip (clip)}
									<button
										type="button"
										class="icon-tile"
										data-testid={`clip-${clip}`}
										title={clip}
										onclick={() => controller?.sendClipOrPosture(clip)}
									>
										<HudIcon name={poseIconForMotion(clip)} size={15} />
										{#if showLabels}<span>{clip}</span>{/if}
									</button>
								{/each}
							{/if}
						</div>

						<div class="sub-divider"></div>

						<div class="icon-tile-grid" class:with-labels={showLabels}>
							{#each V2_FACE_EXPRESSIONS as expr (expr)}
								<button
									type="button"
									class="icon-tile face-tile"
									data-testid={`face-${expr}`}
									class:active={telemetry?.face.name === expr}
									title={expr}
									onclick={() => controller?.sendFaceExpression(expr)}
								>
									<HudIcon name={faceIconForExpression(expr)} size={16} />
									{#if showLabels}<span>{expr}</span>{/if}
								</button>
							{/each}
						</div>
					{:else if ui.mobileTab === "servos"}
						<div class="mobile-metric-strip">
							<div class="metric">
								<span>Roll</span>
								<strong>{formatDeg(telemetry?.imu.rollDeg)}</strong>
							</div>
							<div class="metric">
								<span>Pitch</span>
								<strong>{formatDeg(telemetry?.imu.pitchDeg)}</strong>
							</div>
							<div class="metric">
								<span>Yaw</span>
								<strong>{formatDeg(telemetry?.imu.yawDeg)}</strong>
							</div>
							<div class="metric">
								<span>Batt</span>
								<strong>{telemetry ? `${telemetry.batteryVoltage.toFixed(1)}V` : "--"}</strong>
							</div>
						</div>

						<div class="foot-row mobile-foot-row">
							{#each activeRobot.footLabels as label, idx}
								<div
									class="foot-pill"
									class:contact={telemetry?.footContacts[idx] === true}
								>
									{label}
								</div>
							{/each}
						</div>

						{#if telemetry?.neural}
							<div class="neural-meta" data-testid="neural-telemetry">
								<span><strong>{telemetry.neural.activeRole.toUpperCase()}</strong></span>
								<span><strong>{telemetry.neural.lastInferMs.toFixed(2)} ms</strong></span>
								<span>Step <strong>{telemetry.stepMs.toFixed(2)} ms</strong></span>
							</div>
						{/if}

						<div class="servo-list">
							{#each activeRobot.jointLabels as label, idx}
								{@const deg = telemetry?.jointsDeg[idx] ?? 0}
								{@const cmdDeg = telemetry?.commandedDeg[idx] ?? 0}
								{@const pinned = telemetry?.pinnedJoints.includes(idx) ?? false}
								{@const stalled = ((telemetry?.stalledMask ?? 0) & (1 << idx)) !== 0}
								<button
									type="button"
									class="servo-row mobile-servo-row"
									data-testid={`servo-pin-${idx}`}
									class:pinned
									class:stalled
									onclick={() => controller?.toggleJointPin(idx)}
								>
									<span class="servo-name">J{idx} {label}</span>
									<div class="servo-bar">
										<div
											class="servo-cmd"
											style={`left: ${servoBarPct(cmdDeg)}%`}
										></div>
										<div
											class="servo-fill"
											style={`width: ${servoBarPct(deg)}%`}
										></div>
									</div>
									<span class="servo-val">
										{pinned ? "PIN" : stalled ? "STALL" : `${deg.toFixed(0)}°`}
									</span>
								</button>
							{/each}
						</div>
					{:else}
						<div class="action-grid mobile-action-grid">
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								data-testid="btn-push-x"
								onclick={() => triggerSandboxPush("+X")}
							>
								<HudIcon name="push" size={13} />
								<span>+X</span>
							</button>
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								data-testid="btn-push-y"
								onclick={() => triggerSandboxPush("+Y")}
							>
								<HudIcon name="push" size={13} />
								<span>+Y</span>
							</button>
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								data-testid="btn-push-ny"
								onclick={() => triggerSandboxPush("-Y")}
							>
								<HudIcon name="push" size={13} />
								<span>-Y</span>
							</button>
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								data-testid="btn-shake"
								onclick={() => triggerSandboxPush("shake")}
							>
								<HudIcon name="shake-wrench" size={13} />
								<span>Shake</span>
							</button>
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								data-testid="btn-reset-pose"
								onclick={() => controller?.resetPose()}
							>
								<HudIcon name="reset" size={13} />
								<span>Reset</span>
							</button>
							<button
								type="button"
								class="btn m-btn icon-text-btn"
								class:primary={ui.balanceEnabled}
								onclick={toggleBalance}
							>
								<HudIcon name="balance" size={13} />
								<span>{ui.balanceEnabled ? "ON" : "OFF"}</span>
							</button>
						</div>

						<div class="mobile-audio-box">
							<label class="audio-slider-row">
								<span>Music {Math.round(ui.snapshot.audio.musicVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.musicVolume * 100)}
									oninput={(e) =>
										controller?.setMusicVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-slider-row">
								<span>Ambience {Math.round(ui.snapshot.audio.ambienceVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.ambienceVolume * 100)}
									oninput={(e) =>
										controller?.setAmbienceVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-slider-row">
								<span>SFX {Math.round(ui.snapshot.audio.sfxVolume * 100)}%</span>
								<input
									type="range"
									min="0"
									max="100"
									value={Math.round(ui.snapshot.audio.sfxVolume * 100)}
									oninput={(e) =>
										controller?.setSfxVolume(
											Number((e.currentTarget as HTMLInputElement).value) / 100,
										)}
								/>
							</label>
							<label class="audio-check-row">
								<input
									type="checkbox"
									checked={ui.snapshot.audio.footstepsEnabled}
									onchange={(e) =>
										controller?.setFootstepsEnabled(
											(e.currentTarget as HTMLInputElement).checked,
										)}
								/>
								<span>MuJoCo foot-contact taps</span>
							</label>
						</div>

						<div class="mobile-connect-row">
							<button
								type="button"
								class="connect-pill mobile-connect-btn"
								class:connected={ui.snapshot.control.connected}
								data-testid="open-connect-modal"
								onclick={() => (ui.showConnectModal = true)}
							>
								<span class="status-pip" class:live={ui.snapshot.control.connected}></span>
								<HudIcon name="plug" size={14} />
								<span>{bodyControlStatusText}</span>
							</button>
						</div>

						<input
							class="text-input"
							type="text"
							bind:value={ui.rolloutLabel}
							placeholder="rollout_name"
						/>
						<div class="record-row">
							{#if telemetry?.recording.active}
								<button
									type="button"
									class="btn danger m-btn icon-text-btn"
									onclick={() => controller?.stopRecording()}
								>
									<HudIcon name="stop" size={13} />
									<span>Save .jsonl ({telemetry.recording.steps})</span>
								</button>
							{:else}
								<button
									type="button"
									class="btn primary m-btn icon-text-btn"
									onclick={() => controller?.startRecording(ui.rolloutLabel)}
								>
									<HudIcon name="record" size={12} />
									<span>Record 50 Hz .jsonl</span>
								</button>
							{/if}
						</div>

						<div class="mobile-status-inline" data-testid="status-log">
							{ui.snapshot.lastCommandLog}
						</div>
					{/if}
				</div>
			</section>
		{/if}

		<!-- Single Bottom Icon-Only Emotes & Quick Actions Bar -->
		{#if ui.mobileTab !== "none"}
			<nav
				class="mobile-emote-bar"
				data-testid="mobile-emote-bar"
				aria-label="Robot Emotes and Quick Actions"
			>
				<div class="mobile-emote-pinned">
					<button
						type="button"
						class="m-emote-btn mode"
						class:active={ui.gait === "crab"}
						title={ui.gait === "crab" ? "Strafe Mode" : "Turn Mode"}
						aria-label={ui.gait === "crab" ? "Strafe Mode" : "Turn Mode"}
						onclick={() => (ui.gait = ui.gait === "crab" ? "walk" : "crab")}
					>
						<HudIcon name={ui.gait === "crab" ? "strafe" : "turn"} size={15} />
					</button>
					<button
						type="button"
						class="m-emote-btn primary"
						class:active={telemetry?.neural?.activeMotionId === "stand"}
						data-testid="btn-stand"
						title="Stand"
						aria-label="Stand"
						onclick={() => controller?.sendClipOrPosture("stand")}
					>
						<HudIcon name="pose-stand" size={15} />
					</button>
				</div>

				<span class="mobile-emote-sep" aria-hidden="true"></span>

				<div class="mobile-emote-scroll">
					{#each mobileEmotes as emote (emote.id)}
						<button
							type="button"
							class="m-emote-btn"
							class:active={telemetry?.neural?.activeMotionId === emote.id}
							data-testid={`mobile-emote-${emote.id}`}
							title={emote.label}
							aria-label={emote.label}
							onclick={() => controller?.sendClipOrPosture(emote.id)}
						>
							<HudIcon name={poseIconForMotion(emote.id)} size={15} />
						</button>
					{/each}
				</div>

				<span class="mobile-emote-sep" aria-hidden="true"></span>

				<div class="mobile-emote-pinned">
					<button
						type="button"
						class="m-emote-btn stop"
						data-testid="btn-stop"
						title="Stop"
						aria-label="Stop"
						onclick={() => controller?.sendStop(false)}
					>
						<HudIcon name="stop" size={14} />
					</button>
					<button
						type="button"
						class="m-emote-btn danger"
						data-testid="btn-estop"
						title="Emergency Stop"
						aria-label="Emergency Stop"
						onclick={() => controller?.sendStop(true)}
					>
						<HudIcon name="estop" size={15} />
					</button>
				</div>
			</nav>
		{/if}
	{/if}
</div>

<style>
	:global(*) {
		box-sizing: border-box;
	}
	:global(html, body) {
		margin: 0;
		padding: 0;
		width: 100%;
		height: 100%;
		overflow: hidden;
		background: #070b14;
		color: #e2e8f0;
		font-family: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
	}

	.sim-root {
		position: fixed;
		inset: 0;
		overflow: hidden;
		user-select: none;
	}
	.viewport-host {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
	}

	.loading-overlay {
		position: fixed;
		inset: 0;
		z-index: 40;
		display: flex;
		align-items: center;
		justify-content: center;
		background: radial-gradient(circle at center, rgba(15, 23, 42, 0.88), rgba(4, 7, 15, 0.97));
		backdrop-filter: blur(8px);
	}
	.loading-card {
		width: min(440px, 90vw);
		padding: 28px;
		border-radius: 16px;
		border: 1px solid rgba(56, 189, 248, 0.35);
		background: rgba(10, 17, 32, 0.92);
		text-align: center;
		box-shadow: 0 24px 60px rgba(0, 0, 0, 0.6);
	}
	.loading-card h1 {
		margin: 14px 0 8px;
		font-size: 18px;
		letter-spacing: 0.14em;
		color: #38bdf8;
	}
	.loading-card p {
		margin: 0 0 8px;
		font-size: 13px;
		color: #cbd5e1;
	}
	.loading-sub {
		font-size: 11px;
		color: #64748b;
	}
	.spinner {
		width: 34px;
		height: 34px;
		margin: 0 auto;
		border: 3px solid rgba(56, 189, 248, 0.22);
		border-top-color: #38bdf8;
		border-radius: 50%;
		animation: spin 0.85s linear infinite;
	}
	@keyframes spin {
		to {
			transform: rotate(360deg);
		}
	}

	.top-bar {
		position: fixed;
		top: 10px;
		left: 12px;
		right: 12px;
		z-index: 32;
		display: flex;
		align-items: center;
		gap: 10px;
		padding: 6px 10px;
		border-radius: 12px;
		background: rgba(9, 14, 26, 0.8);
		border: 1px solid rgba(148, 163, 184, 0.18);
		backdrop-filter: blur(12px);
		flex-wrap: wrap;
	}
	.brand-group {
		display: flex;
		align-items: center;
		gap: 8px;
		padding-left: 2px;
	}
	.brand-dot {
		width: 9px;
		height: 9px;
		border-radius: 50%;
		background: #f59e0b;
		box-shadow: 0 0 10px rgba(245, 158, 11, 0.7);
		flex-shrink: 0;
	}
	.brand-dot.online {
		background: #22c55e;
		box-shadow: 0 0 12px rgba(34, 197, 94, 0.8);
	}
	.brand-title {
		font-size: 12px;
		font-weight: 800;
		letter-spacing: 0.1em;
		color: #f8fafc;
		white-space: nowrap;
	}
	.brand-sub {
		font-size: 9.5px;
		color: #94a3b8;
		white-space: nowrap;
	}

	.top-selectors {
		display: flex;
		align-items: center;
		gap: 6px;
	}
	.level-picker select {
		height: 30px;
		padding: 0 8px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.24);
		background: rgba(15, 23, 42, 0.92);
		color: #f1f5f9;
		font-size: 11.5px;
		font-weight: 600;
		cursor: pointer;
	}

	.top-controls {
		margin-left: auto;
		display: flex;
		align-items: center;
		gap: 6px;
		flex-wrap: wrap;
	}
	.segmented {
		display: inline-flex;
		border-radius: 8px;
		overflow: hidden;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(15, 23, 42, 0.75);
	}
	.seg-icon-btn {
		position: relative;
		height: 30px;
		min-width: 32px;
		padding: 0 8px;
		border: none;
		background: transparent;
		color: #cbd5e1;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
		transition: background 0.14s ease, color 0.14s ease;
	}
	.seg-icon-btn + .seg-icon-btn {
		border-left: 1px solid rgba(148, 163, 184, 0.14);
	}
	.seg-icon-btn:hover {
		background: rgba(56, 189, 248, 0.14);
		color: #f8fafc;
	}
	.seg-icon-btn.active {
		background: rgba(14, 165, 233, 0.28);
		color: #7dd3fc;
	}
	.seg-icon-btn.recording {
		color: #fca5a5;
	}
	.mini-seg .seg-icon-btn {
		height: 25px;
		min-width: 28px;
		padding: 0 6px;
		font-size: 10px;
	}

	.icon-pill-btn {
		position: relative;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
		height: 30px;
		min-width: 32px;
		padding: 0 9px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.24);
		background: rgba(15, 23, 42, 0.75);
		color: #cbd5e1;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
		transition: all 0.14s ease;
	}
	.icon-pill-btn:hover {
		border-color: rgba(56, 189, 248, 0.5);
		background: rgba(15, 23, 42, 0.94);
		color: #f8fafc;
	}
	.icon-pill-btn.active {
		border-color: rgba(56, 189, 248, 0.6);
		background: rgba(14, 116, 144, 0.3);
		color: #e0f2fe;
	}
	.icon-pill-btn.connecting {
		border-color: rgba(56, 189, 248, 0.45);
		color: #7dd3fc;
	}
	.icon-pill-btn.connected {
		border-color: rgba(34, 197, 94, 0.52);
		background: rgba(21, 128, 61, 0.26);
		color: #bbf7d0;
	}
	.icon-pill-btn.listening {
		border-color: rgba(248, 113, 113, 0.85);
		background: rgba(153, 27, 27, 0.45);
		color: #fecaca;
	}
	.hamburger-btn {
		min-width: 34px;
		padding: 0 8px;
	}

	.status-pip {
		width: 6.5px;
		height: 6.5px;
		border-radius: 50%;
		background: #64748b;
		flex-shrink: 0;
	}
	.status-pip.live {
		background: #22c55e;
		box-shadow: 0 0 8px rgba(34, 197, 94, 0.75);
	}
	.rec-pip {
		width: 6px;
		height: 6px;
		border-radius: 50%;
		background: #ef4444;
		box-shadow: 0 0 8px #ef4444;
	}
	.mini-badge {
		min-width: 15px;
		height: 15px;
		padding: 0 4px;
		border-radius: 999px;
		background: #38bdf8;
		color: #04121f;
		font-size: 9.5px;
		font-weight: 800;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.mp-peer-count {
		font-size: 10.5px;
		font-weight: 700;
	}

	/* Hamburger Menu Dropdown */
	.hamburger-popover {
		position: absolute;
		top: calc(100% + 8px);
		right: 0;
		width: min(312px, calc(100vw - 20px));
		padding: 12px;
		border-radius: 13px;
		background: rgba(8, 13, 25, 0.95);
		border: 1px solid rgba(56, 189, 248, 0.34);
		box-shadow: 0 22px 50px rgba(0, 0, 0, 0.65);
		backdrop-filter: blur(16px);
		display: flex;
		flex-direction: column;
		gap: 11px;
		z-index: 38;
	}
	.hamburger-popover.mobile {
		right: 0;
		width: min(304px, calc(100vw - 16px));
		max-height: calc(100dvh - 70px);
		overflow-y: auto;
		-webkit-overflow-scrolling: touch;
	}
	.menu-section {
		display: flex;
		flex-direction: column;
		gap: 6px;
	}
	.menu-section + .menu-section {
		padding-top: 9px;
		border-top: 1px solid rgba(148, 163, 184, 0.14);
	}
	.menu-section-head {
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 9.5px;
		font-weight: 800;
		letter-spacing: 0.09em;
		color: #94a3b8;
	}
	.menu-toggle-row,
	.menu-link-row {
		width: 100%;
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 7px 9px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.18);
		background: rgba(15, 23, 42, 0.72);
		color: #e2e8f0;
		font-size: 11.5px;
		font-weight: 600;
		text-decoration: none;
		cursor: pointer;
		text-align: left;
		transition: background 0.14s ease, border-color 0.14s ease;
	}
	.menu-toggle-row:hover,
	.menu-link-row:hover {
		background: rgba(30, 41, 59, 0.92);
		border-color: rgba(56, 189, 248, 0.45);
	}
	.menu-row-left {
		display: inline-flex;
		align-items: center;
		gap: 8px;
		min-width: 0;
	}
	.menu-row-left span {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.switch-pill {
		padding: 2px 7px;
		border-radius: 999px;
		font-size: 9.5px;
		font-weight: 800;
		background: rgba(51, 65, 85, 0.75);
		color: #cbd5e1;
	}
	.switch-pill.on {
		background: rgba(14, 165, 233, 0.32);
		border: 1px solid rgba(56, 189, 248, 0.55);
		color: #7dd3fc;
	}
	.menu-audio-mixer {
		display: flex;
		flex-direction: column;
		gap: 6px;
		padding: 8px 10px;
		border-radius: 9px;
		background: rgba(15, 23, 42, 0.62);
		border: 1px solid rgba(56, 189, 248, 0.22);
	}
	.menu-audio-row {
		display: grid;
		grid-template-columns: 58px 1fr 34px;
		align-items: center;
		gap: 8px;
		font-size: 11px;
		color: #cbd5e1;
	}
	.menu-audio-lbl {
		font-weight: 600;
		color: #cbd5e1;
	}
	.menu-audio-row input[type="range"] {
		width: 100%;
		margin: 0;
		accent-color: #38bdf8;
	}
	.menu-audio-pct {
		text-align: right;
		font-variant-numeric: tabular-nums;
		font-size: 10.5px;
		color: #94a3b8;
	}
	.menu-audio-foot {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding-top: 2px;
	}
	.menu-audio-track {
		font-size: 10px;
		font-weight: 600;
		color: #7dd3fc;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.preset-strip {
		display: flex;
		align-items: center;
		gap: 5px;
	}
	.preset-chip {
		flex: 1;
		height: 26px;
		padding: 0 7px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(15, 23, 42, 0.78);
		color: #cbd5e1;
		font-size: 10.5px;
		font-weight: 700;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.preset-chip.icon-only {
		flex: 0 0 28px;
		padding: 0;
	}
	.preset-chip:hover {
		border-color: rgba(56, 189, 248, 0.48);
		color: #f8fafc;
	}
	.preset-chip.active {
		background: rgba(14, 165, 233, 0.28);
		border-color: rgba(56, 189, 248, 0.6);
		color: #7dd3fc;
	}
	.menu-window-grid {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 5px;
	}
	.menu-win-item {
		display: flex;
		align-items: center;
		gap: 6px;
		padding: 6px 8px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.18);
		background: rgba(15, 23, 42, 0.68);
		color: #94a3b8;
		font-size: 10.8px;
		font-weight: 600;
		cursor: pointer;
		text-align: left;
	}
	.menu-win-item span {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.menu-win-item:hover {
		border-color: rgba(56, 189, 248, 0.42);
		color: #e2e8f0;
	}
	.menu-win-item.active {
		background: rgba(14, 165, 233, 0.22);
		border-color: rgba(56, 189, 248, 0.52);
		color: #e0f2fe;
	}
	.star-row {
		border-color: rgba(250, 204, 21, 0.28);
	}
	.star-row:hover {
		border-color: rgba(250, 204, 21, 0.62);
		background: rgba(250, 204, 21, 0.1);
	}
	.star-accent {
		color: #facc15;
		display: inline-flex;
	}

	/* Audio Control & Popover */
	.audio-control {
		position: relative;
		display: inline-flex;
		align-items: center;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(15, 23, 42, 0.75);
	}
	.audio-btn,
	.audio-caret {
		height: 30px;
		border: none;
		background: transparent;
		color: #cbd5e1;
		font-size: 11px;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		gap: 5px;
	}
	.audio-btn {
		padding: 0 8px;
		border-radius: 7px 0 0 7px;
	}
	.audio-btn.active {
		color: #7dd3fc;
		background: rgba(14, 165, 233, 0.18);
	}
	.audio-btn.muted {
		color: #94a3b8;
	}
	.audio-label {
		max-width: 96px;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.audio-caret {
		padding: 0 5px;
		border-left: 1px solid rgba(148, 163, 184, 0.16);
		border-radius: 0 7px 7px 0;
		color: #94a3b8;
	}
	.audio-caret:hover,
	.audio-btn:hover {
		background: rgba(56, 189, 248, 0.14);
	}
	.audio-popover {
		position: absolute;
		top: calc(100% + 8px);
		right: 0;
		width: 248px;
		padding: 12px;
		border-radius: 12px;
		background: rgba(9, 14, 26, 0.94);
		border: 1px solid rgba(56, 189, 248, 0.3);
		box-shadow: 0 18px 42px rgba(0, 0, 0, 0.55);
		backdrop-filter: blur(14px);
		display: flex;
		flex-direction: column;
		gap: 10px;
		z-index: 32;
	}
	.audio-pop-head {
		display: flex;
		flex-direction: column;
		gap: 3px;
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.08em;
		color: #94a3b8;
	}
	.audio-now-playing {
		font-size: 11px;
		font-weight: 600;
		letter-spacing: 0;
		color: #7dd3fc;
	}
	.audio-slider-row {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 11px;
		color: #cbd5e1;
	}
	.audio-slider-row input[type="range"] {
		width: 100%;
		accent-color: #38bdf8;
	}
	.audio-check-row {
		display: flex;
		align-items: center;
		gap: 8px;
		font-size: 11px;
		color: #cbd5e1;
		cursor: pointer;
	}

	.mp-control {
		position: relative;
		display: inline-flex;
		align-items: center;
	}
	.mp-mobile-btn {
		position: relative;
	}
	.mp-mobile-btn.mp-live {
		border-color: rgba(34, 197, 94, 0.55);
		background: rgba(21, 128, 61, 0.3);
	}
	.mp-mobile-dot {
		position: absolute;
		top: 3px;
		right: 3px;
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: #38bdf8;
	}
	.connect-pill {
		display: inline-flex;
		align-items: center;
		gap: 7px;
		height: 32px;
		padding: 0 12px;
		border-radius: 999px;
		border: 1px solid rgba(56, 189, 248, 0.35);
		background: rgba(14, 116, 144, 0.22);
		color: #bae6fd;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
	}
	.connect-pill.connected {
		border-color: rgba(34, 197, 94, 0.5);
		background: rgba(21, 128, 61, 0.28);
		color: #bbf7d0;
	}

	/* Floating Docks & Panels */
	.dock {
		position: fixed;
		top: 58px;
		max-height: calc(100dvh - 100px);
		z-index: 15;
		display: flex;
		flex-direction: column;
		gap: 8px;
		overflow-y: auto;
		scrollbar-width: thin;
		pointer-events: auto;
	}
	.dock-left {
		left: 12px;
		width: 288px;
	}
	.dock-right {
		right: 12px;
		width: 282px;
	}

	.panel {
		padding: 9px 11px;
		border-radius: 12px;
		background: rgba(9, 14, 26, 0.78);
		border: 1px solid rgba(148, 163, 184, 0.16);
		backdrop-filter: blur(12px);
	}
	.panel-header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 6px;
		margin-bottom: 7px;
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.08em;
		color: #94a3b8;
	}
	.panel-title-group {
		display: inline-flex;
		align-items: center;
		gap: 5px;
	}
	.panel-header-right {
		display: inline-flex;
		align-items: center;
		gap: 5px;
	}
	.panel-close-btn {
		width: 20px;
		height: 20px;
		padding: 0;
		border-radius: 5px;
		border: 1px solid transparent;
		background: transparent;
		color: #64748b;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.panel-close-btn:hover {
		border-color: rgba(148, 163, 184, 0.28);
		background: rgba(30, 41, 59, 0.75);
		color: #e2e8f0;
	}
	.sub-divider {
		height: 1px;
		margin: 7px 0;
		background: rgba(148, 163, 184, 0.13);
	}

	.tag {
		padding: 2px 6px;
		border-radius: 999px;
		font-size: 9px;
		background: rgba(51, 65, 85, 0.7);
		color: #cbd5e1;
	}
	.tag.ok {
		background: rgba(21, 128, 61, 0.35);
		color: #86efac;
	}
	.tag.warn {
		background: rgba(180, 83, 9, 0.38);
		color: #fde68a;
	}

	.media-grid {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 8px;
	}
	.face-box,
	.cam-box {
		position: relative;
		border-radius: 8px;
		overflow: hidden;
		background: #020617;
		border: 1px solid rgba(148, 163, 184, 0.22);
		aspect-ratio: 16 / 10;
	}
	.face-box canvas,
	.cam-box img {
		width: 100%;
		height: 100%;
		object-fit: cover;
		display: block;
	}
	.cam-placeholder {
		width: 100%;
		height: 100%;
		display: flex;
		align-items: center;
		justify-content: center;
		font-size: 10px;
		color: #64748b;
	}
	.media-label {
		position: absolute;
		bottom: 4px;
		left: 5px;
		font-size: 9px;
		padding: 1px 4px;
		border-radius: 4px;
		background: rgba(2, 6, 23, 0.75);
		color: #94a3b8;
	}
	.snap-btn {
		position: absolute;
		bottom: 4px;
		right: 4px;
		padding: 3px 6px;
		border-radius: 5px;
		border: 1px solid rgba(56, 189, 248, 0.45);
		background: rgba(2, 6, 23, 0.82);
		color: #7dd3fc;
		font-size: 10px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		gap: 4px;
	}

	.drive-toolbar {
		display: flex;
		align-items: center;
		gap: 5px;
		margin-bottom: 8px;
		flex-wrap: wrap;
	}
	.speed-slider {
		margin-left: auto;
		display: flex;
		align-items: center;
		gap: 5px;
		font-size: 10px;
		color: #94a3b8;
	}
	.speed-slider input {
		width: 62px;
		accent-color: #38bdf8;
	}

	.drive-area {
		display: grid;
		grid-template-columns: 98px 1fr;
		gap: 8px;
		align-items: center;
	}
	.joystick {
		position: relative;
		width: 96px;
		height: 96px;
		border-radius: 50%;
		background: radial-gradient(circle, rgba(30, 41, 59, 0.85), rgba(15, 23, 42, 0.95));
		border: 1px solid rgba(56, 189, 248, 0.3);
		touch-action: none;
		cursor: crosshair;
	}
	.joy-cross-h,
	.joy-cross-v {
		position: absolute;
		background: rgba(148, 163, 184, 0.16);
		pointer-events: none;
	}
	.joy-cross-h {
		left: 10px;
		right: 10px;
		top: 50%;
		height: 1px;
	}
	.joy-cross-v {
		top: 10px;
		bottom: 10px;
		left: 50%;
		width: 1px;
	}
	.joy-knob {
		position: absolute;
		top: 50%;
		left: 50%;
		width: 26px;
		height: 26px;
		margin-left: -13px;
		margin-top: -13px;
		border-radius: 50%;
		background: linear-gradient(145deg, #38bdf8, #0284c7);
		border: 2px solid #e0f2fe;
		box-shadow: 0 4px 12px rgba(14, 165, 233, 0.5);
		pointer-events: none;
	}
	.joy-label {
		position: absolute;
		font-size: 8px;
		font-weight: 700;
		color: #64748b;
		pointer-events: none;
	}
	.joy-label.top {
		top: 4px;
		left: 50%;
		transform: translateX(-50%);
	}
	.joy-label.bottom {
		bottom: 4px;
		left: 50%;
		transform: translateX(-50%);
	}
	.joy-label.left {
		left: 5px;
		top: 50%;
		transform: translateY(-50%);
	}
	.joy-label.right {
		right: 5px;
		top: 50%;
		transform: translateY(-50%);
	}

	.quick-drive {
		display: flex;
		flex-direction: column;
		gap: 4px;
	}
	.dpad-row,
	.posture-row {
		display: flex;
		justify-content: center;
		gap: 4px;
	}
	.posture-row {
		margin-top: 3px;
	}
	.icon-drive-btn {
		min-width: 34px;
		min-height: 26px;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
	}

	/* Icon Tile Grids (Poses & Visor Expressions) */
	.icon-tile-grid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(32px, 1fr));
		gap: 4px;
	}
	.icon-tile-grid.with-labels {
		display: flex;
		flex-wrap: wrap;
	}
	.icon-tile {
		height: 30px;
		min-width: 32px;
		padding: 0 6px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.2);
		background: rgba(15, 23, 42, 0.8);
		color: #cbd5e1;
		font-size: 10px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
		text-transform: capitalize;
		transition: all 0.12s ease;
	}
	.icon-tile:hover:not(:disabled) {
		border-color: rgba(56, 189, 248, 0.58);
		background: rgba(30, 41, 59, 0.94);
		color: #f8fafc;
	}
	.icon-tile.active {
		background: rgba(14, 165, 233, 0.32);
		border-color: #38bdf8;
		color: #e0f2fe;
	}

	.btn {
		padding: 6px 10px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.25);
		background: rgba(30, 41, 59, 0.85);
		color: #e2e8f0;
		font-size: 11px;
		font-weight: 600;
		cursor: pointer;
	}
	.btn:hover:not(:disabled) {
		background: rgba(51, 65, 85, 0.95);
		border-color: rgba(56, 189, 248, 0.45);
	}
	.btn:disabled {
		opacity: 0.45;
		cursor: not-allowed;
	}
	.btn.sm {
		padding: 4px 7px;
		font-size: 10px;
	}
	.btn.primary {
		background: rgba(14, 165, 233, 0.3);
		border-color: rgba(56, 189, 248, 0.55);
		color: #e0f2fe;
	}
	.btn.danger {
		background: rgba(185, 28, 28, 0.35);
		border-color: rgba(248, 113, 113, 0.55);
		color: #fecaca;
	}
	.stop-btn {
		background: rgba(217, 119, 6, 0.28);
		border-color: rgba(251, 191, 36, 0.45);
		color: #fef3c7;
	}
	.icon-text-btn {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
	}

	.chip {
		padding: 4px 8px;
		border-radius: 6px;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(15, 23, 42, 0.8);
		color: #cbd5e1;
		font-size: 10px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		gap: 5px;
	}
	.chip:hover:not(:disabled) {
		border-color: rgba(56, 189, 248, 0.55);
		color: #f8fafc;
	}
	.chip.active {
		background: rgba(14, 165, 233, 0.32);
		border-color: #38bdf8;
		color: #e0f2fe;
	}

	.neural-meta {
		display: flex;
		justify-content: space-between;
		gap: 6px;
		margin: 7px 0;
		padding: 5px 0;
		border-top: 1px solid rgba(148, 163, 184, 0.14);
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
		font-size: 10px;
		color: #94a3b8;
	}
	.neural-meta strong {
		color: #e2e8f0;
		font-weight: 600;
	}

	.metric-grid {
		display: grid;
		grid-template-columns: repeat(2, 1fr);
		gap: 5px;
		margin-bottom: 7px;
	}
	.metric {
		padding: 5px 7px;
		border-radius: 7px;
		background: rgba(15, 23, 42, 0.72);
		border: 1px solid rgba(148, 163, 184, 0.12);
		display: flex;
		justify-content: space-between;
		align-items: baseline;
		font-size: 11px;
	}
	.metric span {
		color: #94a3b8;
		font-size: 10px;
	}
	.metric strong {
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		color: #f1f5f9;
	}
	.foot-row {
		display: grid;
		grid-template-columns: repeat(4, 1fr);
		gap: 5px;
		margin-bottom: 6px;
	}
	.foot-pill {
		padding: 3px 0;
		border-radius: 6px;
		text-align: center;
		font-size: 10px;
		font-weight: 700;
		background: rgba(15, 23, 42, 0.8);
		border: 1px solid rgba(148, 163, 184, 0.16);
		color: #64748b;
	}
	.foot-pill.contact {
		background: rgba(21, 128, 61, 0.35);
		border-color: rgba(74, 222, 128, 0.5);
		color: #86efac;
	}

	.servo-list {
		display: flex;
		flex-direction: column;
		gap: 3px;
	}
	.servo-row {
		display: grid;
		grid-template-columns: 78px 1fr 38px;
		align-items: center;
		gap: 6px;
		padding: 3px 5px;
		border-radius: 5px;
		border: 1px solid transparent;
		background: rgba(15, 23, 42, 0.55);
		color: #cbd5e1;
		font-size: 10px;
		cursor: pointer;
		text-align: left;
	}
	.servo-row:hover {
		border-color: rgba(56, 189, 248, 0.35);
	}
	.servo-row.pinned,
	.servo-row.stalled {
		background: rgba(153, 27, 27, 0.35);
		border-color: rgba(248, 113, 113, 0.5);
		color: #fecaca;
	}
	.servo-name {
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.servo-bar {
		position: relative;
		height: 6px;
		border-radius: 999px;
		background: rgba(51, 65, 85, 0.7);
		overflow: hidden;
	}
	.servo-fill {
		height: 100%;
		background: linear-gradient(90deg, #0284c7, #38bdf8);
	}
	.servo-row.pinned .servo-fill,
	.servo-row.stalled .servo-fill {
		background: #ef4444;
	}
	.servo-cmd {
		position: absolute;
		top: 0;
		bottom: 0;
		width: 2px;
		background: #fde047;
	}
	.servo-val {
		text-align: right;
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		font-size: 9px;
	}

	.action-grid {
		display: grid;
		grid-template-columns: repeat(3, 1fr);
		gap: 5px;
	}
	.text-input {
		width: 100%;
		margin-bottom: 6px;
		padding: 6px 8px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.25);
		background: rgba(15, 23, 42, 0.9);
		color: #f1f5f9;
		font-size: 11px;
	}
	.record-row {
		display: flex;
	}
	.record-row .btn {
		width: 100%;
	}
	.link-btn {
		border: none;
		background: transparent;
		color: #38bdf8;
		font-size: 10px;
		cursor: pointer;
	}

	.bottom-pill {
		position: fixed;
		left: 12px;
		bottom: 8px;
		max-width: min(560px, calc(100vw - 24px));
		z-index: 14;
		display: inline-flex;
		align-items: center;
		gap: 12px;
		padding: 4px 10px;
		border-radius: 999px;
		background: rgba(9, 14, 26, 0.72);
		border: 1px solid rgba(148, 163, 184, 0.14);
		backdrop-filter: blur(8px);
		font-size: 10.5px;
		color: #94a3b8;
	}
	.status-log {
		color: #e2e8f0;
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		font-size: 10.5px;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.controls-hint {
		white-space: nowrap;
		color: #64748b;
	}

	.modal-backdrop {
		position: fixed;
		inset: 0;
		z-index: 35;
		display: flex;
		align-items: center;
		justify-content: center;
		background: rgba(2, 6, 23, 0.72);
		backdrop-filter: blur(5px);
	}
	.modal-card {
		width: min(490px, 92vw);
		max-height: 88dvh;
		overflow-y: auto;
		padding: 20px;
		border-radius: 14px;
		background: #0b1220;
		border: 1px solid rgba(56, 189, 248, 0.35);
		box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
		user-select: text;
	}
	.modal-header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		margin-bottom: 10px;
	}
	.modal-header h2 {
		margin: 0;
		font-size: 15px;
		color: #f8fafc;
		display: inline-flex;
		align-items: center;
		gap: 7px;
	}
	.close-btn {
		border: none;
		background: transparent;
		color: #94a3b8;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.modal-desc {
		margin: 0 0 12px;
		font-size: 12px;
		line-height: 1.5;
		color: #94a3b8;
	}
	.bc-presets {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		margin-bottom: 12px;
	}
	.bc-reconnect-row {
		margin: 2px 0 8px;
	}
	.field-group {
		display: flex;
		flex-direction: column;
		gap: 5px;
		margin-bottom: 10px;
	}
	.field-row {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 10px;
	}
	.field-group label {
		font-size: 11px;
		color: #cbd5e1;
	}
	.field-group input {
		padding: 8px 10px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.28);
		background: #020617;
		color: #f8fafc;
		font-size: 12px;
	}
	.modal-note {
		margin: 10px 0 14px;
		padding: 9px 11px;
		border-radius: 8px;
		background: rgba(14, 116, 144, 0.16);
		border: 1px solid rgba(56, 189, 248, 0.22);
		font-size: 11px;
		line-height: 1.45;
		color: #bae6fd;
	}
	.modal-actions {
		display: flex;
		justify-content: flex-end;
		gap: 8px;
	}
	.error-banner {
		margin: 8px 0;
		padding: 8px 10px;
		border-radius: 8px;
		background: rgba(185, 28, 28, 0.25);
		border: 1px solid rgba(248, 113, 113, 0.45);
		color: #fecaca;
		font-size: 11px;
	}
	.sr-only {
		position: absolute;
		width: 1px;
		height: 1px;
		overflow: hidden;
		clip: rect(0, 0, 0, 0);
	}

	/* === Mobile Layout Styles === */
	.top-bar.mobile {
		top: max(6px, env(safe-area-inset-top));
		left: max(8px, env(safe-area-inset-left));
		right: max(8px, env(safe-area-inset-right));
		padding: 5px 7px;
		gap: 0;
		flex-wrap: nowrap;
		border-radius: 11px;
		background: rgba(9, 14, 26, 0.82);
	}
	.mobile-top-row {
		width: 100%;
		display: flex;
		align-items: center;
		gap: 4px;
		min-width: 0;
	}
	.mobile-top-row .brand-dot {
		flex: 0 0 auto;
		width: 7px;
		height: 7px;
	}
	.mobile-select-wrap {
		display: flex;
		min-width: 0;
	}
	.mobile-select-wrap.robot {
		flex: 0 0 48px;
	}
	.mobile-select-wrap.level {
		flex: 1 1 124px;
		min-width: 104px;
	}
	.mobile-select-wrap select {
		width: 100%;
		height: 32px;
		padding: 0 5px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.25);
		background: rgba(15, 23, 42, 0.9);
		color: #f1f5f9;
		font-size: 12px;
		font-weight: 600;
		min-width: 0;
		text-overflow: ellipsis;
	}
	.mobile-top-btn {
		flex: 0 0 auto;
		height: 32px;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.24);
		background: rgba(15, 23, 42, 0.85);
		color: #e2e8f0;
		font-size: 11px;
		font-weight: 700;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		padding: 0 8px;
		-webkit-tap-highlight-color: transparent;
	}
	.mobile-top-btn.icon {
		width: 30px;
		padding: 0;
	}
	.mobile-top-btn.active {
		border-color: rgba(56, 189, 248, 0.55);
		background: rgba(14, 165, 233, 0.24);
		color: #7dd3fc;
	}

	/* Unified Mobile Cockpit Dock: [Control Pad (left)] + [Chat Box (filling right)] */
	.mobile-cockpit-dock {
		position: fixed;
		left: max(8px, env(safe-area-inset-left));
		right: max(8px, env(safe-area-inset-right));
		bottom: calc(48px + env(safe-area-inset-bottom));
		z-index: 18;
		display: flex;
		flex-direction: row;
		align-items: flex-end;
		justify-content: space-between;
		gap: 8px;
		pointer-events: none;
	}
	.mobile-drive-pad {
		flex: 0 0 auto;
		display: flex;
		align-items: flex-end;
		pointer-events: none;
	}
	.mobile-joystick {
		pointer-events: auto;
		flex: 0 0 auto;
		width: 92px;
		height: 92px;
		background: radial-gradient(circle, rgba(15, 23, 42, 0.56), rgba(7, 11, 20, 0.78));
		border: 1.5px solid rgba(56, 189, 248, 0.44);
		box-shadow: 0 8px 22px rgba(0, 0, 0, 0.42);
		backdrop-filter: blur(6px);
	}
	.mobile-joy-knob {
		width: 26px;
		height: 26px;
		margin-left: -13px;
		margin-top: -13px;
	}
	.mobile-comms-bar {
		pointer-events: auto;
		flex: 1 1 auto;
		min-width: 0;
		min-height: 92px;
		display: flex;
		flex-direction: column;
		justify-content: space-between;
		border-radius: 13px;
		background: rgba(8, 13, 24, 0.8);
		border: 1px solid rgba(148, 163, 184, 0.22);
		backdrop-filter: blur(10px);
		box-shadow: 0 8px 22px rgba(0, 0, 0, 0.42);
		overflow: hidden;
		user-select: text;
	}
	.mobile-comms-feed-wrap {
		flex: 1 1 auto;
		display: flex;
		align-items: flex-start;
		gap: 4px;
		padding: 6px 6px 4px 9px;
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
		background: rgba(15, 23, 42, 0.44);
	}
	.comms-messages.mobile-comms-messages {
		flex: 1 1 auto;
		min-height: 42px;
		max-height: 46px;
		padding: 0;
		gap: 3px;
		font-size: 11.5px;
		line-height: 1.3;
		overflow-y: auto;
		scrollbar-width: thin;
	}
	.comms-messages.mobile-comms-messages.expanded {
		max-height: 128px;
	}
	.mobile-comms-empty {
		display: flex;
		align-items: center;
		gap: 6px;
		min-height: 40px;
		color: #94a3b8;
		font-size: 11px;
		line-height: 1.3;
	}
	.mobile-comms-feed-tools {
		flex: 0 0 auto;
		display: flex;
		align-items: center;
		gap: 3px;
	}
	.mobile-expand-btn {
		width: 22px;
		height: 22px;
		padding: 0;
		font-size: 10px;
		font-weight: 700;
	}
	.mobile-comms-form {
		display: flex;
		align-items: center;
		gap: 4px;
		padding: 4px 5px;
	}
	.comms-mic-btn.mobile {
		width: 28px;
		height: 28px;
		border-radius: 7px;
	}
	.comms-input.mobile {
		height: 28px;
		padding: 0 8px;
		border-radius: 7px;
		font-size: 16px;
	}
	.comms-input.mobile::placeholder {
		font-size: 12px;
		color: #94a3b8;
	}
	.comms-send-btn.mobile {
		height: 28px;
		min-width: 30px;
		padding: 0 7px;
		border-radius: 7px;
	}
	.mobile-hide-btn {
		width: 22px;
		height: 22px;
		flex-shrink: 0;
	}
	.mobile-reopen-comms-pill {
		pointer-events: auto;
		position: relative;
		height: 32px;
		padding: 0 11px;
		border-radius: 999px;
		border: 1px solid rgba(56, 189, 248, 0.35);
		background: rgba(9, 14, 26, 0.8);
		backdrop-filter: blur(8px);
		color: #cbd5e1;
		font-size: 11px;
		font-weight: 700;
		display: inline-flex;
		align-items: center;
		gap: 5px;
		cursor: pointer;
	}

	.mobile-sheet {
		position: fixed;
		left: max(8px, env(safe-area-inset-left));
		right: max(8px, env(safe-area-inset-right));
		bottom: calc(48px + env(safe-area-inset-bottom));
		max-height: 46dvh;
		z-index: 18;
		display: flex;
		flex-direction: column;
		border-radius: 14px;
		background: rgba(9, 14, 26, 0.88);
		border: 1px solid rgba(148, 163, 184, 0.22);
		backdrop-filter: blur(14px);
		box-shadow: 0 -10px 32px rgba(0, 0, 0, 0.5);
		overflow: hidden;
	}
	.mobile-sheet-head {
		flex: 0 0 auto;
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 8px 12px;
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
		background: rgba(15, 23, 42, 0.55);
	}
	.mobile-sheet-title {
		display: flex;
		align-items: center;
		gap: 7px;
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.09em;
		color: #cbd5e1;
	}
	.mobile-sheet-close {
		width: 26px;
		height: 26px;
		border-radius: 6px;
		border: 1px solid rgba(148, 163, 184, 0.2);
		background: rgba(30, 41, 59, 0.7);
		color: #cbd5e1;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.mobile-sheet-body {
		flex: 1 1 auto;
		overflow-y: auto;
		-webkit-overflow-scrolling: touch;
		padding: 10px 12px 12px;
		display: flex;
		flex-direction: column;
		gap: 10px;
	}
	.mobile-engine-strip {
		display: flex;
		align-items: center;
		gap: 6px;
		flex-wrap: wrap;
	}
	.mobile-speed-wrap {
		margin-left: auto;
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 11px;
		color: #cbd5e1;
	}
	.mobile-speed-wrap input {
		width: 86px;
		accent-color: #38bdf8;
	}
	.mobile-media-row {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 8px;
	}
	.mobile-media-box {
		width: 100%;
		aspect-ratio: auto;
		height: 74px;
	}
	.m-chip {
		min-height: 30px;
		padding: 5px 10px;
		font-size: 11px;
	}
	.mobile-metric-strip {
		display: grid;
		grid-template-columns: repeat(4, 1fr);
		gap: 5px;
	}
	.mobile-metric-strip .metric {
		flex-direction: column;
		align-items: flex-start;
		gap: 2px;
		padding: 5px 7px;
	}
	.mobile-foot-row {
		margin-top: -2px;
	}
	.mobile-servo-row {
		min-height: 30px;
		padding: 5px 7px;
		font-size: 11px;
	}
	.mobile-action-grid {
		grid-template-columns: repeat(3, 1fr);
		gap: 6px;
	}
	.m-btn {
		min-height: 34px;
		padding: 6px 8px;
		font-size: 11px;
	}
	.mobile-audio-box {
		display: flex;
		flex-direction: column;
		gap: 8px;
		padding: 8px 10px;
		border-radius: 9px;
		background: rgba(15, 23, 42, 0.65);
		border: 1px solid rgba(148, 163, 184, 0.14);
	}
	.mobile-connect-row {
		display: flex;
	}
	.mobile-connect-btn {
		width: 100%;
		justify-content: center;
		height: 34px;
	}
	.mobile-status-inline {
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		font-size: 10px;
		color: #94a3b8;
		padding-top: 2px;
	}

	/* Single Bottom Icon-Only Emote & Action Bar */
	.mobile-emote-bar {
		position: fixed;
		left: 0;
		right: 0;
		bottom: 0;
		z-index: 20;
		display: flex;
		align-items: center;
		gap: 6px;
		padding: 5px max(8px, env(safe-area-inset-right))
			max(6px, env(safe-area-inset-bottom)) max(8px, env(safe-area-inset-left));
		background: rgba(9, 14, 26, 0.88);
		border-top: 1px solid rgba(148, 163, 184, 0.2);
		backdrop-filter: blur(14px);
	}
	.mobile-emote-pinned {
		flex: 0 0 auto;
		display: flex;
		align-items: center;
		gap: 4px;
	}
	.mobile-emote-sep {
		flex: 0 0 1px;
		height: 18px;
		background: rgba(148, 163, 184, 0.22);
	}
	.mobile-emote-scroll {
		flex: 1 1 auto;
		min-width: 0;
		display: flex;
		align-items: center;
		gap: 4px;
		overflow-x: auto;
		-webkit-overflow-scrolling: touch;
		scrollbar-width: none;
	}
	.mobile-emote-scroll::-webkit-scrollbar {
		display: none;
	}
	.m-emote-btn {
		flex: 0 0 auto;
		width: 31px;
		height: 31px;
		padding: 0;
		border-radius: 8px;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(30, 41, 59, 0.75);
		color: #cbd5e1;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		-webkit-tap-highlight-color: transparent;
		transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease;
	}
	.m-emote-btn.active,
	.m-emote-btn.mode.active {
		background: rgba(14, 165, 233, 0.34);
		border-color: #38bdf8;
		color: #e0f2fe;
	}
	.m-emote-btn.primary {
		background: rgba(14, 165, 233, 0.26);
		border-color: rgba(56, 189, 248, 0.52);
		color: #e0f2fe;
	}
	.m-emote-btn.stop {
		background: rgba(217, 119, 6, 0.28);
		border-color: rgba(251, 191, 36, 0.48);
		color: #fef3c7;
	}
	.m-emote-btn.danger {
		background: rgba(185, 28, 28, 0.34);
		border-color: rgba(248, 113, 113, 0.54);
		color: #fecaca;
	}

	@media (max-width: 900px) {
		.text-input {
			font-size: 16px;
		}
	}

	@media (max-width: 520px) {
		.field-row {
			grid-template-columns: 1fr;
		}
	}

	@media (max-height: 520px) and (pointer: coarse) {
		.top-bar.mobile {
			padding: 4px 8px;
		}
		.mobile-select-wrap select,
		.mobile-top-btn {
			height: 28px;
			font-size: 11px;
		}
		.mobile-emote-bar {
			padding: 4px max(8px, env(safe-area-inset-right))
				max(4px, env(safe-area-inset-bottom)) max(8px, env(safe-area-inset-left));
		}
		.mobile-emote-scroll {
			justify-content: center;
		}
		.m-emote-btn {
			width: 29px;
			height: 29px;
		}
		.mobile-cockpit-dock {
			bottom: calc(43px + env(safe-area-inset-bottom));
		}
		.mobile-joystick {
			width: 82px;
			height: 82px;
		}
		.mobile-comms-bar {
			min-height: 82px;
		}
		.comms-messages.mobile-comms-messages {
			min-height: 34px;
			max-height: 38px;
		}
		.comms-messages.mobile-comms-messages.expanded {
			max-height: 82px;
		}
		.mobile-sheet {
			bottom: calc(43px + env(safe-area-inset-bottom));
			max-height: 58dvh;
		}
	}

	/* Comms Feed HUD (Desktop) */
	.comms-hud {
		position: fixed;
		left: 50%;
		bottom: 38px;
		transform: translateX(-50%);
		width: min(440px, calc(100vw - 600px));
		min-width: 310px;
		max-height: 230px;
		z-index: 28;
		display: flex;
		flex-direction: column;
		border-radius: 14px;
		background: rgba(8, 13, 24, 0.84);
		border: 1px solid rgba(148, 163, 184, 0.22);
		backdrop-filter: blur(12px);
		box-shadow: 0 12px 32px rgba(0, 0, 0, 0.5);
		overflow: hidden;
		user-select: text;
	}
	.comms-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 6px 10px;
		border-bottom: 1px solid rgba(148, 163, 184, 0.14);
		background: rgba(15, 23, 42, 0.65);
		font-size: 11px;
	}
	.comms-title-group {
		display: flex;
		align-items: center;
		gap: 6px;
		min-width: 0;
	}
	.comms-title-group strong {
		letter-spacing: 0.06em;
		color: #e2e8f0;
		font-size: 10.5px;
	}
	.comms-sub {
		color: #94a3b8;
		font-size: 11px;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.comms-status-dot {
		width: 7px;
		height: 7px;
		border-radius: 50%;
		background: #64748b;
		flex-shrink: 0;
	}
	.comms-status-dot.online {
		background: #22c55e;
		box-shadow: 0 0 6px rgba(34, 197, 94, 0.7);
	}
	.comms-head-actions {
		display: flex;
		align-items: center;
		gap: 4px;
	}
	.comms-mini-btn {
		width: 22px;
		height: 22px;
		padding: 0;
		border-radius: 6px;
		border: 1px solid rgba(148, 163, 184, 0.22);
		background: rgba(15, 23, 42, 0.6);
		color: #cbd5e1;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.comms-mini-btn:hover {
		border-color: rgba(56, 189, 248, 0.5);
		color: #f8fafc;
	}
	.comms-messages {
		flex: 1;
		min-height: 70px;
		max-height: 144px;
		overflow-y: auto;
		padding: 8px 10px;
		display: flex;
		flex-direction: column;
		gap: 5px;
		font-size: 12.5px;
		line-height: 1.38;
	}
	.comms-empty {
		margin: auto 0;
		color: #94a3b8;
		font-size: 11.5px;
		text-align: center;
	}
	.comms-line {
		word-break: break-word;
	}
	.comms-sender {
		font-weight: 700;
		margin-right: 5px;
		color: #38bdf8;
	}
	.comms-sender[data-role="robot"] {
		color: #34d399;
	}
	.comms-sender[data-role="peer"] {
		color: #c084fc;
	}
	.comms-sender[data-role="system"] {
		color: #fbbf24;
	}
	.comms-text {
		color: #f1f5f9;
	}
	.comms-line[data-role="system"] .comms-text {
		color: #fde68a;
		font-size: 11.5px;
	}
	.comms-form {
		display: flex;
		align-items: center;
		gap: 6px;
		padding: 6px 8px;
		border-top: 1px solid rgba(148, 163, 184, 0.16);
		background: rgba(15, 23, 42, 0.72);
	}
	.comms-mic-btn {
		width: 30px;
		height: 28px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.28);
		background: rgba(15, 23, 42, 0.85);
		color: #e2e8f0;
		cursor: pointer;
		flex-shrink: 0;
		display: inline-flex;
		align-items: center;
		justify-content: center;
	}
	.comms-mic-btn.listening {
		border-color: rgba(248, 113, 113, 0.85);
		background: rgba(185, 28, 28, 0.55);
		color: #fecaca;
	}
	.comms-input {
		flex: 1;
		min-width: 0;
		height: 28px;
		padding: 0 9px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.28);
		background: rgba(7, 11, 20, 0.85);
		color: #f8fafc;
		font-size: 12.5px;
		outline: none;
	}
	.comms-input:focus {
		border-color: rgba(56, 189, 248, 0.7);
	}
	.comms-send-btn {
		height: 28px;
		min-width: 32px;
		padding: 0 9px;
		border-radius: 7px;
		border: 1px solid rgba(56, 189, 248, 0.55);
		background: rgba(14, 116, 144, 0.45);
		color: #e0f2fe;
		font-size: 12px;
		font-weight: 600;
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 5px;
	}
	.comms-send-btn:disabled {
		opacity: 0.45;
		cursor: default;
	}

	/* Achievements Pill, Window & Interactive Toast Banner */
	.achv-top-btn {
		gap: 5px;
	}
	.achv-count-pill {
		padding: 1px 6px;
		border-radius: 999px;
		background: rgba(250, 204, 21, 0.18);
		border: 1px solid rgba(250, 204, 21, 0.42);
		color: #fde047;
		font-size: 10px;
		font-weight: 700;
	}

	.interaction-toast {
		position: fixed;
		top: 58px;
		left: 50%;
		transform: translateX(-50%);
		z-index: 65;
		display: flex;
		align-items: center;
		gap: 11px;
		max-width: min(540px, calc(100vw - 24px));
		padding: 10px 14px;
		border-radius: 12px;
		background: rgba(9, 15, 28, 0.92);
		backdrop-filter: blur(12px);
		border: 1px solid rgba(56, 189, 248, 0.55);
		box-shadow: 0 12px 32px rgba(0, 0, 0, 0.55);
		pointer-events: auto;
	}
	.interaction-toast[data-kind="achievement"] {
		border-color: rgba(74, 222, 128, 0.78);
		box-shadow: 0 12px 34px rgba(22, 163, 74, 0.28);
	}
	.interaction-toast[data-kind="joke"] {
		border-color: rgba(250, 204, 21, 0.8);
		box-shadow: 0 12px 34px rgba(202, 138, 4, 0.28);
	}
	.interaction-toast[data-kind="hazard"] {
		background: rgba(42, 10, 16, 0.94);
		border-color: rgba(248, 113, 113, 0.9);
		box-shadow: 0 12px 36px rgba(220, 38, 38, 0.42);
	}
	.toast-icon {
		font-size: 22px;
		flex-shrink: 0;
	}
	.toast-body {
		flex: 1;
		min-width: 0;
	}
	.toast-title {
		font-size: 12.5px;
		font-weight: 700;
		color: #f8fafc;
		margin-bottom: 2px;
	}
	.interaction-toast[data-kind="achievement"] .toast-title {
		color: #86efac;
	}
	.interaction-toast[data-kind="joke"] .toast-title {
		color: #fde047;
	}
	.interaction-toast[data-kind="hazard"] .toast-title {
		color: #fca5a5;
	}
	.toast-msg {
		font-size: 11.8px;
		color: #cbd5e1;
		line-height: 1.35;
	}
	.toast-close {
		background: transparent;
		border: none;
		color: #94a3b8;
		cursor: pointer;
		padding: 4px;
		display: inline-flex;
	}

	.achv-backdrop {
		backdrop-filter: none;
		background: rgba(2, 6, 23, 0.62);
	}
	.achv-card {
		width: min(640px, calc(100vw - 24px));
		max-height: min(82vh, 720px);
		display: flex;
		flex-direction: column;
	}
	.achv-sub {
		font-size: 11.5px;
		color: #94a3b8;
		margin-top: 2px;
	}
	.achv-progress-bar-row {
		display: flex;
		align-items: center;
		gap: 10px;
		margin: 10px 0;
	}
	.achv-progress-track {
		flex: 1;
		height: 8px;
		border-radius: 999px;
		background: rgba(30, 41, 59, 0.9);
		overflow: hidden;
		border: 1px solid rgba(148, 163, 184, 0.2);
	}
	.achv-progress-fill {
		height: 100%;
		border-radius: 999px;
		background: linear-gradient(90deg, #38bdf8, #4ade80);
		transition: width 0.25s ease;
	}
	.achv-progress-text {
		font-size: 12px;
		font-weight: 700;
		color: #e2e8f0;
		white-space: nowrap;
	}
	.achv-toolbar {
		display: flex;
		align-items: center;
		gap: 8px;
		margin-bottom: 10px;
	}
	.achv-list {
		display: flex;
		flex-direction: column;
		gap: 8px;
		overflow-y: auto;
		padding-right: 4px;
	}
	.achv-item {
		display: flex;
		align-items: flex-start;
		gap: 11px;
		padding: 10px 12px;
		border-radius: 10px;
		background: rgba(15, 23, 42, 0.72);
		border: 1px solid rgba(148, 163, 184, 0.2);
	}
	.achv-item.unlocked {
		background: rgba(14, 44, 34, 0.62);
		border-color: rgba(74, 222, 128, 0.52);
	}
	.achv-item.mismatch {
		border-color: rgba(251, 146, 60, 0.38);
	}
	.achv-icon {
		font-size: 21px;
		line-height: 1.2;
		flex-shrink: 0;
	}
	.achv-content {
		flex: 1;
		min-width: 0;
	}
	.achv-title-row {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 6px;
		margin-bottom: 3px;
	}
	.achv-title {
		font-size: 13px;
		font-weight: 700;
		color: #f8fafc;
	}
	.achv-suit-pill {
		padding: 1px 7px;
		border-radius: 999px;
		font-size: 10.5px;
		font-weight: 600;
		background: rgba(56, 189, 248, 0.16);
		border: 1px solid rgba(56, 189, 248, 0.45);
		color: #7dd3fc;
	}
	.achv-suit-pill[data-suit="v3-heavyweight"] {
		background: rgba(245, 158, 11, 0.18);
		border-color: rgba(245, 158, 11, 0.5);
		color: #fcd34d;
	}
	.achv-suit-pill[data-suit="future-extreme"] {
		background: rgba(244, 63, 94, 0.18);
		border-color: rgba(251, 113, 133, 0.55);
		color: #fda4af;
	}
	.achv-rescue-counter-card {
		display: flex;
		align-items: center;
		gap: 10px;
		padding: 9px 12px;
		border-radius: 10px;
		background: linear-gradient(
			90deg,
			rgba(13, 148, 136, 0.24),
			rgba(14, 116, 144, 0.18)
		);
		border: 1px solid rgba(45, 212, 191, 0.48);
	}
	.achv-rescue-icon {
		font-size: 22px;
		line-height: 1;
		flex-shrink: 0;
	}
	.achv-rescue-copy {
		flex: 1;
		min-width: 0;
	}
	.achv-rescue-headline {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		font-size: 13px;
		font-weight: 700;
		color: #f0fdfa;
	}
	.achv-rescue-num {
		padding: 1px 9px;
		border-radius: 999px;
		background: rgba(20, 184, 166, 0.26);
		border: 1px solid rgba(94, 234, 212, 0.6);
		color: #5eead4;
		font-size: 12px;
	}
	.achv-rescue-sub {
		margin-top: 2px;
		font-size: 11.5px;
		color: #cbd5e1;
	}
	.achv-unlocked-pill {
		margin-left: auto;
		padding: 1px 8px;
		border-radius: 999px;
		background: rgba(34, 197, 94, 0.22);
		border: 1px solid rgba(74, 222, 128, 0.6);
		color: #86efac;
		font-size: 10.5px;
		font-weight: 700;
	}
	.achv-desc {
		font-size: 12px;
		color: #cbd5e1;
		line-height: 1.38;
	}
	.achv-progress-live {
		margin-top: 4px;
		font-size: 11px;
		font-weight: 600;
		color: #38bdf8;
	}
	.achv-quote {
		margin-top: 5px;
		font-size: 11.5px;
		font-style: italic;
		color: #fde68a;
	}
	.drone-alt-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 5px;
		margin-top: 4px;
		padding: 3px 4px;
		border-radius: 8px;
		background: rgba(14, 116, 144, 0.18);
		border: 1px solid rgba(56, 189, 248, 0.32);
	}
	.drone-alt-btn {
		flex: 1;
		font-weight: 700;
		font-size: 11px;
		touch-action: none;
		user-select: none;
	}
	.drone-alt-btn.active {
		background: rgba(14, 165, 233, 0.36);
		border-color: rgba(125, 211, 252, 0.85);
		color: #f0f9ff;
	}
	.drone-alt-readout {
		font-size: 10.5px;
		font-weight: 700;
		font-variant-numeric: tabular-nums;
		color: #7dd3fc;
		padding: 0 3px;
		white-space: nowrap;
	}
	.mobile-drive-pad {
		display: flex;
		align-items: center;
		gap: 6px;
	}
	.mobile-drone-alt-col {
		display: flex;
		flex-direction: column;
		align-items: center;
		justify-content: space-between;
		gap: 3px;
		padding: 3px;
		border-radius: 10px;
		background: rgba(8, 15, 28, 0.82);
		border: 1px solid rgba(56, 189, 248, 0.35);
	}
	.mobile-drone-alt-btn {
		width: 32px;
		height: 30px;
		border-radius: 7px;
		border: 1px solid rgba(148, 163, 184, 0.3);
		background: rgba(30, 41, 59, 0.85);
		color: #e2e8f0;
		font-size: 12px;
		font-weight: 700;
		cursor: pointer;
		touch-action: none;
		user-select: none;
	}
	.mobile-drone-alt-btn.active {
		background: rgba(14, 165, 233, 0.45);
		border-color: rgba(125, 211, 252, 0.9);
		color: #ffffff;
	}
	.mobile-drone-alt-val {
		font-size: 9.5px;
		font-weight: 700;
		font-variant-numeric: tabular-nums;
		color: #7dd3fc;
	}
	.phys-cam-hud {
		position: fixed;
		top: 64px;
		right: 16px;
		z-index: 62;
		width: min(360px, 90vw);
		background: rgba(8, 15, 28, 0.92);
		border: 1px solid rgba(34, 197, 94, 0.55);
		border-radius: 12px;
		box-shadow: 0 14px 36px rgba(0, 0, 0, 0.55);
		overflow: hidden;
		backdrop-filter: blur(8px);
	}
	.phys-cam-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 6px 10px;
		background: rgba(20, 83, 45, 0.35);
		border-bottom: 1px solid rgba(34, 197, 94, 0.25);
		font-size: 11px;
		font-weight: 700;
		color: #dcfce7;
	}
	.phys-cam-title {
		display: inline-flex;
		align-items: center;
		gap: 6px;
	}
	.phys-live-dot {
		width: 8px;
		height: 8px;
		border-radius: 999px;
		background: #22c55e;
		box-shadow: 0 0 8px #22c55e;
	}
	.phys-cam-actions {
		display: inline-flex;
		align-items: center;
		gap: 4px;
	}
	.phys-cam-btn {
		background: rgba(15, 23, 42, 0.8);
		border: 1px solid rgba(148, 163, 184, 0.3);
		color: #e2e8f0;
		border-radius: 6px;
		padding: 2px 7px;
		font-size: 10.5px;
		font-weight: 600;
		cursor: pointer;
	}
	.phys-cam-btn.stop {
		background: #dc2626;
		border-color: #f87171;
		color: #fff;
	}
	.phys-cam-stage {
		aspect-ratio: 4 / 3;
		background: #020617;
		display: flex;
		align-items: center;
		justify-content: center;
	}
	.phys-cam-stage img {
		width: 100%;
		height: 100%;
		object-fit: contain;
	}
	.phys-cam-empty {
		padding: 16px;
		text-align: center;
		font-size: 11.5px;
		color: #94a3b8;
	}
	.operator-gate-overlay {
		position: fixed;
		inset: 0;
		z-index: 220;
		background: radial-gradient(circle at 50% 25%, #0f172a 0%, #020617 75%);
		display: flex;
		align-items: center;
		justify-content: center;
		padding: 20px;
	}
	.operator-gate-card {
		width: min(430px, 94vw);
		background: rgba(9, 15, 26, 0.96);
		border: 1px solid rgba(56, 189, 248, 0.35);
		border-radius: 16px;
		padding: 28px 24px;
		box-shadow: 0 24px 64px rgba(0, 0, 0, 0.75);
		display: flex;
		flex-direction: column;
		gap: 14px;
		color: #e2e8f0;
	}
	.operator-gate-badge {
		align-self: flex-start;
		font-size: 10.5px;
		font-weight: 700;
		letter-spacing: 0.08em;
		color: #38bdf8;
		background: rgba(14, 165, 233, 0.14);
		border: 1px solid rgba(56, 189, 248, 0.35);
		border-radius: 6px;
		padding: 3px 8px;
	}
	.operator-gate-card h1 {
		margin: 0;
		font-size: 20px;
		font-weight: 800;
		letter-spacing: 0.03em;
		color: #f8fafc;
	}
	.operator-gate-desc {
		margin: 0;
		font-size: 13px;
		line-height: 1.5;
		color: #94a3b8;
	}
	.operator-gate-probing {
		font-size: 13px;
		color: #38bdf8;
		padding: 12px 0;
	}
	.operator-gate-error {
		background: rgba(220, 38, 38, 0.2);
		border: 1px solid rgba(248, 113, 113, 0.4);
		color: #fca5a5;
		border-radius: 8px;
		padding: 8px 12px;
		font-size: 12.5px;
	}
	.operator-gate-form {
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.operator-gate-field {
		display: flex;
		flex-direction: column;
		gap: 5px;
		font-size: 12px;
		font-weight: 600;
		color: #cbd5e1;
	}
	.operator-gate-field input,
	.operator-gate-advanced input {
		background: rgba(15, 23, 42, 0.95);
		border: 1px solid rgba(148, 163, 184, 0.3);
		border-radius: 8px;
		padding: 9px 11px;
		color: #f8fafc;
		font-size: 13.5px;
	}
	.operator-gate-advanced {
		font-size: 11.5px;
		color: #94a3b8;
	}
	.operator-gate-advanced summary {
		cursor: pointer;
		margin-bottom: 6px;
	}
	.operator-gate-advanced input {
		width: 100%;
		box-sizing: border-box;
	}
	.operator-gate-submit {
		background: #0284c7;
		border: 1px solid #38bdf8;
		color: #ffffff;
		border-radius: 9px;
		padding: 10px 14px;
		font-size: 13.5px;
		font-weight: 700;
		cursor: pointer;
	}
	.operator-gate-submit:disabled {
		opacity: 0.45;
		cursor: not-allowed;
	}
	.operator-gate-public-link {
		font-size: 12px;
		color: #7dd3fc;
		text-decoration: none;
		margin-top: 4px;
	}
	.operator-gate-public-link:hover {
		text-decoration: underline;
	}
</style>
