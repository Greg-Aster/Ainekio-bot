import type { MultiplayerSnapshot } from "@ainekio/engine/multiplayer";

/**
 * Canonical pure-TypeScript contracts, coordinate transforms, and protocol-v1
 * binary codecs for the standalone Ainekio V2 MuJoCo WASM Simulator.
 */

export const SIM_FACE_WIDTH = 320;
export const SIM_FACE_HEIGHT = 170;
export const SIM_AUDIO_SAMPLE_RATE = 16000;
export const SIM_AUDIO_FRAME_BYTES = 640; // 20 ms mono 16-bit PCM

// protocol-v1 binary frame types matching Ainekio/Slave/software/protocol/binary_helpers/frame_v1.py
export const PROTOCOL_BIN_MIC_PCM = 0x01;
export const PROTOCOL_BIN_CAMERA_JPEG = 0x02;
export const PROTOCOL_BIN_CAMERA_CHUNK = 0x03;
export const PROTOCOL_BIN_SPEAKER_PCM = 0x10;

export const V2_JOINT_LABELS = [
	"RL Hip",
	"RL Upper",
	"RL Lower",
	"RR Hip",
	"RR Upper",
	"RR Lower",
	"FL Hip",
	"FL Upper",
	"FL Lower",
	"FR Hip",
	"FR Upper",
	"FR Lower",
] as const;

export const V2_FOOT_LABELS = ["RL", "RR", "FL", "FR"] as const;

export const V1_JOINT_LABELS = [
	"R1 FR Hip",
	"R2 RR Hip",
	"L1 FL Hip",
	"L2 RL Hip",
	"R4 RR Knee",
	"R3 FR Knee",
	"L3 FL Knee",
	"L4 RL Knee",
] as const;

export const V1_FOOT_LABELS = ["FR", "RR", "FL", "RL"] as const;

export const V3_JOINT_LABELS = [
	"RL Shoulder",
	"RL Carrier",
	"RL Crank",
	"RR Shoulder",
	"RR Carrier",
	"RR Crank",
	"FL Shoulder",
	"FL Carrier",
	"FL Crank",
	"FR Shoulder",
	"FR Carrier",
	"FR Crank",
] as const;

export const V3_FOOT_LABELS = ["RL", "RR", "FL", "FR"] as const;

export type RobotModelId =
	| "v1"
	| "v2"
	| "v3"
	| "soccer_omni"
	| "turtlebot3"
	| "mini_tank"
	| "perseverance"
	| "ingenuity"
	| "crazyflie2"
	| "barkour_vb"
	| "solo12"
	| "toddlerbot"
	| "berkeley_biped"
	| "robotis_op3"
	| "mecha_george"
	| "mecha_leela";

export type RobotCategory =
	| "Ainekio Originals"
	| "Rovers & Derby"
	| "Drones & Rotorcraft"
	| "Open Quadrupeds"
	| "Humanoids"
	| "Giant Mecha";

export type RobotModelDescriptor = {
	readonly id: RobotModelId;
	readonly name: string;
	readonly shortName: string;
	readonly category: RobotCategory;
	readonly ready: boolean;
	readonly isOpenRobot?: boolean;
	readonly massKg: number;
	readonly dimensionsLabel: string;
	readonly license: string;
	readonly jointCount: number;
	readonly jointLabels: readonly string[];
	readonly footLabels: readonly string[];
	readonly displayLabel: string;
	readonly glbUrl: string;
	readonly spawnZ: number;
};

function makeJointLabels(prefix: string, count: number): readonly string[] {
	return Array.from({ length: count }, (_, i) => `${prefix} J${i + 1}`);
}

export const ROBOT_MODEL_CATALOG: readonly RobotModelDescriptor[] = [
	{
		id: "v1",
		name: "Ainekio V1 (8-Servo)",
		shortName: "V1",
		category: "Ainekio Originals",
		ready: true,
		massKg: 0.38,
		dimensionsLabel: "0.13 m · 0.38 kg",
		license: "Ainekio",
		jointCount: 8,
		jointLabels: V1_JOINT_LABELS,
		footLabels: V1_FOOT_LABELS,
		displayLabel: "128×64 OLED",
		glbUrl: "/assets/robots/ainekio-v1.glb",
		spawnZ: 0.058,
	},
	{
		id: "v2",
		name: "Ainekio V2 (12-Servo)",
		shortName: "V2",
		category: "Ainekio Originals",
		ready: true,
		massKg: 0.56,
		dimensionsLabel: "0.18 m · 0.56 kg",
		license: "Ainekio",
		jointCount: 12,
		jointLabels: V2_JOINT_LABELS,
		footLabels: V2_FOOT_LABELS,
		displayLabel: "320×170 LCD",
		glbUrl: "/assets/robots/ainekio-v2.glb",
		spawnZ: 0.066,
	},
	{
		id: "v3",
		name: "Ainekio V3 (12-Servo)",
		shortName: "V3",
		category: "Ainekio Originals",
		ready: true,
		massKg: 1.85,
		dimensionsLabel: "0.38 m · 1.85 kg",
		license: "Ainekio",
		jointCount: 12,
		jointLabels: V3_JOINT_LABELS,
		footLabels: V3_FOOT_LABELS,
		displayLabel: '2.8" ILI9341 LCD',
		glbUrl: "/assets/robots/ainekio-v3.glb",
		spawnZ: 0.182,
	},
	{
		id: "soccer_omni",
		name: "Omniwheel Derby Bot (0.79 kg)",
		shortName: "Omni Derby",
		category: "Rovers & Derby",
		ready: true,
		isOpenRobot: true,
		massKg: 0.79,
		dimensionsLabel: "0.17 m · 0.79 kg",
		license: "MIT",
		jointCount: 4,
		jointLabels: ["Wheel 1", "Wheel 2", "Wheel 3", "Kicker (mm)"],
		footLabels: ["F", "L", "R", "B"],
		displayLabel: "Holonomic 3-Wheel",
		glbUrl: "/assets/robots/soccer_omni.glb",
		spawnZ: 0.019,
	},
	{
		id: "turtlebot3",
		name: "TurtleBot3 Burger (1.0 kg)",
		shortName: "TurtleBot3",
		category: "Rovers & Derby",
		ready: true,
		isOpenRobot: true,
		massKg: 1.0,
		dimensionsLabel: "0.18 m · 1.0 kg",
		license: "Apache-2.0",
		jointCount: 3,
		jointLabels: ["Left Tire", "Right Tire", "360° LiDAR"],
		footLabels: ["WL", "WR", "CF", "CR"],
		displayLabel: "360° LDS LiDAR",
		glbUrl: "/assets/robots/turtlebot3.glb",
		spawnZ: 0.033,
	},
	{
		id: "mini_tank",
		name: "Tracked UGV Tank (340 kg)",
		shortName: "UGV Tank",
		category: "Rovers & Derby",
		ready: true,
		isOpenRobot: true,
		massKg: 340,
		dimensionsLabel: "1.65 m · 340 kg",
		license: "CC0 1.0",
		jointCount: 4,
		jointLabels: ["Turret Yaw", "Gun Pitch", "Left Track", "Right Track"],
		footLabels: ["TL-F", "TL-R", "TR-F", "TR-R"],
		displayLabel: "Armored Skid-Steer",
		glbUrl: "/assets/robots/mini_tank.glb",
		spawnZ: 0.24,
	},
	{
		id: "perseverance",
		name: "NASA Perseverance 6x6 (1,015 kg)",
		shortName: "Perseverance",
		category: "Rovers & Derby",
		ready: true,
		isOpenRobot: true,
		massKg: 1015,
		dimensionsLabel: "3.11 m · 1,015 kg",
		license: "US Public Domain",
		jointCount: 13,
		jointLabels: [
			"Steer FL",
			"Steer FR",
			"Steer RL",
			"Steer RR",
			"Wheel FL",
			"Wheel FR",
			"Wheel ML",
			"Wheel MR",
			"Wheel RL",
			"Wheel RR",
			"Mast Yaw",
			"Mast Pitch",
			"Arm Pitch",
		],
		footLabels: ["RL", "RR", "FL", "FR"],
		displayLabel: "SuperCam Mastcam-Z",
		glbUrl: "/assets/robots/perseverance.glb",
		spawnZ: 0.722,
	},
	{
		id: "ingenuity",
		name: "NASA Ingenuity Coaxial (1.8 kg)",
		shortName: "Ingenuity",
		category: "Drones & Rotorcraft",
		ready: true,
		isOpenRobot: true,
		massKg: 1.8,
		dimensionsLabel: "1.20 m span · 1.8 kg",
		license: "US Public Domain",
		jointCount: 2,
		jointLabels: ["Upper Rotor", "Lower Rotor"],
		footLabels: ["Skid 1", "Skid 2", "Skid 3", "Skid 4"],
		displayLabel: "Mars Coaxial Flight",
		glbUrl: "/assets/robots/ingenuity.glb",
		spawnZ: 1.15,
	},
	{
		id: "crazyflie2",
		name: "Crazyflie 2.1 Nano (27 g)",
		shortName: "Crazyflie 2",
		category: "Drones & Rotorcraft",
		ready: true,
		isOpenRobot: true,
		massKg: 0.027,
		dimensionsLabel: "0.09 m · 27 g",
		license: "MIT",
		jointCount: 4,
		jointLabels: ["Prop 1", "Prop 2", "Prop 3", "Prop 4"],
		footLabels: ["M1", "M2", "M3", "M4"],
		displayLabel: "27g Micro-Quadrotor",
		glbUrl: "/assets/robots/crazyflie2.glb",
		spawnZ: 0.36,
	},
	{
		id: "barkour_vb",
		name: "Google Barkour vB (14.5 kg)",
		shortName: "Barkour vB",
		category: "Open Quadrupeds",
		ready: true,
		isOpenRobot: true,
		massKg: 14.54,
		dimensionsLabel: "0.66 m · 14.5 kg",
		license: "Apache-2.0",
		jointCount: 12,
		jointLabels: [
			"FL Abd",
			"FL Hip",
			"FL Knee",
			"HL Abd",
			"HL Hip",
			"HL Knee",
			"FR Abd",
			"FR Hip",
			"FR Knee",
			"HR Abd",
			"HR Hip",
			"HR Knee",
		],
		footLabels: ["HL", "HR", "FL", "FR"],
		displayLabel: "Agile 12-DOF Quad",
		glbUrl: "/assets/robots/barkour_vb.glb",
		spawnZ: 0.285,
	},
	{
		id: "solo12",
		name: "Solo-12 Open Quad (2.8 kg)",
		shortName: "Solo-12",
		category: "Open Quadrupeds",
		ready: true,
		isOpenRobot: true,
		massKg: 2.8,
		dimensionsLabel: "0.47 m · 2.8 kg",
		license: "BSD-3-Clause",
		jointCount: 12,
		jointLabels: [
			"FL HAA",
			"FL HFE",
			"FL KFE",
			"FR HAA",
			"FR HFE",
			"FR KFE",
			"HL HAA",
			"HL HFE",
			"HL KFE",
			"HR HAA",
			"HR HFE",
			"HR KFE",
		],
		footLabels: ["HL", "HR", "FL", "FR"],
		displayLabel: "ODRI Torque Quad",
		glbUrl: "/assets/robots/solo12.glb",
		spawnZ: 0.242,
	},
	{
		id: "toddlerbot",
		name: "Stanford ToddlerBot (3.5 kg)",
		shortName: "ToddlerBot",
		category: "Humanoids",
		ready: true,
		isOpenRobot: true,
		massKg: 3.46,
		dimensionsLabel: "0.54 m · 3.5 kg",
		license: "MIT",
		jointCount: 22,
		jointLabels: makeJointLabels("TB", 22),
		footLabels: ["LF Heel", "RF Heel", "LF Toe", "RF Toe"],
		displayLabel: "54 cm Mini Humanoid",
		glbUrl: "/assets/robots/toddlerbot.glb",
		spawnZ: 0.312,
	},
	{
		id: "berkeley_biped",
		name: "Berkeley Humanoid (16.1 kg)",
		shortName: "Berkeley Biped",
		category: "Humanoids",
		ready: true,
		isOpenRobot: true,
		massKg: 16.06,
		dimensionsLabel: "0.87 m · 16.1 kg",
		license: "BSD-3-Clause",
		jointCount: 12,
		jointLabels: [
			"LL HR",
			"LL HAA",
			"LL HFE",
			"LL KFE",
			"LL FFE",
			"LL FAA",
			"LR HR",
			"LR HAA",
			"LR HFE",
			"LR KFE",
			"LR FFE",
			"LR FAA",
		],
		footLabels: ["LL Heel", "LR Heel", "LL Toe", "LR Toe"],
		displayLabel: "0.87 m Research Biped",
		glbUrl: "/assets/robots/berkeley_biped.glb",
		spawnZ: 0.515,
	},
	{
		id: "robotis_op3",
		name: "ROBOTIS OP3 Humanoid (3.2 kg)",
		shortName: "ROBOTIS OP3",
		category: "Humanoids",
		ready: true,
		isOpenRobot: true,
		massKg: 3.16,
		dimensionsLabel: "0.51 m · 3.2 kg",
		license: "Apache-2.0",
		jointCount: 20,
		jointLabels: makeJointLabels("OP3", 20),
		footLabels: ["LF Heel", "RF Heel", "LF Toe", "RF Toe"],
		displayLabel: "20-DOF Soccer Bot",
		glbUrl: "/assets/robots/robotis_op3.glb",
		spawnZ: 0.286,
	},
	{
		id: "mecha_george",
		name: "Mecha George (6.3 m · 7.4 t)",
		shortName: "Mecha George",
		category: "Giant Mecha",
		ready: true,
		isOpenRobot: true,
		massKg: 7424,
		dimensionsLabel: "6.26 m · 7,424 kg",
		license: "CC0 1.0",
		jointCount: 16,
		jointLabels: makeJointLabels("George", 16),
		footLabels: ["L Rear", "R Rear", "L Claw", "R Claw"],
		displayLabel: "6.3 m Heavy Battle-Mech",
		glbUrl: "/assets/robots/mecha_george.glb",
		spawnZ: 2.787,
	},
	{
		id: "mecha_leela",
		name: "Mecha Leela Scout (5.0 m · 3.6 t)",
		shortName: "Mecha Leela",
		category: "Giant Mecha",
		ready: true,
		isOpenRobot: true,
		massKg: 3648,
		dimensionsLabel: "4.99 m · 3,648 kg",
		license: "CC0 1.0",
		jointCount: 12,
		jointLabels: makeJointLabels("Leela", 12),
		footLabels: ["L Rear", "R Rear", "L Claw", "R Claw"],
		displayLabel: "5.0 m Scout Chicken-Walker",
		glbUrl: "/assets/robots/mecha_leela.glb",
		spawnZ: 2.796,
	},
];

