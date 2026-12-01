import { createBrowserHudStorage } from "@ainekio/engine/adapters/browser";
import {
	type HudPanelDescriptor,
	type HudStoragePort,
	type HudWorkspaceController,
	type HudWorkspacePreset,
	createHudWorkspace,
} from "@ainekio/engine/modules/ui";

export type HudIconName =
	| "menu"
	| "close"
	| "labels"
	| "eye"
	| "eye-off"
	| "layout"
	| "reset"
	| "book"
	| "github"
	| "star"
	| "external"
	| "chevron-down"
	| "clear"
	| "send"
	| "gamepad"
	| "sparkles"
	| "vision"
	| "camera"
	| "sliders"
	| "flask"
	| "chat"
	| "users"
	| "mic"
	| "mic-active"
	| "volume"
	| "volume-mute"
	| "music"
	| "trophy"
	| "plug"
	| "orbit"
	| "follow"
	| "pov"
	| "focus"
	| "arrow-up"
	| "arrow-down"
	| "arrow-left"
	| "arrow-right"
	| "stop"
	| "estop"
	| "turn"
	| "strafe"
	| "cpu"
	| "cog"
	| "record"
	| "balance"
	| "push"
	| "shake-wrench"
	| "pose-stand"
	| "pose-neutral"
	| "pose-sit"
	| "pose-lay"
	| "pose-crouch"
	| "pose-wave"
	| "pose-bow"
	| "pose-stretch"
	| "pose-shake"
	| "pose-dance"
	| "pose-cute"
	| "pose-nod"
	| "pose-point"
	| "pose-celebrate"
	| "pose-pushup"
	| "face-default"
	| "face-happy"
	| "face-excited"
	| "face-curious"
	| "face-surprised"
	| "face-love"
	| "face-cute"
	| "face-thinking"
	| "face-sleepy"
	| "face-sad"
	| "face-angry"
	| "face-confused"
	| "face-bored"
	| "face-freaky";

export type SimulatorPanelId =
	| "drive"
	| "poses"
	| "vision"
	| "telemetry"
	| "sandbox"
	| "comms";

export const SIMULATOR_HUD_STORAGE_KEY = "ainekio.simulator.hud.v2";

export const SIMULATOR_GITHUB_ENGINE_URL =
	"https://github.com/Greg-Aster/ainekio-engine";
export const SIMULATOR_GITHUB_BOT_URL =
	"https://github.com/Greg-Aster/Ainekio-bot";
export const SIMULATOR_DOCS_URL = "https://ainek.io/";

export const SIMULATOR_HUD_PANELS: readonly (HudPanelDescriptor<SimulatorPanelId> & {
	readonly icon: HudIconName;
})[] = [
	{
		id: "drive",
		title: "Drive Pad",
		description: "Joystick, gait mode, speed & quick directional controls",
		icon: "gamepad",
		defaultOpen: true,
	},
	{
		id: "poses",
		title: "Poses & Expressions",
		description: "Neural pose emotes & robot visor expressions",
		icon: "sparkles",
		defaultOpen: true,
	},
	{
		id: "vision",
		title: "Face & Chin Camera",
		description: "Live visor framebuffer & robot chin camera snapshot",
		icon: "vision",
		defaultOpen: false,
	},
	{
		id: "telemetry",
		title: "Telemetry & Servos",
		description: "IMU orientation, foot contacts & per-joint pin/stall bars",
		icon: "sliders",
		defaultOpen: false,
	},
	{
		id: "sandbox",
		title: "Physics & RL Recorder",
		description: "Wrench perturbations, self-leveling & 50 Hz .jsonl capture",
		icon: "flask",
		defaultOpen: false,
	},
	{
		id: "comms",
		title: "Comms Feed",
		description: "Ainekio OS & multiplayer room chat",
		icon: "chat",
		defaultOpen: true,
		autoOpenOnActivity: true,
	},
];

export const SIMULATOR_HUD_PRESETS: readonly HudWorkspacePreset<SimulatorPanelId>[] =
	[
		{
			id: "default",
			label: "Focused",
			description: "Compact Drive, Poses & Expressions, and Comms Chat",
			hudVisible: true,
			openPanels: {
				drive: true,
				poses: true,
				vision: false,
				telemetry: false,
				sandbox: false,
				comms: true,
			},
		},
		{
			id: "inspector",
			label: "Full Lab",
			description: "Drive, Vision, Telemetry, Physics Sandbox & Comms",
			hudVisible: true,
			openPanels: {
				drive: true,
				poses: true,
				vision: true,
				telemetry: true,
				sandbox: true,
				comms: true,
			},
		},
		{
			id: "minimal",
			label: "Clean View",
			description: "Top icon bar only — maximum 3D viewport",
			hudVisible: true,
			openPanels: {
				drive: false,
				poses: false,
				vision: false,
				telemetry: false,
				sandbox: false,
				comms: false,
			},
		},
	];

export function createSimulatorHudWorkspace(
	storage: HudStoragePort = createBrowserHudStorage("local"),
): HudWorkspaceController<SimulatorPanelId> {
	return createHudWorkspace<SimulatorPanelId>({
		panels: SIMULATOR_HUD_PANELS,
		presets: SIMULATOR_HUD_PRESETS,
		defaultShowLabels: false,
		defaultHudVisible: true,
		storage,
		storageKey: SIMULATOR_HUD_STORAGE_KEY,
	});
}

export function poseIconForMotion(motionId: string): HudIconName {
	switch (motionId) {
		case "stand":
		case "upright":
			return "pose-stand";
		case "neutral":
			return "pose-neutral";
		case "sit":
			return "pose-sit";
		case "lay":
		case "lay_down":
		case "rest":
		case "dead":
			return "pose-lay";
		case "crouch":
			return "pose-crouch";
		case "wave":
		case "wave_fr":
			return "pose-wave";
		case "bow":
			return "pose-bow";
		case "stretch":
			return "pose-stretch";
		case "shake":
		case "shrug":
			return "pose-shake";
		case "dance":
		case "swim":
		case "worm":
			return "pose-dance";
		case "cute":
			return "pose-cute";
		case "nod":
			return "pose-nod";
		case "point":
			return "pose-point";
		case "celebrate":
			return "pose-celebrate";
		case "pushup":
			return "pose-pushup";
		default:
			return "sparkles";
	}
}

export function faceIconForExpression(expr: string): HudIconName {
	switch (expr) {
		case "happy":
			return "face-happy";
		case "excited":
			return "face-excited";
		case "curious":
			return "face-curious";
		case "surprised":
			return "face-surprised";
		case "love":
			return "face-love";
		case "cute":
			return "face-cute";
		case "thinking":
			return "face-thinking";
		case "sleepy":
			return "face-sleepy";
		case "sad":
			return "face-sad";
		case "angry":
			return "face-angry";
		case "confused":
			return "face-confused";
		case "bored":
			return "face-bored";
		case "freaky":
			return "face-freaky";
		default:
			return "face-default";
	}
}