export function getRobotModelDescriptor(
	id: RobotModelId,
): RobotModelDescriptor {
	return (
		ROBOT_MODEL_CATALOG.find((m) => m.id === id) ??
		(ROBOT_MODEL_CATALOG[1] as RobotModelDescriptor)
	);
}

export const V2_FACE_EXPRESSIONS = [
	"default",
	"happy",
	"excited",
	"curious",
	"surprised",
	"love",
	"cute",
	"thinking",
	"sleepy",
	"sad",
	"angry",
	"confused",
	"bored",
	"freaky",
] as const;

export const SIM_FACE_STYLES = [
	{ id: "visor", shortLabel: "Visor", label: "Visor (V2)" },
	{ id: "cyclops", shortLabel: "Cyclops", label: "Cyclops (V3)" },
	{ id: "retro_oled", shortLabel: "Retro", label: "Retro OLED (V1)" },
	{ id: "mecha_slit", shortLabel: "Mecha", label: "Mecha Slit" },
	{ id: "aperture", shortLabel: "Aperture", label: "Aperture" },
] as const;

export type SimFaceStyleId = (typeof SIM_FACE_STYLES)[number]["id"];

export const SIM_FACE_HUE_PRESETS = [
	{ label: "Auto", hueDeg: -1, css: "linear-gradient(135deg,#38bdf8,#f472b6)" },
	{ label: "Cyan", hueDeg: 190, css: "hsl(190 95% 55%)" },
	{ label: "Amber", hueDeg: 38, css: "hsl(38 95% 55%)" },
	{ label: "Emerald", hueDeg: 145, css: "hsl(145 85% 50%)" },
	{ label: "Violet", hueDeg: 275, css: "hsl(275 90% 65%)" },
	{ label: "Crimson", hueDeg: 350, css: "hsl(350 90% 58%)" },
] as const;

export const V2_CLIP_ACTIONS = [
	"stand",
	"neutral",
	"sit",
	"lay",
	"wave",
	"bow",
	"stretch",
	"shake",
	"dance",
] as const;

export type SimulatorLevelId =
	| "v2_lab"
	| "mars_jezero"
	| "observatory"
	| "yggdrasil"
	| "miranda"
	| "solitude"
	| "sci-fi-room"
	| "canyon_sunset"
	| "ruined_city"
	| "graveyard";

export type LevelTerrainStyle =
	| "grassy-plain"
	| "canyon-mesa"
	| "graveyard-moor"
	| "lab-proving-ground"
	| "ruined-asphalt";

export type LevelSkyPalette =
	| "canyon-sunset"
	| "burning-ruins"
	| "haunted-graveyard";

export type SimulatorCameraMode = "orbit" | "follow" | "robot-pov";
export type SimulatorControlMode = "standalone" | "body-control";
export type LocomotionEngineMode = "neural" | "native";

export type NeuralMotionCatalogItem = {
	readonly id: string;
	readonly label: string;
	readonly sourceTitle: string;
};

export type ArenaBoxObstacle = {
	readonly id: string;
	readonly posMj: readonly [number, number, number];
	readonly halfSizeMj: readonly [number, number, number];
	readonly color: string;
	readonly label?: string;
};

export type ArenaCollider =
	| {
			readonly id: string;
			readonly shape: "box";
			readonly posMj: readonly [number, number, number];
			readonly quatMj: readonly [number, number, number, number];
			readonly sizeMj: readonly [number, number, number];
	  }
	| {
			readonly id: string;
			readonly shape: "cylinder";
			readonly posMj: readonly [number, number, number];
			readonly quatMj: readonly [number, number, number, number];
			readonly sizeMj: readonly [number, number];
	  };

export type ArenaHeightfield = {
	readonly url: string;
	readonly posMj: readonly [number, number, number];
	readonly sizeMj: readonly [number, number, number, number];
};

export type ScenePrimitiveSpec = {
	readonly id: string;
	readonly shape: string;
	readonly pos: readonly [number, number, number];
	readonly quat: readonly [number, number, number, number];
	readonly scale: readonly [number, number, number];
	readonly args: readonly number[];
	readonly color: string;
	readonly emissive?: string | undefined;
	readonly emissiveIntensity?: number | undefined;
	readonly metalness?: number | undefined;
	readonly roughness?: number | undefined;
	readonly opacity?: number | undefined;
	readonly flatShading?: boolean | undefined;
};

export type DynamicPropChildSpec = {
	readonly id: string;
	readonly shape: string;
	readonly pos: readonly [number, number, number];
	readonly quat?: readonly [number, number, number, number] | undefined;
	readonly scale?: readonly [number, number, number] | undefined;
	readonly args: readonly number[];
	readonly color: string;
	readonly emissive?: string | undefined;
	readonly emissiveIntensity?: number | undefined;
	readonly metalness?: number | undefined;
	readonly roughness?: number | undefined;
	readonly flatShading?: boolean | undefined;
};

export type DynamicPropSpec = {
	readonly id: string;
	readonly shape: "sphere" | "box" | "cylinder";
	/** Three.js initial world position [x, y, z] */
	readonly pos: readonly [number, number, number];
	/** Three.js initial quaternion [qx, qy, qz, qw] */
	readonly quat?: readonly [number, number, number, number] | undefined;
	/**
	 * Shape dimensions (meters):
	 * - "sphere": [radius]
	 * - "box": [widthX, heightY, depthZ]
	 * - "cylinder": [radius, heightY]
	 */
	readonly size: readonly number[];
	/** Rigid-body mass in kg */
	readonly mass: number;
	/** Optional MuJoCo contact friction [sliding, torsional, rolling] */
	readonly friction?: readonly [number, number, number] | undefined;
	/** Optional freejoint damping */
	readonly damping?: number | undefined;
	readonly color: string;
	readonly emissive?: string | undefined;
	readonly emissiveIntensity?: number | undefined;
	readonly metalness?: number | undefined;
	readonly roughness?: number | undefined;
	readonly flatShading?: boolean | undefined;
	readonly children?: readonly DynamicPropChildSpec[] | undefined;
};

export type DynamicPropPose = {
	readonly id: string;
	readonly posMj: readonly [number, number, number];
	readonly quatMjWxyz: readonly [number, number, number, number];
};

export type AchievementSuitability =
	| "all"
	| "v1-v2-compact"
	| "v3-heavyweight"
	| "future-extreme";

export type LevelAchievementView = {
	readonly id: string;
	readonly levelId: SimulatorLevelId;
	readonly title: string;
	readonly description: string;
	readonly icon: string;
	readonly suitability: AchievementSuitability;
	readonly suitabilityLabel?: string | undefined;
	readonly unlocked: boolean;
	readonly unlockedByModel?: RobotModelId | undefined;
	readonly progressText?: string | undefined;
	readonly jokeQuote?: string | undefined;
};

export type SimulatorBannerToast = {
	readonly id: string;
	readonly kind: "achievement" | "joke" | "hazard" | "info";
	readonly icon: string;
	readonly title: string;
	readonly message: string;
	readonly timestampMs: number;
};

export type LevelInteractiveState = {
	readonly achievements: readonly LevelAchievementView[];
	readonly unlockedCount: number;
	readonly totalCount: number;
	readonly humansRescuedCount: number;
	readonly humansTotalCount: number;
	readonly rescuedSurvivorIds: readonly string[];
	readonly destroyButtonPressed: boolean;
	readonly plantWatered: boolean;
	readonly waterSpillActive: boolean;
	readonly waterSpillPosThree?: readonly [number, number, number] | undefined;
	readonly shortCircuitActive: boolean;
	readonly activeBanner?: SimulatorBannerToast | undefined;
};

export type SceneGlbInstanceSpec = {
	readonly id: string;
	readonly url: string;
	readonly pos: readonly [number, number, number];
	readonly quat: readonly [number, number, number, number];
	readonly scale: readonly [number, number, number];
	/** Optional [centerX, centerZ, halfExtent] in Three.js meters for spatial LOD streaming */
	readonly chunkBounds?: readonly [number, number, number] | undefined;
	/** Optional coarse base-mesh node name hidden while this high-detail chunk is resident */
	readonly occludesBaseCell?: string | undefined;
};

export type SceneLightSpec = {
	readonly id: string;
	readonly color: string;
	readonly intensity: number;
	readonly distance: number;
	readonly pos: readonly [number, number, number];
};

export type SceneWaterSpec = {
	readonly y: number;
	readonly size: number;
	readonly color: string;
	readonly opacity: number;
};

export type LevelPortalSpec = {
	readonly id: string;
	readonly targetLevelId: SimulatorLevelId;
	readonly label: string;
	readonly subtitle: string;
	readonly accentHex: string;
	/** Doorway threshold center [x, y, z] in Three.js world coordinates */
	readonly posThree: readonly [number, number, number];
	/** Doorway outward normal yaw in radians around Three +Y (0 = faces +Z, pi/2 = faces +X, -pi/2 = faces -X) */
	readonly yawRad: number;
	/** Oriented trigger half-extents [halfWidth, halfHeight, halfDepth] in doorway local frame */
	readonly triggerHalfSizeThree: readonly [number, number, number];
	/** Optional destination arrival [x, y, z] in Three.js world coordinates (e.g. inside the World Transit Room) */
	readonly arrivalPosThree?: readonly [number, number, number] | undefined;
	/** Optional destination arrival heading yaw in radians around Three +Y (0 = +Z, Math.PI = -Z) */
	readonly arrivalYawRad?: number | undefined;
};

export type WorldSfxId =
	| "select"
	| "soft"
	| "open"
	| "back"
	| "sweep"
	| "portal-activate"
	| "portal-awaken"
	| "portal-impact"
	| "portal-reveal";

export type LevelAudioRegionSpec = {
	readonly id: string;
	readonly label: string;
	readonly track: string;
	readonly posThree: readonly [number, number, number];
	readonly radius: number;
	readonly falloff: number;
	readonly volume: number;
};

export type LevelAmbientProfile =
	| "lab-hum"
	| "coastal-breeze"
	| "forest-breeze"
	| "hull-drone"
	| "meadow-wind"
	| "astral-room"
	| "canyon-wind"
	| "mars-wind"
	| "ruins-fire"
	| "moor-wind";

export type LevelAudioSpec = {
	readonly label: string;
	readonly track: string;
	readonly volume: number;
	readonly surfaceAcoustic?:
		| "metal"
		| "stone"
		| "meadow"
		| "rubble"
		| undefined;
	readonly ambientProfile?: LevelAmbientProfile | undefined;
	readonly regions?: readonly LevelAudioRegionSpec[] | undefined;
};

export type SimulatorAudioState = {
	readonly enabled: boolean;
	readonly unlocked: boolean;
	readonly playing: boolean;
	readonly musicVolume: number;
	readonly ambienceVolume: number;
	readonly sfxVolume: number;
	readonly footstepsEnabled: boolean;
	readonly activeTrackLabel: string;
};

export type LazyLevelBundle = {
	readonly schemaVersion: number;
	readonly id: SimulatorLevelId;
	readonly name: string;
	readonly subtitle: string;
	readonly worldOriginThree: readonly [number, number, number];
	readonly skyboxDir: string;
	readonly backgroundHex: string;
	readonly fogHex: string;
	readonly fogDensity: number;
	readonly useDefaultFloorPlane: boolean;
	readonly gravityMps2?: number | undefined;
	readonly airDensityKgM3?: number | undefined;
	readonly planetaryScale?: boolean | undefined;
	readonly terrainAlbedoUrl?: string | undefined;
	readonly terrainAlbedoMobileUrl?: string | undefined;
	readonly terrainStyle?: LevelTerrainStyle | undefined;
	readonly skyPalette?: LevelSkyPalette | undefined;
	readonly robotSpawnMj: readonly [number, number, number];
	readonly primitives: readonly ScenePrimitiveSpec[];
	readonly dynamicProps?: readonly DynamicPropSpec[] | undefined;
	readonly glbInstances: readonly SceneGlbInstanceSpec[];
	readonly colliders: readonly ArenaCollider[];
	readonly hfield?: ArenaHeightfield | undefined;
	readonly lights: readonly SceneLightSpec[];
	readonly water?: SceneWaterSpec | undefined;
	readonly portals?: readonly LevelPortalSpec[] | undefined;
};

export type LevelDefinition = {
	readonly id: SimulatorLevelId;
	readonly name: string;
	readonly subtitle: string;
	readonly lazyBundleUrl?: string | undefined;
	readonly skyboxDir: string;
	readonly backgroundHex: string;
	readonly fogHex: string;
	readonly fogDensity: number;
	readonly ambientHex: string;
	readonly ambientIntensity: number;
	readonly sunHex: string;
	readonly sunIntensity: number;
	readonly sunPos: readonly [number, number, number];
	readonly floorColor: string;
	readonly floorSize: number;
	readonly showGrid: boolean;
	readonly useDefaultFloorPlane: boolean;
	readonly gravityMps2?: number | undefined;
	readonly airDensityKgM3?: number | undefined;
	readonly planetaryScale?: boolean | undefined;
	readonly terrainAlbedoUrl?: string | undefined;
	readonly terrainAlbedoMobileUrl?: string | undefined;
	readonly terrainStyle?: LevelTerrainStyle | undefined;
	readonly skyPalette?: LevelSkyPalette | undefined;
	readonly obstaclesMj: readonly ArenaBoxObstacle[];
	readonly collidersMj?: readonly ArenaCollider[] | undefined;
	readonly dynamicProps?: readonly DynamicPropSpec[] | undefined;
	readonly hfield?: ArenaHeightfield | undefined;
	readonly primitives?: readonly ScenePrimitiveSpec[] | undefined;
	readonly glbInstances?: readonly SceneGlbInstanceSpec[] | undefined;
	readonly lights?: readonly SceneLightSpec[] | undefined;
	readonly water?: SceneWaterSpec | undefined;
	readonly portals?: readonly LevelPortalSpec[] | undefined;
	readonly audio?: LevelAudioSpec | undefined;
	readonly robotSpawnMj: readonly [number, number, number];
	readonly defaultCameraPos: readonly [number, number, number];
	readonly defaultCameraTarget: readonly [number, number, number];
};

export type V1PhysicsConfig = {
	readonly schemaVersion: number;
	readonly model: string;
	readonly geometryId: string;
	readonly physicsHz: number;
	readonly controlHz: number;
	readonly standingRootHeightM: number;
	readonly jointNames: readonly string[];
	readonly jointCodes: readonly string[];
	readonly referenceJointDeg: readonly number[];
	readonly jointLimitsMinDeg: readonly number[];
	readonly jointLimitsMaxDeg: readonly number[];
	readonly initQpos: readonly number[];
	readonly qadr: readonly number[];
	readonly vadr: readonly number[];
	readonly torsoBodyId: number;
	readonly floorGeomId: number;
	readonly footGeoms: readonly string[];
	readonly footGeomIds: readonly number[];
	readonly gyroSensorAdr: number;
	readonly accelSensorAdr: number;
	readonly quatSensorAdr: number;
	readonly cameraSiteBodyMm: readonly [number, number, number];
};

export type V2PhysicsConfig = {
	readonly schemaVersion: number;
	readonly model: string;
	readonly collisionProfile: string;
	readonly physicsHz: number;
	readonly controlHz: number;
	readonly imuHz: number;
	readonly imuPrehistoryS: number;
	readonly referenceJointDeg: readonly number[];
	readonly initQpos: readonly number[];
	readonly qadr: readonly number[];
	readonly vadr: readonly number[];
	readonly torsoBodyId: number;
	readonly floorGeomId: number;
	readonly footGeoms: readonly string[];
	readonly footGeomIds: readonly number[];
	readonly gyroSensorAdr: number;
	readonly accelSensorAdr: number;
	readonly torqueNm: number;
	readonly motorNoLoadSpeedRadS: number;
	readonly jointSpeedDegS: number;
	readonly actuatorDelayS: number;
	readonly pwmOscillatorHz: number;
	readonly pwmFrequencyHz: number;
	readonly balanceEnabled: boolean;
	readonly headingFeedbackEnabled: boolean;
	readonly balanceTuning: readonly [number, number, number, number];
	readonly imuAccelNoiseStd: number;
	readonly imuGyroNoiseStd: number;
	readonly feedbackNoiseRawStd: number;
	readonly mapping: readonly (readonly number[])[];
	readonly feedbackTable: readonly (readonly number[])[];
	readonly feedbackSettings: readonly number[];
	readonly rawCurve: readonly (readonly (readonly [number, number])[])[];
};

export type RobotTelemetryState = {
	readonly simTimeS: number;
	readonly deviceTimeUs?: number | undefined;
	readonly stepMs: number;
	readonly armed: boolean;
	readonly enabledMask: number;
	readonly stalledMask: number;
	readonly pinnedJoints: readonly number[];
	readonly rootPosMj: readonly [number, number, number];
	readonly rootQuatMjWxyz: readonly [number, number, number, number];
	readonly jointsDeg: readonly number[];
	readonly commandedDeg: readonly number[];
	readonly measuredDeg: readonly number[];
	readonly footContacts: readonly [boolean, boolean, boolean, boolean];
	readonly dynamicProps?: readonly DynamicPropPose[] | undefined;
	readonly imu: {
		readonly rollDeg: number;
		readonly pitchDeg: number;
		readonly yawDeg: number;
		readonly accel: readonly [number, number, number];
		readonly gyro: readonly [number, number, number];
	};
	readonly face: {
		readonly name: string;
		readonly token: string;
		readonly talking: boolean;
		readonly listening: boolean;
		readonly style?: SimFaceStyleId | undefined;
		readonly hueDeg?: number | undefined;
		readonly tintAll?: boolean | undefined;
	};
	readonly camera: {
		readonly enabled: boolean;
		readonly fps: number;
		readonly res: string;
		readonly snapshotRes: string;
	};
	readonly batteryVoltage: number;
	readonly recording: {
		readonly active: boolean;
		readonly label: string;
		readonly steps: number;
	};
	readonly neural: {
		readonly engine: LocomotionEngineMode;
		readonly gaitModelId: string;
		readonly poseModelId: string;
		readonly activeRole: "idle" | "gait" | "pose" | "native";
		readonly activeMotionId?: string | undefined;
		readonly activeTwist?: readonly [number, number, number] | undefined;
		readonly lastInferMs: number;
		readonly hostSamplesSent: number;
		readonly hostNakCount: number;
	};
};

export type CommsTargetId = "freestyle" | "body" | "ainekio" | "room";

export type BodyControlBridgeStatus = {
	readonly aiConnected: boolean;
	readonly aiSelected: boolean;
	readonly aiFenced: boolean;
	readonly freestyleReady: boolean;
};

export type BodyControlConnectionState = {
	readonly mode: SimulatorControlMode;
	readonly url: string;
	readonly robotId: string;
	readonly connected: boolean;
	readonly reconnecting?: boolean | undefined;
	readonly autoReconnect?: boolean | undefined;
	readonly epoch: number | null;
	readonly error?: string | undefined;
	readonly bridge: BodyControlBridgeStatus;
};

export type SimulatorCommsMessage = {
	readonly id: string;
	readonly sender: string;
	readonly role: "self" | "robot" | "peer" | "system";
	readonly channel: "direct" | "voice" | "room" | "freestyle" | "body";
	readonly target?: CommsTargetId | undefined;
	readonly text: string;
	readonly timestampMs: number;
};

export type SimulatorCommsRoutingState = {
	readonly activeTarget: CommsTargetId;
	readonly pinnedTarget: CommsTargetId | null;
	readonly availableTargets: readonly CommsTargetId[];
	readonly roomMuted: boolean;
	readonly aiInRoom: boolean;
	readonly aiFenced: boolean;
};

export type SimulatorUiSnapshot = {
	readonly ready: boolean;
	readonly loadingMessage: string;
	readonly robotModel: RobotModelId;
	readonly levelId: SimulatorLevelId;
	readonly cameraMode: SimulatorCameraMode;
	readonly engineMode: LocomotionEngineMode;
	readonly neuralGaitModelId: string;
	readonly neuralPoseModelId: string;
	readonly neuralMotions: readonly NeuralMotionCatalogItem[];
	readonly control: BodyControlConnectionState;
	readonly state?: RobotTelemetryState | undefined;
	readonly cameraPreviewDataUrl?: string | undefined;
	readonly micActive: boolean;
	readonly micSupported: boolean;
	readonly audio: SimulatorAudioState;
	readonly multiplayer: MultiplayerSnapshot;
	readonly interactions: LevelInteractiveState;
	readonly commsMessages: readonly SimulatorCommsMessage[];
	readonly commsRouting: SimulatorCommsRoutingState;
	readonly lastCommandLog: string;
	readonly availableClips: readonly string[];
	readonly lastError?: string | undefined;
};

export type WorkerInboundMessage =
	| {
			readonly type: "init";
			readonly baseUrl: string;
			readonly obstaclesMj: readonly ArenaBoxObstacle[];
			readonly collidersMj?: readonly ArenaCollider[] | undefined;
			readonly dynamicProps?: readonly DynamicPropSpec[] | undefined;
			readonly hfield?: ArenaHeightfield | undefined;
			readonly useDefaultFloorPlane?: boolean | undefined;
			readonly gravityMps2?: number | undefined;
			readonly airDensityKgM3?: number | undefined;
			readonly spawnMj: readonly [number, number, number];
	  }
	| {
			readonly type: "set-robot";
			readonly robotModel: RobotModelId;
			readonly obstaclesMj: readonly ArenaBoxObstacle[];
			readonly collidersMj?: readonly ArenaCollider[] | undefined;
			readonly dynamicProps?: readonly DynamicPropSpec[] | undefined;
			readonly hfield?: ArenaHeightfield | undefined;
			readonly useDefaultFloorPlane?: boolean | undefined;
			readonly gravityMps2?: number | undefined;
			readonly airDensityKgM3?: number | undefined;
			readonly spawnMj: readonly [number, number, number];
	  }
	| {
			readonly type: "set-level";
			readonly obstaclesMj: readonly ArenaBoxObstacle[];
			readonly collidersMj?: readonly ArenaCollider[] | undefined;
			readonly dynamicProps?: readonly DynamicPropSpec[] | undefined;
			readonly hfield?: ArenaHeightfield | undefined;
			readonly useDefaultFloorPlane?: boolean | undefined;
			readonly gravityMps2?: number | undefined;
			readonly airDensityKgM3?: number | undefined;
			readonly spawnMj: readonly [number, number, number];
			readonly spawnYawRad?: number | undefined;
	  }
	| {
			readonly type: "session-reset";
			readonly epoch: number;
			readonly welcomeJson?: string;
	  }
	| {
			readonly type: "session-close";
			readonly epoch: number;
	  }
	| {
			readonly type: "protocol-rx";
			readonly wire: string;
			readonly epoch: number;
			readonly source?: "standalone" | "body-control" | undefined;
	  }
	| {
			readonly type: "request-hello";
			readonly robotId: string;
			readonly token: string;
	  }
	| {
			readonly type: "set-media";
			readonly talking?: boolean;
			readonly capturing?: boolean;
			readonly micRms?: number;
			readonly micPeak?: number;
			readonly cameraReady?: boolean;
	  }
	| {
			readonly type: "wrench";
			readonly forceMj: readonly [number, number, number];
			readonly torqueMj: readonly [number, number, number];
			readonly durationMs: number;
	  }
	| {
			readonly type: "pin-joint";
			readonly jointIndex: number;
			readonly pinned: boolean;
	  }
	| { readonly type: "clear-pins" }
	| {
			readonly type: "reset-pose";
			readonly spawnMj?: readonly [number, number, number];
			readonly spawnYawRad?: number | undefined;
	  }
	| { readonly type: "record-start"; readonly label: string }
	| { readonly type: "record-stop" }
	| { readonly type: "set-engine"; readonly engine: LocomotionEngineMode }
	| {
			readonly type: "neural-walk";
			readonly forward: number;
			readonly lateral: number;
			readonly turn: number;
			readonly speed: number;
			readonly vertical?: number;
	  }
	| { readonly type: "neural-pose"; readonly motionId: string }
	| { readonly type: "neural-stop"; readonly detach?: boolean }
	| {
			readonly type: "mic-gate";
			readonly open: boolean;
			readonly wakeWord?: boolean;
	  }
	| {
			readonly type: "mic-frame";
			readonly pcm: ArrayBuffer;
	  }
	| {
			readonly type: "camera-frame";
			readonly origin: "stream" | "request" | "audio";
			readonly originId: number;
			readonly res: string;
			readonly frameCompletedUs: number;
			readonly bootId: number;
			readonly jpeg: ArrayBuffer;
	  };

export type WorkerOutboundMessage =
	| {
			readonly type: "ready";
			readonly robotModel?: RobotModelId;
			readonly helloCommands: readonly string[];
			readonly neuralGaitModelId: string;
			readonly neuralPoseModelId: string;
			readonly neuralMotions: readonly NeuralMotionCatalogItem[];
	  }
	| {
			readonly type: "robot-ready";
			readonly robotModel: RobotModelId;
			readonly availableClips: readonly string[];
			readonly neuralGaitModelId: string;
			readonly neuralPoseModelId: string;
			readonly neuralMotions: readonly NeuralMotionCatalogItem[];
	  }
	| {
			readonly type: "error";
			readonly message: string;
	  }
	| {
			readonly type: "hello";
			readonly wire: string;
	  }
	| {
			readonly type: "state";
			readonly state: RobotTelemetryState;
	  }
	| {
			readonly type: "face";
			readonly width: number;
			readonly height: number;
			readonly rgba: ArrayBuffer;
	  }
	| {
			readonly type: "protocol-tx";
			readonly messages: readonly string[];
	  }
	| {
			readonly type: "protocol-packet";
			readonly preText?: string;
			readonly binary: ArrayBuffer;
			readonly postText?: string;
	  }
	| {
			readonly type: "media-action";
			readonly action: Record<string, unknown>;
	  }
	| {
			readonly type: "recording-export";
			readonly label: string;
			readonly steps: number;
			readonly jsonl: string;
			readonly summary: Record<string, unknown>;
	  };

export type V3PhysicsConfig = {
	readonly schemaVersion: number;
	readonly model: string;
	readonly geometryId: string;
	readonly physicsHz: number;
	readonly controlHz: number;
	readonly standingRootHeightM: number;
	readonly torqueNm: number;
	readonly motorNoLoadSpeedRadS: number;
	readonly jointNames: readonly string[];
	readonly referenceJointDeg: readonly number[];
	readonly jointLimitsMinDeg: readonly number[];
	readonly jointLimitsMaxDeg: readonly number[];
	readonly initQpos: readonly number[];
	readonly qadr: readonly number[];
	readonly vadr: readonly number[];
	readonly torsoBodyId: number;
	readonly floorGeomId: number;
	readonly footGeoms: readonly string[];
	readonly footGeomIds: readonly number[];
	readonly gyroSensorAdr: number;
	readonly accelSensorAdr: number;
};

/**
 * Exact SO(3) mapping from MuJoCo (+X fwd, +Y left, +Z up)
 * to Three.js (+Z fwd, +X left, +Y up):
 *   (x_mj, y_mj, z_mj) -> (y_mj, z_mj, x_mj)
 */
export function mujocoPositionToThree(
	posMj: readonly [number, number, number],
): readonly [number, number, number] {
	return [posMj[1], posMj[2], posMj[0]];
}

export function mujocoQuaternionToThreeXyzw(
	quatWxyz: readonly [number, number, number, number],
): readonly [number, number, number, number] {
	const [w, x, y, z] = quatWxyz;
	return [y, z, x, w];
}

export function threePositionToMujoco(
	posThree: readonly [number, number, number],
): readonly [number, number, number] {
	return [posThree[2], posThree[0], posThree[1]];
}

export const ORBIT_PITCH_MIN_RAD = -1.42; // ~ -81.4 deg (camera near ground looking straight up)
export const ORBIT_PITCH_MAX_RAD = 1.48; // ~ +84.8 deg (top-down bird's-eye looking down)
export const ORBIT_GROUND_CLEARANCE_M = 0.035;
/** Follow-camera pitch limits: negative lowers the camera and tilts the gaze up into the sky. */
export const FOLLOW_PITCH_MIN_RAD = -1.15;
export const FOLLOW_PITCH_MAX_RAD = 0.72;

export type OrbitCameraPose = {
	readonly position: readonly [number, number, number];
	readonly lookTarget: readonly [number, number, number];
};

/**
 * Compute C^0-position and C^inf-orientation continuous Orbit camera pose across
 * both downward (`pitchRad > 0`) and upward (`pitchRad < 0`) angles.
 *
 * When `pitchRad` goes negative near the floor (`rawY < minCamY`), the camera stays
 * grounded at `minCamY` at its floor-touch horizontal radius instead of clipping
 * below the floor or sliding into the robot mesh, while tilting its gaze smoothly
 * upward up to +81.4 deg into the sky.
 */
export function computeOrbitCameraPose(
	target: readonly [number, number, number],
	yawRad: number,
	pitchRad: number,
	distanceM: number,
): OrbitCameraPose {
	const clampedPitch = Math.max(
		ORBIT_PITCH_MIN_RAD,
		Math.min(ORBIT_PITCH_MAX_RAD, pitchRad),
	);
	const d = Math.max(0.22, Math.min(28, distanceM));
	const cosPitch = Math.cos(clampedPitch);
	const sinPitch = Math.sin(clampedPitch);
	const sinYaw = Math.sin(yawRad);
	const cosYaw = Math.cos(yawRad);

	const minCamY = Math.min(ORBIT_GROUND_CLEARANCE_M, target[1]);
	const rawCamY = target[1] + d * sinPitch;

	let horizRadius = d * cosPitch;
	let camY = rawCamY;
	if (rawCamY < minCamY) {
		camY = minCamY;
		const sinTouch = Math.max(-1, Math.min(0, (minCamY - target[1]) / d));
		horizRadius = d * Math.sqrt(Math.max(0, 1 - sinTouch * sinTouch));
	}

	const camX = target[0] + horizRadius * sinYaw;
	const camZ = target[2] + horizRadius * cosYaw;

	return {
		position: [camX, camY, camZ],
		lookTarget: [
			camX - cosPitch * sinYaw,
			camY - sinPitch,
			camZ - cosPitch * cosYaw,
		],
	};
}

export type FollowCameraSpec = {
	readonly defaultDistance: number;
	readonly portraitDistance: number;
	readonly minDistance: number;
	readonly maxDistance: number;
	readonly heightOffset: number;
	readonly lookHeight: number;
	readonly lookAhead: number;
	readonly nominalRootHeight: number;
	readonly minCamY: number;
	readonly orbitFocusDistance: number;
};

export const FOLLOW_CAMERA_SPECS: Readonly<
	Record<RobotModelId, FollowCameraSpec>
> = {
	v1: {
		defaultDistance: 0.45,
		portraitDistance: 0.56,
		minDistance: 0.2,
		maxDistance: 2.8,
		heightOffset: 0.115,
		lookHeight: 0.024,
		lookAhead: 0.09,
		nominalRootHeight: 0.058,
		minCamY: 0.045,
		orbitFocusDistance: 0.55,
	},
	v2: {
		defaultDistance: 0.52,
		portraitDistance: 0.6,
		minDistance: 0.24,
		maxDistance: 3.4,
		heightOffset: 0.135,
		lookHeight: 0.036,
		lookAhead: 0.12,
		nominalRootHeight: 0.066,
		minCamY: 0.05,
		orbitFocusDistance: 0.72,
	},
	v3: {
		defaultDistance: 0.82,
		portraitDistance: 0.88,
		minDistance: 0.36,
		maxDistance: 4.8,
		heightOffset: 0.21,
		lookHeight: 0.06,
		lookAhead: 0.18,
		nominalRootHeight: 0.182,
		minCamY: 0.08,
		orbitFocusDistance: 1.15,
	},
	soccer_omni: {
		defaultDistance: 0.5,
		portraitDistance: 0.62,
		minDistance: 0.22,
		maxDistance: 3.2,
		heightOffset: 0.14,
		lookHeight: 0.035,
		lookAhead: 0.11,
		nominalRootHeight: 0.02,
		minCamY: 0.05,
		orbitFocusDistance: 0.65,
	},
	turtlebot3: {
		defaultDistance: 0.58,
		portraitDistance: 0.7,
		minDistance: 0.25,
		maxDistance: 3.6,
		heightOffset: 0.18,
		lookHeight: 0.075,
		lookAhead: 0.12,
		nominalRootHeight: 0.033,
		minCamY: 0.06,
		orbitFocusDistance: 0.72,
	},
	mini_tank: {
		defaultDistance: 2.75,
		portraitDistance: 3.4,
		minDistance: 1.1,
		maxDistance: 14.0,
		heightOffset: 0.88,
		lookHeight: 0.28,
		lookAhead: 0.65,
		nominalRootHeight: 0.24,
		minCamY: 0.2,
		orbitFocusDistance: 3.2,
	},
	perseverance: {
		defaultDistance: 5.4,
		portraitDistance: 6.8,
		minDistance: 2.2,
		maxDistance: 26.0,
		heightOffset: 1.65,
		lookHeight: 0.65,
		lookAhead: 1.1,
		nominalRootHeight: 0.722,
		minCamY: 0.35,
		orbitFocusDistance: 6.2,
	},
	ingenuity: {
		defaultDistance: 1.85,
		portraitDistance: 2.35,
		minDistance: 0.75,
		maxDistance: 10.0,
		heightOffset: 0.42,
		lookHeight: 0.08,
		lookAhead: 0.35,
		nominalRootHeight: 1.15,
		minCamY: 0.12,
		orbitFocusDistance: 2.1,
	},
	crazyflie2: {
		defaultDistance: 0.36,
		portraitDistance: 0.46,
		minDistance: 0.16,
		maxDistance: 2.6,
		heightOffset: 0.085,
		lookHeight: 0.01,
		lookAhead: 0.08,
		nominalRootHeight: 0.36,
		minCamY: 0.04,
		orbitFocusDistance: 0.44,
	},
	barkour_vb: {
		defaultDistance: 1.28,
		portraitDistance: 1.58,
		minDistance: 0.55,
		maxDistance: 7.5,
		heightOffset: 0.36,
		lookHeight: 0.06,
		lookAhead: 0.28,
		nominalRootHeight: 0.285,
		minCamY: 0.1,
		orbitFocusDistance: 1.5,
	},
	solo12: {
		defaultDistance: 0.96,
		portraitDistance: 1.18,
		minDistance: 0.42,
		maxDistance: 6.0,
		heightOffset: 0.26,
		lookHeight: 0.04,
		lookAhead: 0.22,
		nominalRootHeight: 0.242,
		minCamY: 0.08,
		orbitFocusDistance: 1.15,
	},
	toddlerbot: {
		defaultDistance: 1.05,
		portraitDistance: 1.28,
		minDistance: 0.45,
		maxDistance: 6.0,
		heightOffset: 0.28,
		lookHeight: 0.06,
		lookAhead: 0.18,
		nominalRootHeight: 0.312,
		minCamY: 0.08,
		orbitFocusDistance: 1.2,
	},
	berkeley_biped: {
		defaultDistance: 1.68,
		portraitDistance: 2.08,
		minDistance: 0.7,
		maxDistance: 9.5,
		heightOffset: 0.42,
		lookHeight: 0.08,
		lookAhead: 0.28,
		nominalRootHeight: 0.515,
		minCamY: 0.12,
		orbitFocusDistance: 1.9,
	},
	robotis_op3: {
		defaultDistance: 1.02,
		portraitDistance: 1.25,
		minDistance: 0.45,
		maxDistance: 6.0,
		heightOffset: 0.28,
		lookHeight: 0.07,
		lookAhead: 0.18,
		nominalRootHeight: 0.286,
		minCamY: 0.08,
		orbitFocusDistance: 1.18,
	},
	mecha_george: {
		defaultDistance: 11.2,
		portraitDistance: 13.6,
		minDistance: 4.0,
		maxDistance: 46.0,
		heightOffset: 2.85,
		lookHeight: 0.45,
		lookAhead: 1.8,
		nominalRootHeight: 2.787,
		minCamY: 0.6,
		orbitFocusDistance: 12.2,
	},
	mecha_leela: {
		defaultDistance: 9.2,
		portraitDistance: 11.2,
		minDistance: 3.4,
		maxDistance: 38.0,
		heightOffset: 2.15,
		lookHeight: 0.3,
		lookAhead: 1.5,
		nominalRootHeight: 2.796,
		minCamY: 0.5,
		orbitFocusDistance: 10.2,
	},
};

export function defaultFollowDistanceForModel(
	modelId: RobotModelId,
	aspect = 1.6,
): number {
	const spec = FOLLOW_CAMERA_SPECS[modelId];
	return aspect < 0.85 ? spec.portraitDistance : spec.defaultDistance;
}

/**
 * Compute centered, robot-tailored Follow chase camera pose in Three.js world
 * coordinates (+Y up, +Z forward). Uses zero lateral offset so the robot is
 * horizontally centered, scales height and look-ahead to the active robot
 * (`v1`, `v2`, `v3`), and biases portrait framing slightly upward above the
 * compact mobile bottom dock.
 */
export function computeFollowCameraPose(params: {
	readonly modelId: RobotModelId;
	readonly robotPos: readonly [number, number, number];
	readonly forwardDir: readonly [number, number, number];
	readonly distanceM?: number;
	readonly yawOffsetRad?: number;
	readonly pitchOffsetRad?: number;
	readonly aspect?: number;
}): OrbitCameraPose {
	const spec = FOLLOW_CAMERA_SPECS[params.modelId];
	const aspect = params.aspect ?? 1.6;
	const baseDist =
		params.distanceM ?? defaultFollowDistanceForModel(params.modelId, aspect);
	const clampedDist = Math.max(
		spec.minDistance,
		Math.min(spec.maxDistance, baseDist),
	);
	const yawOffset = params.yawOffsetRad ?? 0;
	const pitchOffset = Math.max(
		FOLLOW_PITCH_MIN_RAD,
		Math.min(FOLLOW_PITCH_MAX_RAD, params.pitchOffsetRad ?? 0),
	);

	let fx = params.forwardDir[0];
	let fz = params.forwardDir[2];
	const len = Math.hypot(fx, fz);
	if (len < 1e-4) {
		fx = 0;
		fz = 1;
	} else {
		fx /= len;
		fz /= len;
	}

	if (Math.abs(yawOffset) > 1e-4) {
		const cosY = Math.cos(yawOffset);
		const sinY = Math.sin(yawOffset);
		const rx = fx * cosY + fz * sinY;
		const rz = -fx * sinY + fz * cosY;
		fx = rx;
		fz = rz;
	}

	const horizDist = clampedDist * Math.cos(pitchOffset * 0.55);
	const distScale = clampedDist / spec.defaultDistance;
	const heightOff =
		spec.heightOffset * distScale +
		Math.sin(pitchOffset) * (0.62 * clampedDist);

	const camX = params.robotPos[0] - fx * horizDist;
	const camY = Math.max(spec.minCamY, params.robotPos[1] + heightOff);
	// Looking up: below -0.2 rad the camera stays low and the gaze tilts progressively skyward
	// (about 65 deg at the -1.15 rad limit).
	const skyTilt = Math.max(0, -pitchOffset - 0.2);
	const camZ = params.robotPos[2] - fz * horizDist;

	// Portrait viewports shift lookTarget slightly downward so the robot sits in
	// the open upper-middle viewport clear of the bottom mobile controls dock.
	const portraitBiasY = aspect < 0.85 ? -0.068 * clampedDist : 0;
	const lookAhead = spec.lookAhead * Math.min(1.35, Math.max(0.75, distScale));
	const lookX = params.robotPos[0] + fx * lookAhead;
	const lookY = Math.max(
		-0.02,
		params.robotPos[1] +
			spec.lookHeight +
			portraitBiasY +
			skyTilt * 2.1 * clampedDist,
	);
	const lookZ = params.robotPos[2] + fz * lookAhead;

	return {
		position: [camX, camY, camZ],
		lookTarget: [lookX, lookY, lookZ],
	};
}

export function cameraResolutionDimensions(resName: string): {
	readonly width: number;
	readonly height: number;
} {
	switch (resName.toUpperCase()) {
		case "VGA":
			return { width: 640, height: 480 };
		case "SVGA":
			return { width: 800, height: 600 };
		case "XGA":
			return { width: 1024, height: 768 };
		case "960P":
			return { width: 1280, height: 960 };
		case "FHD":
			return { width: 1920, height: 1080 };
		default:
			return { width: 320, height: 240 };
	}
}

/**
 * Encode a protocol-v1 binary WebSocket frame:
 *   [frame_type: uint8][counter: uint32 LE][payload...]
 */
export function encodeProtocolBinaryFrame(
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

export function decodeProtocolBinaryFrame(buffer: ArrayBuffer):
	| {
			readonly frameType: number;
			readonly counter: number;
			readonly payload: Uint8Array;
	  }
	| undefined {
	if (buffer.byteLength < 5) {
		return undefined;
	}
	const view = new DataView(buffer);
	return {
		frameType: view.getUint8(0),
		counter: view.getUint32(1, true),
		payload: new Uint8Array(buffer, 5),
	};
}

export type SimulatorMultiplayerLaunchMode = "solo" | "host" | "join";

export type BodyControlLaunchBundle = {
	readonly bc?: string;
	readonly robotId?: string;
	readonly token?: string;
	readonly model?: RobotModelId;
	readonly level?: SimulatorLevelId;
	readonly mp?: SimulatorMultiplayerLaunchMode;
	readonly room?: string;
	readonly roomKey?: string;
	readonly name?: string;
};

export type SimulatorLaunchConfig = BodyControlLaunchBundle & {
	readonly shouldScrubHash: boolean;
};

const VALID_ROBOT_MODELS = new Set<RobotModelId>(
	ROBOT_MODEL_CATALOG.map((m) => m.id),
);
const VALID_LEVEL_IDS = new Set<SimulatorLevelId>([
	"v2_lab",
	"mars_jezero",
	"observatory",
	"yggdrasil",
	"miranda",
	"solitude",
	"sci-fi-room",
	"canyon_sunset",
	"ruined_city",
	"graveyard",
]);

export function isPrivateOrLoopbackHost(
	hostname: string,
	options?: {
		readonly hasExplicitPort?: boolean;
		readonly pageProtocol?: string;
	},
): boolean {
	const raw = hostname.trim().toLowerCase();
	if (!raw) {
		return false;
	}
	const h =
		raw.startsWith("[") && raw.endsWith("]") ? raw.slice(1, -1) : raw;
	if (
		h === "localhost" ||
		h === "127.0.0.1" ||
		h === "::1" ||
		h.startsWith("127.")
	) {
		return true;
	}
	if (
		h.startsWith("10.") ||
		h.startsWith("192.168.") ||
		h.startsWith("169.254.")
	) {
		return true;
	}
	const m172 = /^172\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/.exec(h);
	if (m172) {
		const second = Number(m172[1]);
		return second >= 16 && second <= 31;
	}
	// RFC 6598 Tailscale CGNAT 100.64.0.0/10 (100.64.x.x - 100.127.x.x)
	const m100 = /^100\.(\d{1,3})\.\d{1,3}\.\d{1,3}$/.exec(h);
	if (m100) {
		const second = Number(m100[1]);
		return second >= 64 && second <= 127;
	}
	// IPv6 ULA / link-local / Tailscale fd7a:115c:a1e0::/48
	if (
		h.includes(":") &&
		(h.startsWith("fc") ||
			h.startsWith("fd") ||
			h.startsWith("fe8") ||
			h.startsWith("fe9") ||
			h.startsWith("fea") ||
			h.startsWith("feb"))
	) {
		return true;
	}
	if (
		h.endsWith(".local") ||
		h.endsWith(".lan") ||
		h.endsWith(".home.arpa") ||
		h.endsWith(".internal")
	) {
		return true;
	}
	if (h.endsWith(".ts.net")) {
		if (options?.hasExplicitPort) {
			return true;
		}
		const proto =
			options?.pageProtocol ??
			(typeof window !== "undefined" ? window.location?.protocol : undefined);
		// On HTTPS without an explicit port, allow `tailscale serve` TLS (`wss://<machine>.<tailnet>.ts.net`);
		// on HTTP LAN/Tailscale or CLI contexts, default to plain `ws://<machine>.<tailnet>.ts.net:8790`.
		return proto !== "https:";
	}
	// Single-label LAN hostnames (e.g. `dndiy`, `radxa-q6a`)
	if (!h.includes(".") && !h.includes(":") && /^[a-z0-9][a-z0-9_-]*$/.test(h)) {
		return true;
	}
	return false;
}

/**
 * Normalize a user-supplied or launched Body Control endpoint into a canonical
 * `ws://.../robot` or `wss://.../robot` WebSocket URL.
 */
export function normalizeBodyControlUrl(
	rawInput: string,
	options?: { readonly pageProtocol?: string },
): string {
	const trimmed = rawInput.trim();
	if (!trimmed) {
		return "";
	}
	let candidate = trimmed;
	if (candidate.startsWith("http://")) {
		candidate = `ws://${candidate.slice("http://".length)}`;
	} else if (candidate.startsWith("https://")) {
		candidate = `wss://${candidate.slice("https://".length)}`;
	} else if (
		!candidate.startsWith("ws://") &&
		!candidate.startsWith("wss://")
	) {
		const slashIdx = candidate.indexOf("/");
		const authority = slashIdx >= 0 ? candidate.slice(0, slashIdx) : candidate;
		const rest = slashIdx >= 0 ? candidate.slice(slashIdx) : "";
		let hostOnly = authority;
		let hasPort = false;
		if (authority.startsWith("[")) {
			const closeBracket = authority.indexOf("]");
			if (closeBracket >= 0) {
				hostOnly = authority.slice(0, closeBracket + 1);
				hasPort = /^:\d+$/.test(authority.slice(closeBracket + 1));
			}
		} else {
			hasPort = /:\d+$/.test(authority);
			hostOnly = authority.replace(/:\d+$/, "");
		}
		if (
			isPrivateOrLoopbackHost(hostOnly, {
				hasExplicitPort: hasPort,
				...(options?.pageProtocol !== undefined
					? { pageProtocol: options.pageProtocol }
					: {}),
			})
		) {
			candidate = `ws://${hasPort ? authority : `${authority}:8790`}${rest}`;
		} else {
			candidate = `wss://${authority}${rest}`;
		}
	}
	try {
		const parsed = new URL(candidate);
		if (parsed.protocol !== "ws:" && parsed.protocol !== "wss:") {
			return trimmed;
		}
		if (!parsed.pathname || parsed.pathname === "/") {
			parsed.pathname = "/robot";
		}
		return parsed.toString();
	} catch {
		return trimmed;
	}
}

function fromBase64UrlUtf8(encoded: string): string | undefined {
	try {
		const padded = encoded
			.replace(/-/g, "+")
			.replace(/_/g, "/")
			.padEnd(Math.ceil(encoded.length / 4) * 4, "=");
		if (typeof Buffer !== "undefined") {
			return Buffer.from(padded, "base64").toString("utf-8");
		}
		const bin = globalThis.atob(padded);
		const bytes = new Uint8Array(bin.length);
		for (let i = 0; i < bin.length; i += 1) {
			bytes[i] = bin.charCodeAt(i);
		}
		return new TextDecoder().decode(bytes);
	} catch {
		return undefined;
	}
}

export function encodeBodyControlPairingCode(
	bundle: BodyControlLaunchBundle,
): string {
	const json = JSON.stringify(bundle);
	let b64: string;
	if (typeof Buffer !== "undefined") {
		b64 = Buffer.from(json, "utf-8").toString("base64");
	} else {
		const bytes = new TextEncoder().encode(json);
		let bin = "";
		for (const byte of bytes) {
			bin += String.fromCharCode(byte);
		}
		b64 = globalThis.btoa(bin);
	}
	const urlSafe = b64
		.replace(/\+/g, "-")
		.replace(/\//g, "_")
		.replace(/=+$/, "");
	return `ainekio-pair:${urlSafe}`;
}

function sanitizeBundleRecord(
	raw: Record<string, unknown>,
): BodyControlLaunchBundle {
	const bc =
		typeof raw.bc === "string" && raw.bc.trim()
			? normalizeBodyControlUrl(raw.bc)
			: undefined;
	const robotId =
		typeof raw.robotId === "string" && raw.robotId.trim()
			? raw.robotId.trim().slice(0, 64)
			: undefined;
	const token =
		typeof raw.token === "string" && raw.token.trim()
			? raw.token.trim()
			: undefined;
	const model =
		typeof raw.model === "string" &&
		VALID_ROBOT_MODELS.has(raw.model as RobotModelId)
			? (raw.model as RobotModelId)
			: undefined;
	const level =
		typeof raw.level === "string" &&
		VALID_LEVEL_IDS.has(raw.level as SimulatorLevelId)
			? (raw.level as SimulatorLevelId)
			: undefined;
	const mpRaw = typeof raw.mp === "string" ? raw.mp.trim().toLowerCase() : "";
	const mp: SimulatorMultiplayerLaunchMode | undefined =
		mpRaw === "host" || mpRaw === "join" || mpRaw === "solo"
			? mpRaw
			: undefined;
	const room =
		typeof raw.room === "string" && raw.room.trim()
			? raw.room.trim()
			: undefined;
	const roomKey =
		typeof raw.roomKey === "string" && raw.roomKey.trim()
			? raw.roomKey.trim().slice(0, 48)
			: undefined;
	const name =
		typeof raw.name === "string" && raw.name.trim()
			? raw.name.trim().slice(0, 24)
			: undefined;

	return {
		...(bc ? { bc } : {}),
		...(robotId ? { robotId } : {}),
		...(token ? { token } : {}),
		...(model ? { model } : {}),
		...(level ? { level } : {}),
		...(mp ? { mp } : {}),
		...(room ? { room } : {}),
		...(roomKey ? { roomKey } : {}),
		...(name ? { name } : {}),
	};
}

/**
 * Decode either an `ainekio-pair:<base64url>` string OR a full simulator launch
 * URL containing `#bc=...&token=...` / `?bc=...`.
 */
export function decodeBodyControlPairingCode(
	input: string,
): BodyControlLaunchBundle | undefined {
	const trimmed = input.trim();
	if (!trimmed) {
		return undefined;
	}
	if (trimmed.startsWith("ainekio-pair:")) {
		const decoded = fromBase64UrlUtf8(trimmed.slice("ainekio-pair:".length));
		if (!decoded) {
			return undefined;
		}
		try {
			const parsed = JSON.parse(decoded) as unknown;
			if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
				return undefined;
			}
			const clean = sanitizeBundleRecord(parsed as Record<string, unknown>);
			return Object.keys(clean).length > 0 ? clean : undefined;
		} catch {
			return undefined;
		}
	}
	if (
		trimmed.startsWith("http://") ||
		trimmed.startsWith("https://") ||
		trimmed.startsWith("#")
	) {
		try {
			if (trimmed.startsWith("#")) {
				const cfg = parseSimulatorLaunchParams("", trimmed);
				const { shouldScrubHash: _scrub, ...rest } = cfg;
				return Object.keys(rest).length > 0 ? rest : undefined;
			}
			const u = new URL(trimmed);
			const cfg = parseSimulatorLaunchParams(u.search, u.hash);
			const { shouldScrubHash: _scrub, ...rest } = cfg;
			return Object.keys(rest).length > 0 ? rest : undefined;
		} catch {
			return undefined;
		}
	}
	return undefined;
}

export function parseSimulatorLaunchParams(
	search: string,
	hash: string,
): SimulatorLaunchConfig {
	const qParams = new URLSearchParams(
		search.startsWith("?") ? search.slice(1) : search,
	);
	const hParams = new URLSearchParams(
		hash.startsWith("#") ? hash.slice(1) : hash,
	);

	const merged: Record<string, unknown> = {};
	const pairFromQuery = qParams.get("pair");
	const pairFromHash = hParams.get("pair");
	for (const pairCode of [pairFromQuery, pairFromHash]) {
		if (pairCode) {
			const decoded = decodeBodyControlPairingCode(
				pairCode.startsWith("ainekio-pair:")
					? pairCode
					: `ainekio-pair:${pairCode}`,
			);
			if (decoded) {
				Object.assign(merged, decoded);
			}
		}
	}

	for (const params of [qParams, hParams]) {
		for (const key of [
			"bc",
			"robotId",
			"token",
			"model",
			"level",
			"mp",
			"room",
			"roomKey",
			"name",
		]) {
			const val = params.get(key);
			if (val !== null && val.trim() !== "") {
				merged[key] = val;
			}
		}
	}

	const clean = sanitizeBundleRecord(merged);
	const shouldScrubHash = Boolean(
		hParams.has("token") ||
			hParams.has("pair") ||
			hParams.has("bc") ||
			hParams.has("roomKey"),
	);
	return {
		...clean,
		shouldScrubHash,
	};
}

declare const __SIM_ASSET_HASHES__:
	| Readonly<Record<string, string>>
	| undefined;

/**
 * Append a build-time per-file content hash (`?v=<sha256>`) to static
 * `/sim/*` and `/assets/robots/*` URLs so browsers and Cloudflare CDN keep
 * long cache lifetimes for unchanged files while invalidating immediately
 * whenever a WASM, policy binary, XML, level bundle, or GLB changes.
 */
export function versionedAssetUrl(
	assetPath: string,
	baseUrl = "",
	hashes?: Readonly<Record<string, string>>,
): string {
	const map =
		hashes ??
		(typeof __SIM_ASSET_HASHES__ !== "undefined"
			? __SIM_ASSET_HASHES__
			: undefined);
	const isAbsolute = /^https?:\/\//i.test(assetPath);
	const normalizedPrefix = baseUrl.endsWith("/")
		? baseUrl.slice(0, -1)
		: baseUrl;
	const fullUrl = isAbsolute
		? assetPath
		: `${normalizedPrefix}${assetPath.startsWith("/") ? "" : "/"}${assetPath}`;

	if (!map) {
		return fullUrl;
	}

	let lookupPath: string;
	if (isAbsolute) {
		try {
			lookupPath = new URL(assetPath).pathname;
		} catch {
			return fullUrl;
		}
	} else {
		const pathOnly = assetPath.split(/[?#]/, 1)[0] ?? assetPath;
		lookupPath = pathOnly.startsWith("/") ? pathOnly : `/${pathOnly}`;
	}

	const hash = map[lookupPath];
	if (!hash || /[?&]v=/.test(fullUrl)) {
		return fullUrl;
	}
	const hashIdx = fullUrl.indexOf("#");
	const basePart = hashIdx >= 0 ? fullUrl.slice(0, hashIdx) : fullUrl;
	const fragPart = hashIdx >= 0 ? fullUrl.slice(hashIdx) : "";
	const sep = basePart.includes("?") ? "&" : "?";
	return `${basePart}${sep}v=${hash}${fragPart}`;
}

/**
 * Returns true when a `/robot` WebSocket close code represents an intentional
 * session takeover (`4000`) or non-recoverable protocol/auth error (`4001`,
 * `4002`, `1002`, `1008`) that must NOT trigger automatic reconnect loops.
 */
export function isNonRetryableBodyControlCloseCode(code: number): boolean {
	return (
		code === 4000 ||
		code === 4001 ||
		code === 4002 ||
		code === 1002 ||
		code === 1008
	);
}

const COMMS_INLINE_SPACE_PREFIXES: readonly {
	readonly target: CommsTargetId;
	readonly re: RegExp;
}[] = [
	{ target: "freestyle", re: /^(?:@freestyle|@fs|\/freestyle|\/fs)\s+(.*)$/is },
	{ target: "body", re: /^(?:@body|\/body)\s+(.*)$/is },
	{ target: "ainekio", re: /^(?:@ainekio|@ai|\/ainekio|\/ai)\s+(.*)$/is },
	{ target: "room", re: /^(?:@room|\/room|\/r)\s+(.*)$/is },
];

const COMMS_SUBMIT_PREFIXES: readonly {
	readonly target: CommsTargetId;
	readonly re: RegExp;
}[] = [
	{
		target: "freestyle",
		re: /^(?:@freestyle|@fs|\/freestyle|\/fs)(?:\s+(.*))?$/is,
	},
	{ target: "body", re: /^(?:@body|\/body)(?:\s+(.*))?$/is },
	{
		target: "ainekio",
		re: /^(?:@ainekio|@ai|\/ainekio|\/ai)(?:\s+(.*))?$/is,
	},
	{ target: "room", re: /^(?:@room|\/room|\/r)(?:\s+(.*))?$/is },
];

const FREESTYLE_DSL_HEADS = new Set([
	"face",
	"stance",
	"crouch",
	"lean",
	"knead",
	"paw",
	"stir",
	"stomp",
	"tap",
	"wave",
	"scratch",
	"groove",
	"bow",
	"stretch",
	"arch",
	"hold",
]);

/**
 * Detect a trailing-space inline target prefix while typing so the UI can morph
 * `@fs `, `/fs `, `@body `, `/body `, `@ai `, `/ai `, `@room `, `/r ` into the Target Pill.
 */
export function morphCommsInputPrefix(rawInput: string): {
	readonly target: CommsTargetId;
	readonly remaining: string;
} | null {
	for (const entry of COMMS_INLINE_SPACE_PREFIXES) {
		const m = entry.re.exec(rawInput);
		if (m) {
			return {
				target: entry.target,
				remaining: m[1] ?? "",
			};
		}
	}
	return null;
}

/**
 * Parse a leading `@freestyle`/`/fs`, `@body`, `@ainekio`/`/ai`, or `@room`/`/r`
 * prefix on message submission.
 */
export function parseCommsSubmitTarget(rawInput: string): {
	readonly target: CommsTargetId | null;
	readonly text: string;
} {
	const trimmed = rawInput.trim();
	for (const entry of COMMS_SUBMIT_PREFIXES) {
		const m = entry.re.exec(trimmed);
		if (m) {
			return {
				target: entry.target,
				text: (m[1] ?? "").trim(),
			};
		}
	}
	return { target: null, text: trimmed };
}

/**
 * Auto-detect whether a `@freestyle` prompt is an explicit `dsl:` string or a
 * raw `freestyle-dsl-v1` statement sequence suitable for `< 2 ms` PoseManifold
 * compilation without invoking `:8794/generate`.
 */
export function detectRawFreestyleDsl(rawText: string): string | null {
	const trimmed = rawText.trim();
	if (!trimmed) {
		return null;
	}
	if (/^dsl:/i.test(trimmed)) {
		const body = trimmed.slice(4).trim();
		return body.length > 0 ? body : null;
	}
	const clauses = trimmed
		.split(/[;\n]+/)
		.map((part) => part.trim())
		.filter((part) => part.length > 0);
	if (clauses.length === 0) {
		return null;
	}
	const hasStructure = clauses.length > 1 || trimmed.includes("=");
	for (const clause of clauses) {
		const words = clause.split(/\s+/);
		const head = words[0]?.toLowerCase() ?? "";
		if (!FREESTYLE_DSL_HEADS.has(head)) {
			return null;
		}
		if (!hasStructure && words.length > 2) {
			return null;
		}
	}
	return trimmed;
}

export function computeAvailableCommsTargets(params: {
	readonly bcConnected: boolean;
	readonly mpConnected: boolean;
}): readonly CommsTargetId[] {
	const out: CommsTargetId[] = [];
	if (params.bcConnected) {
		out.push("freestyle", "body", "ainekio");
	} else {
		out.push("body");
	}
	if (params.mpConnected) {
		out.push("room");
	}
	return out;
}

/**
 * Resolve the smart zero-peer auto-default Comms target when no target is manually pinned:
 *   - Never defaults to `@room` when `remotePeerCount === 0` or `roomMuted === true`.
 *   - Prefers `@ainekio` when Body Control + Ainekio OS are live and unfenced.
 *   - Prefers `@freestyle` when Body Control is linked on V2 in standalone mode (or AI fenced).
 *   - Falls back to `@body` in offline pure-browser WASM mode (or non-V2 models).
 */
export function resolveAutoCommsTarget(params: {
	readonly bcConnected: boolean;
	readonly robotModel: RobotModelId;
	readonly aiConnected: boolean;
	readonly aiFenced: boolean;
	readonly mpConnected: boolean;
	readonly remotePeerCount: number;
	readonly roomMuted: boolean;
}): CommsTargetId {
	if (
		params.mpConnected &&
		params.remotePeerCount > 0 &&
		!params.roomMuted
	) {
		return "room";
	}
	if (params.bcConnected) {
		if (params.aiConnected && !params.aiFenced) {
			return "ainekio";
		}
		if (params.robotModel === "v2") {
			return "freestyle";
		}
		return "body";
	}
	return "body";
}
