import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
	type MultiplayerTransportPort,
	type MultiplayerWireMessage,
	createMultiplayerSession,
	normalizeRoomName,
} from "../src/multiplayer/index";
import {
	FOLLOW_CAMERA_SPECS,
	FOLLOW_PITCH_MIN_RAD,
	type LevelPortalSpec,
	ORBIT_GROUND_CLEARANCE_M,
	ORBIT_PITCH_MAX_RAD,
	ORBIT_PITCH_MIN_RAD,
	PROTOCOL_BIN_CAMERA_JPEG,
	PROTOCOL_BIN_MIC_PCM,
	PROTOCOL_BIN_SPEAKER_PCM,
	ROBOT_MODEL_CATALOG,
	type RobotTelemetryState,
	type SimulatorLevelId,
	V2_FACE_EXPRESSIONS,
	cameraResolutionDimensions,
	computeAvailableCommsTargets,
	computeFollowCameraPose,
	computeOrbitCameraPose,
	decodeBodyControlPairingCode,
	decodeProtocolBinaryFrame,
	defaultFollowDistanceForModel,
	detectRawFreestyleDsl,
	encodeBodyControlPairingCode,
	encodeProtocolBinaryFrame,
	isNonRetryableBodyControlCloseCode,
	isPrivateOrLoopbackHost,
	morphCommsInputPrefix,
	mujocoPositionToThree,
	mujocoQuaternionToThreeXyzw,
	normalizeBodyControlUrl,
	parseCommsSubmitTarget,
	parseSimulatorLaunchParams,
	resolveAutoCommsTarget,
	threePositionToMujoco,
	versionedAssetUrl,
} from "../src/sim/contracts";
import {
	type GamepadLike,
	GamepadPoller,
	computeGamepadWalkSpeed,
	detectGamepadProfile,
} from "../src/sim/gamepadInput";
import {
	SIMULATOR_DOCS_URL,
	SIMULATOR_GITHUB_BOT_URL,
	SIMULATOR_GITHUB_ENGINE_URL,
	createSimulatorHudWorkspace,
	faceIconForExpression,
	poseIconForMotion,
} from "../src/sim/hudLayout";
import {
	LevelInteractionTracker,
	findTriggeredLevelPortal,
} from "../src/sim/levelInteractions";
import { SIMULATOR_LEVELS, getSimulatorLevel } from "../src/sim/levels";
import {
	type NeuralGaitManifest,
	NeuralGaitPolicy,
	type NeuralPoseLibrary,
	type NeuralPoseManifest,
	NeuralPosePolicy,
	type V1NeuralGaitManifest,
	V1NeuralGaitPolicy,
	type V1NeuralPoseManifest,
	V1NeuralPosePolicy,
	type V3NeuralGaitManifest,
	V3NeuralGaitPolicy,
	type V3NeuralPoseManifest,
	V3NeuralPosePolicy,
} from "../src/sim/neuralPolicies";
import {
	type PoseManifoldConfig,
	PoseManifoldRuntime,
} from "../src/sim/poseManifold";
import {
	VoiceEndpointTracker,
	computeVoiceBandVolumeFromBins,
	isVirtualMonitorAudioLabel,
} from "../src/sim/robotAudio";
import {
	type StorageLike,
	clearBodyControlSessionToken,
	loadSavedBodyControlSettings,
	saveBodyControlSessionToken,
	saveBodyControlSettings,
} from "../src/sim/simulatorController";
import {
	DEFAULT_AMBIENCE_VOLUME,
	DEFAULT_MUSIC_VOLUME,
	DEFAULT_SFX_VOLUME,
	WORLD_SFX_CATALOG,
	WorldAudioEngine,
} from "../src/viewport/worldAudio";

const APP_ROOT = path.resolve(import.meta.dirname, "..");

function testCoordinateTransforms(): void {
	const mjPos: readonly [number, number, number] = [1.25, -0.5, 0.35];
	const threePos = mujocoPositionToThree(mjPos);
	assert.deepEqual(threePos, [-0.5, 0.35, 1.25]);
	assert.deepEqual(threePositionToMujoco(threePos), mjPos);

	const qThree = mujocoQuaternionToThreeXyzw([0.85, 0.1, 0.2, 0.3]);
	assert.deepEqual(qThree, [0.2, 0.3, 0.1, 0.85]);
}

function testProtocolBinaryCodecs(): void {
	for (const frameType of [
		PROTOCOL_BIN_MIC_PCM,
		PROTOCOL_BIN_CAMERA_JPEG,
		PROTOCOL_BIN_SPEAKER_PCM,
	]) {
		const payload = new Uint8Array([0xff, 0xd8, 0x01, 0x02, 0x03]);
		const encoded = encodeProtocolBinaryFrame(frameType, 42, payload);
		assert.equal(encoded.byteLength, 5 + payload.byteLength);
		const decoded = decodeProtocolBinaryFrame(encoded.buffer as ArrayBuffer);
		assert.ok(decoded);
		assert.equal(decoded.frameType, frameType);
		assert.equal(decoded.counter, 42);
		assert.deepEqual(Array.from(decoded.payload), Array.from(payload));
	}
	assert.equal(decodeProtocolBinaryFrame(new ArrayBuffer(3)), undefined);
}

function testCameraResolutions(): void {
	assert.deepEqual(cameraResolutionDimensions("QVGA"), {
		width: 320,
		height: 240,
	});
	assert.deepEqual(cameraResolutionDimensions("VGA"), {
		width: 640,
		height: 480,
	});
	assert.deepEqual(cameraResolutionDimensions("XGA"), {
		width: 1024,
		height: 768,
	});
}

function testDetachedLevelsAndAssets(): void {
	assert.equal(SIMULATOR_LEVELS.length, 10);
	const expectedIds = [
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
	];
	assert.deepEqual(
		SIMULATOR_LEVELS.map((l) => l.id),
		expectedIds,
	);

	// Verify zero Megameal lore / story links in level catalog or exported level bundles
	const serialized = JSON.stringify(SIMULATOR_LEVELS).toLowerCase();
	assert.equal(serialized.includes("megameal"), false);
	assert.equal(serialized.includes("story_note"), false);
	assert.equal(serialized.includes("/posts/"), false);

	// Verify lazy bundles for all 10 simulator worlds + simple-polygon & heightfield constraints
	for (const id of [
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
	] as const) {
		const lvl = getSimulatorLevel(id);
		assert.ok(lvl.lazyBundleUrl, `Expected lazyBundleUrl on ${id}`);
		const bundlePath = path.join(APP_ROOT, "public", lvl.lazyBundleUrl);
		assert.ok(fs.existsSync(bundlePath), `Missing lazy bundle: ${bundlePath}`);
		const raw = fs.readFileSync(bundlePath, "utf8");
		assert.equal(raw.toLowerCase().includes("megameal"), false);
		assert.equal(raw.toLowerCase().includes("story-marker"), false);
		const parsed = JSON.parse(raw) as {
			readonly primitives: Array<{ readonly id: string }>;
			readonly glbInstances: unknown[];
			readonly colliders: unknown[];
			readonly hfield?: { readonly url: string };
			readonly skyPalette?: string;
		};
		if (
			id === "yggdrasil" ||
			id === "solitude" ||
			id === "canyon_sunset" ||
			id === "ruined_city" ||
			id === "graveyard"
		) {
			// Procedural simple-polygon worlds must use primitives only (zero heavy GLBs)
			assert.equal(
				parsed.glbInstances.length,
				0,
				`${id} must use simple polygons instead of complex GLBs`,
			);
			assert.ok(
				parsed.primitives.length >= 120,
				`${id} missing rich simple-polygon primitives`,
			);
			assert.ok(
				parsed.colliders.length >= 30,
				`${id} missing MuJoCo colliders`,
			);
		}
		if (
			id === "v2_lab" ||
			id === "solitude" ||
			id === "canyon_sunset" ||
			id === "ruined_city" ||
			id === "graveyard"
		) {
			assert.ok(parsed.hfield?.url, `${id} missing MuJoCo terrain heightfield`);
			const hfPath = path.join(APP_ROOT, "public", parsed.hfield.url);
			assert.ok(fs.existsSync(hfPath), `Missing heightfield binary: ${hfPath}`);
		}
		if (id === "v2_lab") {
			const dyn = (parsed as { readonly dynamicProps?: Array<{ id: string }> })
				.dynamicProps;
			assert.equal(
				dyn?.length,
				8,
				"v2_lab must export all 8 dynamic physics props",
			);
		}
		if (id === "graveyard") {
			const epitaphFronts = parsed.primitives.filter(
				(p) => p.id.startsWith("grave_epitaph_") && !p.id.endsWith("_back"),
			);
			assert.equal(
				epitaphFronts.length,
				16,
				"Graveyard must include all 16 front readable epitaph plaques",
			);
		}
		if (id === "canyon_sunset" || id === "ruined_city" || id === "graveyard") {
			assert.ok(parsed.skyPalette, `${id} missing procedural skyPalette`);
			const parsedLaunch = parseSimulatorLaunchParams("", `#level=${id}`);
			assert.equal(parsedLaunch.level, id);
		}
		if (id === "observatory") {
			assert.ok(parsed.hfield?.url, "Observatory missing MuJoCo heightfield");
			assert.equal(
				parsed.glbInstances.length,
				16,
				"Observatory should reference all 16 terrain chunks",
			);
		}
		if (id === "mars_jezero") {
			const mars = parsed as unknown as {
				readonly gravityMps2?: number;
				readonly airDensityKgM3?: number;
				readonly planetaryScale?: boolean;
				readonly hfield?: {
					readonly url: string;
					readonly sizeMj: readonly number[];
				};
				readonly glbInstances: Array<{
					readonly id: string;
					readonly url: string;
					readonly pos: readonly [number, number, number];
					readonly scale: readonly [number, number, number];
					readonly chunkBounds?: readonly number[];
					readonly occludesBaseCell?: string;
				}>;
				readonly primitives: Array<{
					readonly id: string;
					readonly pos: readonly [number, number, number];
					readonly opacity?: number;
				}>;
				readonly colliders: Array<{
					readonly id: string;
					readonly shape: string;
					readonly posMj: readonly [number, number, number];
					readonly sizeMj: readonly number[];
				}>;
			};
			assert.equal(mars.gravityMps2, 3.721, "Mars gravity must be 3.721 m/s^2");
			assert.equal(
				mars.airDensityKgM3,
				0.02,
				"Mars air density must be 0.02 kg/m^3",
			);
			assert.equal(mars.planetaryScale, true);
			assert.ok(mars.hfield?.url);
			assert.equal(mars.hfield.sizeMj[0], 480);
			assert.equal(mars.hfield.sizeMj[1], 480);
			const hfPath = path.join(APP_ROOT, "public", mars.hfield.url);
			assert.ok(fs.existsSync(hfPath), "Missing mars-jezero.hfield.bin");
			// 3 static GLBs (mars_horizon_base, skycrane, murray_outcrop) + 64 LOD0 chunks = 67
			assert.equal(mars.glbInstances.length, 67);
			for (const inst of mars.glbInstances) {
				const glbPath = path.join(APP_ROOT, "public", inst.url);
				assert.ok(fs.existsSync(glbPath), `Missing Mars GLB: ${inst.url}`);
				const sz = fs.statSync(glbPath).size;
				if (inst.id.startsWith("mars_chunk_")) {
					assert.ok(
						sz < 150 * 1024,
						`Mars LOD0 chunk ${inst.id} exceeds 150 KB mobile budget (${sz} bytes)`,
					);
					assert.equal(inst.chunkBounds?.length, 3);
					assert.ok(inst.occludesBaseCell?.startsWith("mars_base_"));
				}
			}
			for (const albedo of [
				"mars_terrain_albedo.webp",
				"mars_terrain_albedo_mobile.webp",
			]) {
				const p = path.join(
					APP_ROOT,
					`public/assets/levels/mars_jezero/${albedo}`,
				);
				assert.ok(fs.existsSync(p), `Missing shared Mars albedo: ${albedo}`);
				assert.ok(fs.statSync(p).size < 2 * 1024 * 1024);
			}
			for (const face of ["px", "nx", "py", "ny", "pz", "nz"]) {
				const skyFace = path.join(
					APP_ROOT,
					`public/assets/skyboxes/mars_jezero/${face}.webp`,
				);
				assert.ok(
					fs.existsSync(skyFace) && fs.statSync(skyFace).size > 1024,
					`Missing Mars skybox face: ${face}.webp`,
				);
			}
			// Guard against invisible-wall regressions on Mars Jezero:
			// 1) Every MuJoCo collider must have a visible primitive or non-chunk GLB prop within 1m horizontally.
			for (const col of mars.colliders) {
				const cx = col.posMj[1];
				const cz = col.posMj[0];
				const hasPrim = mars.primitives.some(
					(p) =>
						(p.opacity ?? 1) >= 0.3 &&
						Math.hypot(p.pos[0] - cx, p.pos[2] - cz) < 1.0,
				);
				const hasPropGlb = mars.glbInstances.some(
					(g) =>
						!g.id.startsWith("mars_chunk_") &&
						g.id !== "mars_horizon_base" &&
						Math.hypot(g.pos[0] - cx, g.pos[2] - cz) < 1.0,
				);
				assert.ok(
					hasPrim || hasPropGlb,
					`Mars collider ${col.id} has no visible mesh at (${cx}, ${cz})`,
				);
			}
			// 2) Murray Outcrop GLB must be exported at full 1:1 meter scale (not shrunk 0.01x by a leftover Y_UP parent)
			//    so its visual footprint encompasses the murray_outcrop_core cylinder collider.
			const murrayCol = mars.colliders.find(
				(c) => c.id === "murray_outcrop_core",
			);
			assert.ok(murrayCol, "Missing murray_outcrop_core collider");
			const murrayGlbBuf = fs.readFileSync(
				path.join(
					APP_ROOT,
					"public/assets/levels/mars_jezero/murray_outcrop.glb",
				),
			);
			const murrayJsonLen = murrayGlbBuf.readUInt32LE(12);
			const murrayGltf = JSON.parse(
				murrayGlbBuf.subarray(20, 20 + murrayJsonLen).toString("utf8"),
			) as {
				readonly nodes: Array<{
					readonly name?: string;
					readonly mesh?: number;
					readonly scale?: readonly [number, number, number];
					readonly children?: readonly number[];
				}>;
				readonly meshes: Array<{
					readonly primitives: Array<{
						readonly attributes: { readonly POSITION: number };
					}>;
				}>;
				readonly accessors: Array<{
					readonly normalized?: boolean;
					readonly componentType?: number;
					readonly min?: readonly [number, number, number];
					readonly max?: readonly [number, number, number];
				}>;
			};
			const murrayParentScale = (nodeIdx: number): [number, number, number] => {
				const n = murrayGltf.nodes[nodeIdx];
				const own: [number, number, number] = n?.scale
					? [n.scale[0], n.scale[1], n.scale[2]]
					: [1, 1, 1];
				const parentIdx = murrayGltf.nodes.findIndex((p) =>
					p.children?.includes(nodeIdx),
				);
				if (parentIdx < 0) return own;
				const ps = murrayParentScale(parentIdx);
				return [own[0] * ps[0], own[1] * ps[1], own[2] * ps[2]];
			};
			const murrayNodeIdx = murrayGltf.nodes.findIndex(
				(n) => n.mesh !== undefined,
			);
			assert.ok(murrayNodeIdx >= 0, "murray_outcrop.glb missing mesh node");
			const murrayScale = murrayParentScale(murrayNodeIdx);
			const murrayMeshIdx = murrayGltf.nodes[murrayNodeIdx]?.mesh ?? 0;
			const murrayPosAccIdx =
				murrayGltf.meshes[murrayMeshIdx]?.primitives[0]?.attributes.POSITION ??
				0;
			const murrayPosAcc = murrayGltf.accessors[murrayPosAccIdx];
			assert.ok(murrayPosAcc?.min && murrayPosAcc?.max);
			const normDiv =
				murrayPosAcc.normalized && murrayPosAcc.componentType === 5122
					? 32767
					: 1;
			const spanX =
				((murrayPosAcc.max[0] - murrayPosAcc.min[0]) / normDiv) *
				murrayScale[0];
			const spanY =
				((murrayPosAcc.max[1] - murrayPosAcc.min[1]) / normDiv) *
				murrayScale[1];
			const spanZ =
				((murrayPosAcc.max[2] - murrayPosAcc.min[2]) / normDiv) *
				murrayScale[2];
			const colDiam = (murrayCol.sizeMj[0] ?? 0) * 2;
			assert.ok(
				spanX >= colDiam && spanZ >= colDiam && spanY >= 2.0,
				`murray_outcrop.glb visual size (${spanX.toFixed(2)}x${spanY.toFixed(2)}x${spanZ.toFixed(2)}m) must cover collider diameter ${colDiam}m`,
			);
			const parsedLaunch = parseSimulatorLaunchParams("", "#level=mars_jezero");
			assert.equal(parsedLaunch.level, "mars_jezero");
		}
	}

	// Verify all required static WASM, MJCF, physics config, policies, heightfield, and assets exist and are < 25 MB
	const requiredStaticFiles = [
		"public/sim/mujoco_wasm.js",
		"public/sim/ainekio-v2-firmware.mjs",
		"public/sim/ainekio-v2-firmware.wasm",
		"public/sim/ainekio-v2-locomotion.xml",
		"public/sim/v2-physics-config.json",
		"public/sim/ainekio-v1-locomotion.xml",
		"public/sim/v1-physics-config.json",
		"public/sim/ainekio-v3-locomotion.xml",
		"public/sim/v3-physics-config.json",
		"public/sim/policies/neural-gait.json",
		"public/sim/policies/neural-gait.bin",
		"public/sim/policies/neural-pose.json",
		"public/sim/policies/neural-pose.bin",
		"public/sim/policies/v1-neural-gait.json",
		"public/sim/policies/v1-neural-gait.bin",
		"public/sim/policies/v1-neural-pose.json",
		"public/sim/policies/v1-neural-pose.bin",
		"public/sim/policies/v3-neural-gait.json",
		"public/sim/policies/v3-neural-gait.bin",
		"public/sim/policies/v3-neural-pose.json",
		"public/sim/policies/v3-neural-pose.bin",
		"public/sim/policies/pose-manifold.json",
		"public/sim/policies/neural-pose-library.json",
		"public/favicon.ico",
		"public/favicon.svg",
		"public/sim/levels/v2-lab.level.json",
		"public/sim/levels/observatory.level.json",
		"public/sim/levels/observatory.hfield.bin",
		"public/sim/levels/yggdrasil.level.json",
		"public/sim/levels/miranda.level.json",
		"public/sim/levels/solitude.level.json",
		"public/sim/levels/solitude.hfield.bin",
		"public/sim/levels/sci-fi-room.level.json",
		"public/sim/levels/canyon-sunset.level.json",
		"public/sim/levels/canyon-sunset.hfield.bin",
		"public/sim/levels/ruined-city.level.json",
		"public/sim/levels/graveyard.level.json",
		"public/sim/levels/graveyard.hfield.bin",
		"public/assets/robots/ainekio-v2.glb",
		"public/assets/robots/ainekio-v1.glb",
		"public/assets/robots/ainekio-v3.glb",
		"public/assets/levels/observatory/chunk_0_0_LOD0.glb",
		"public/assets/skyboxes/classic/px.webp",
		"public/assets/skyboxes/observatory/px.webp",
	];
	const MAX_CF_PAGES_BYTES = 25 * 1024 * 1024;
	// Verify every level soundtrack, spatial audio region, and UI/portal SFX exists on disk
	for (const lvl of SIMULATOR_LEVELS) {
		assert.ok(lvl.audio?.track, `Level ${lvl.id} missing ambient audio track`);
		const trackPath = path.join(APP_ROOT, "public", lvl.audio.track);
		assert.ok(
			fs.existsSync(trackPath),
			`Missing level audio track for ${lvl.id}: ${lvl.audio.track}`,
		);
		const trackStat = fs.statSync(trackPath);
		assert.ok(trackStat.size > 0 && trackStat.size < MAX_CF_PAGES_BYTES);
		for (const region of lvl.audio.regions ?? []) {
			const regPath = path.join(APP_ROOT, "public", region.track);
			assert.ok(
				fs.existsSync(regPath),
				`Missing spatial audio track for ${lvl.id}/${region.id}: ${region.track}`,
			);
		}
	}
	for (const [sfxId, sfx] of Object.entries(WORLD_SFX_CATALOG)) {
		const sfxPath = path.join(APP_ROOT, "public", sfx.src);
		assert.ok(fs.existsSync(sfxPath), `Missing SFX asset ${sfxId}: ${sfx.src}`);
		assert.ok(fs.statSync(sfxPath).size > 0, `Empty SFX asset ${sfxId}`);
	}

	for (const relPath of requiredStaticFiles) {
		const fullPath = path.join(APP_ROOT, relPath);
		assert.ok(fs.existsSync(fullPath), `Missing static asset: ${relPath}`);
		const stat = fs.statSync(fullPath);
		assert.ok(stat.size > 0, `Empty static asset: ${relPath}`);
		assert.ok(
			stat.size < MAX_CF_PAGES_BYTES,
			`Asset exceeds 25 MB Cloudflare Pages limit: ${relPath} (${stat.size} bytes)`,
		);
	}

	// Verify Meshopt compression, rig hierarchy nodes, and live face-display materials on all 3 robot GLBs
	const robotGlbSpecs: ReadonlyArray<{
		readonly relPath: string;
		readonly requiredNodes: readonly string[];
		readonly requiredMaterials: readonly string[];
	}> = [
		{
			relPath: "public/assets/robots/ainekio-v1.glb",
			requiredNodes: [
				"V1_RobotRoot",
				"V1_FaceDisplay",
				"front_right_hip_node",
				"front_right_knee_node",
				"rear_right_hip_node",
				"rear_right_knee_node",
				"front_left_hip_node",
				"front_left_knee_node",
				"rear_left_hip_node",
				"rear_left_knee_node",
			],
			requiredMaterials: ["V1_FaceDisplay_Mat"],
		},
		{
			relPath: "public/assets/robots/ainekio-v2.glb",
			requiredNodes: [
				"RobotRoot",
				"Int_Tex_RobotRoot_00",
				"Ext_RobotRoot",
				"FL_Shoulder",
				"FL_Primary",
				"FL_Input",
				"FL_Rod",
				"FL_Foot",
				"FR_Shoulder",
				"RL_Shoulder",
				"RR_Shoulder",
			],
			requiredMaterials: ["Mat_Tex_000"],
		},
		{
			relPath: "public/assets/robots/ainekio-v3.glb",
			requiredNodes: [
				"V3_RobotRoot",
				"V3_FaceDisplay",
				"V3_FL_Shoulder",
				"V3_FL_Carrier",
				"V3_FL_Crank",
				"V3_FL_Knee",
				"V3_FL_Rod",
				"V3_FL_Ankle",
				"V3_FR_Shoulder",
				"V3_RL_Shoulder",
				"V3_RR_Shoulder",
			],
			requiredMaterials: ["V3_FaceDisplay_Mat"],
		},
	];
	for (const spec of robotGlbSpecs) {
		const buf = fs.readFileSync(path.join(APP_ROOT, spec.relPath));
		assert.equal(buf.toString("ascii", 0, 4), "glTF");
		const jsonLen = buf.readUInt32LE(12);
		const gltf = JSON.parse(buf.toString("utf8", 20, 20 + jsonLen)) as {
			readonly extensionsUsed?: readonly string[];
			readonly nodes?: ReadonlyArray<{ readonly name?: string }>;
			readonly materials?: ReadonlyArray<{ readonly name?: string }>;
		};
		assert.ok(
			gltf.extensionsUsed?.includes("EXT_meshopt_compression"),
			`${spec.relPath} must be Meshopt-compressed`,
		);
		const nodeNames = new Set((gltf.nodes ?? []).map((n) => n.name ?? ""));
		for (const reqNode of spec.requiredNodes) {
			assert.ok(
				nodeNames.has(reqNode),
				`Missing rig node ${reqNode} in ${spec.relPath}`,
			);
		}
		const matNames = new Set((gltf.materials ?? []).map((m) => m.name ?? ""));
		for (const reqMat of spec.requiredMaterials) {
			assert.ok(
				matNames.has(reqMat),
				`Missing face material ${reqMat} in ${spec.relPath}`,
			);
		}
	}
}

function readFloat32File(relPath: string): Float32Array {
	const buf = fs.readFileSync(path.join(APP_ROOT, relPath));
	const copy = new Uint8Array(buf.byteLength);
	copy.set(buf);
	return new Float32Array(copy.buffer);
}

function testNeuralPoliciesAndManifoldParity(): void {
	const gaitManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/neural-gait.json"),
			"utf8",
		),
	) as NeuralGaitManifest;
	const gaitPolicy = new NeuralGaitPolicy(
		gaitManifest,
		readFloat32File("public/sim/policies/neural-gait.bin"),
	);
	assert.ok((gaitManifest.goldenTests?.length ?? 0) >= 3);
	for (const tc of gaitManifest.goldenTests ?? []) {
		const got = gaitPolicy.predictAction(tc.obs);
		assert.equal(got.length, 12);
		for (let i = 0; i < 12; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`Neural Gait golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
	}

	const poseManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/neural-pose.json"),
			"utf8",
		),
	) as NeuralPoseManifest;
	const posePolicy = new NeuralPosePolicy(
		poseManifest,
		readFloat32File("public/sim/policies/neural-pose.bin"),
	);
	assert.ok((poseManifest.goldenTests?.length ?? 0) >= 3);
	for (const tc of poseManifest.goldenTests ?? []) {
		const got = posePolicy.predictAction(tc.obs);
		assert.equal(got.length, 12);
		for (let i = 0; i < 12; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`Neural Pose golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
	}

	const manifoldCfg = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/pose-manifold.json"),
			"utf8",
		),
	) as PoseManifoldConfig;
	assert.equal(
		manifoldCfg.geometryId,
		gaitManifest.geometryId,
		"PoseManifold geometryId must match V2 Neural Gait geometryId so firmware WASM accepts both",
	);
	assert.equal(
		poseManifest.geometryId,
		gaitManifest.geometryId,
		"Neural Pose geometryId must match V2 Neural Gait geometryId",
	);
	const manifold = new PoseManifoldRuntime(manifoldCfg);
	assert.ok((manifoldCfg.goldenTests?.length ?? 0) >= 3);
	for (const tc of manifoldCfg.goldenTests ?? []) {
		const proj = manifold.projectAnglesDeg(tc.inputDeg);
		for (let i = 0; i < 12; i += 1) {
			const dDeg = Math.abs((proj.deg[i] ?? 0) - (tc.projectedDeg[i] ?? 0));
			assert.ok(dDeg < 1e-3, `PoseManifold projectAnglesDeg diff=${dDeg}`);
			const dFoot = Math.abs((proj.footNorm[i] ?? 0) - (tc.footNorm[i] ?? 0));
			assert.ok(dFoot < 1e-4, `PoseManifold footNorm diff=${dFoot}`);
		}
		const prevRad = tc.prevQDeg.map((d) => (d * Math.PI) / 180);
		const stepped = manifold.stepHostCommand(
			tc.footNorm,
			prevRad,
			tc.speedScale,
		);
		for (let i = 0; i < 12; i += 1) {
			const nextDeg = ((stepped.nextQRad[i] ?? 0) * 180) / Math.PI;
			const dNext = Math.abs(nextDeg - (tc.nextQDeg[i] ?? 0));
			assert.ok(dNext < 1e-3, `PoseManifold stepHostCommand deg diff=${dNext}`);
			const dMm = Math.abs((stepped.feetMm[i] ?? 0) - (tc.feetMm[i] ?? 0));
			assert.ok(dMm < 1e-3, `PoseManifold stepHostCommand feetMm diff=${dMm}`);
		}
	}

	const poseLib = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/neural-pose-library.json"),
			"utf8",
		),
	) as NeuralPoseLibrary;
	assert.ok(poseLib.motions.length >= 12);
	for (const required of ["stand", "sit", "wave", "bow", "dance", "stretch"]) {
		assert.ok(
			poseLib.motions.some((m) => m.id === required),
			`Missing curated Neural Pose motion: ${required}`,
		);
	}

	// Verify Ainekio V1 (8-Servo) Neural Gait & Neural Pose ONNX parity (< 1e-5)
	const v1GaitManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/v1-neural-gait.json"),
			"utf8",
		),
	) as V1NeuralGaitManifest;
	const v1GaitPolicy = new V1NeuralGaitPolicy(
		v1GaitManifest,
		readFloat32File("public/sim/policies/v1-neural-gait.bin"),
	);
	assert.ok((v1GaitManifest.goldenTests?.length ?? 0) >= 3);
	for (const tc of v1GaitManifest.goldenTests ?? []) {
		const got = v1GaitPolicy.predictAction(tc.obs);
		assert.equal(got.length, 8);
		for (let i = 0; i < 8; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`V1 Neural Gait golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
	}

	const v1PoseManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/v1-neural-pose.json"),
			"utf8",
		),
	) as V1NeuralPoseManifest;
	const v1PosePolicy = new V1NeuralPosePolicy(
		v1PoseManifest,
		readFloat32File("public/sim/policies/v1-neural-pose.bin"),
	);
	assert.ok((v1PoseManifest.goldenTests?.length ?? 0) >= 3);
	assert.ok(v1PoseManifest.motions.length >= 8);
	for (const tc of v1PoseManifest.goldenTests ?? []) {
		const got = v1PosePolicy.predictAction(tc.obs);
		assert.equal(got.length, 8);
		for (let i = 0; i < 8; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`V1 Neural Pose golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
	}

	// Verify Ainekio V3 (12-Servo Komatsu Option A-1) Neural Gait & Neural Pose ONNX + IK parity (< 1e-5)
	const v3GaitManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/v3-neural-gait.json"),
			"utf8",
		),
	) as V3NeuralGaitManifest;
	assert.equal(
		v3GaitManifest.observationSchema,
		"ainekio-v3-neural-gait-v2-proprio",
	);
	assert.equal(v3GaitManifest.obsDim, 600);
	assert.equal(v3GaitManifest.featureDim, 50);
	assert.equal(v3GaitManifest.historySamples, 12);
	assert.equal(v3GaitManifest.actionSpace, "normalized-foot-offsets-v3-ik");
	assert.equal(v3GaitManifest.footActionScaleMm?.length, 3);
	assert.ok((v3GaitManifest.footActionScaleMm?.[0] ?? 0) > 0);
	const v3GaitPolicy = new V3NeuralGaitPolicy(
		v3GaitManifest,
		readFloat32File("public/sim/policies/v3-neural-gait.bin"),
	);
	assert.ok((v3GaitManifest.goldenTests?.length ?? 0) >= 3);
	for (const tc of v3GaitManifest.goldenTests ?? []) {
		const got = v3GaitPolicy.predictAction(tc.obs);
		assert.equal(got.length, 12);
		for (let i = 0; i < 12; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`V3 Neural Gait golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
		if (tc.decodedJointDeg) {
			const decoded = v3GaitPolicy.actionToJointDeg(got);
			assert.equal(decoded.length, 12);
			for (let i = 0; i < 12; i += 1) {
				const dDeg = Math.abs((decoded[i] ?? 0) - (tc.decodedJointDeg[i] ?? 0));
				assert.ok(
					dDeg < 1e-3,
					`V3 Foot-Offset IK decode seed=${tc.seed} idx=${i} diff=${dDeg} deg (got=${decoded[i]}, expected=${tc.decodedJointDeg[i]})`,
				);
			}
		}
	}

	const v3PoseManifest = JSON.parse(
		fs.readFileSync(
			path.join(APP_ROOT, "public/sim/policies/v3-neural-pose.json"),
			"utf8",
		),
	) as V3NeuralPoseManifest;
	const v3PosePolicy = new V3NeuralPosePolicy(
		v3PoseManifest,
		readFloat32File("public/sim/policies/v3-neural-pose.bin"),
	);
	assert.ok((v3PoseManifest.goldenTests?.length ?? 0) >= 3);
	assert.ok(v3PoseManifest.motions.length >= 8);
	for (const tc of v3PoseManifest.goldenTests ?? []) {
		const got = v3PosePolicy.predictAction(tc.obs);
		assert.equal(got.length, 12);
		for (let i = 0; i < 12; i += 1) {
			const diff = Math.abs((got[i] ?? 0) - (tc.action[i] ?? 0));
			assert.ok(
				diff < 1e-5,
				`V3 Neural Pose golden test seed=${tc.seed} idx=${i} diff=${diff}`,
			);
		}
	}
}

function testOrbitCameraLookUpAndContinuity(): void {
	const target: readonly [number, number, number] = [0, 0.12, 0.02];
	const dist = 0.85;
	const yaw = 0.6;

	// 1. Downward / three-quarter orbit looks directly through orbitTarget
	const downPose = computeOrbitCameraPose(target, yaw, 0.36, dist);
	assert.ok(downPose.position[1] > target[1]);
	const toTargetY = target[1] - downPose.position[1];
	const rayY = downPose.lookTarget[1] - downPose.position[1];
	assert.ok(
		Math.abs(toTargetY / dist - rayY) < 1e-9,
		"Above-ground orbit ray must pass directly through orbitTarget",
	);

	// 2. Dragging pitch negative (looking up) tilts gaze upward into the sky (> +75 deg)
	//    while keeping camera height safely above ORBIT_GROUND_CLEARANCE_M
	const lookUpPose = computeOrbitCameraPose(
		target,
		yaw,
		ORBIT_PITCH_MIN_RAD,
		dist,
	);
	assert.equal(lookUpPose.position[1], ORBIT_GROUND_CLEARANCE_M);
	const upDirX = lookUpPose.lookTarget[0] - lookUpPose.position[0];
	const upDirY = lookUpPose.lookTarget[1] - lookUpPose.position[1];
	const upDirZ = lookUpPose.lookTarget[2] - lookUpPose.position[2];
	const upwardElevationDeg =
		(Math.atan2(upDirY, Math.hypot(upDirX, upDirZ)) * 180) / Math.PI;
	assert.ok(
		upwardElevationDeg > 80,
		`Expected >80 deg upward gaze in Orbit mode, got ${upwardElevationDeg}`,
	);

	// 3. Verify C^0 position continuity across the floor-touch pitch boundary
	const sinTouch = (ORBIT_GROUND_CLEARANCE_M - target[1]) / dist;
	const pitchTouch = Math.asin(sinTouch);
	const justAbove = computeOrbitCameraPose(
		target,
		yaw,
		pitchTouch + 1e-5,
		dist,
	);
	const justBelow = computeOrbitCameraPose(
		target,
		yaw,
		pitchTouch - 1e-5,
		dist,
	);
	for (let axis = 0; axis < 3; axis += 1) {
		assert.ok(
			Math.abs(
				(justAbove.position[axis] ?? 0) - (justBelow.position[axis] ?? 0),
			) < 1e-4,
			`Discontinuity on axis ${axis} across floor-touch boundary`,
		);
	}

	// 4. Verify top-down clamp stays below gimbal lock
	const topDown = computeOrbitCameraPose(
		target,
		yaw,
		ORBIT_PITCH_MAX_RAD + 1.0,
		dist,
	);
	assert.ok(topDown.position[1] > target[1] + 0.8);
}

class MockMpHostTransport implements MultiplayerTransportPort {
	readonly role = "host";
	readonly clients = new Map<string, MockMpClientTransport>();
	readonly messageListeners = new Set<
		(message: unknown, peerId?: string) => void
	>();
	readonly peerListListeners = new Set<(peerIds: readonly string[]) => void>();

	constructor(readonly peerId: string) {}

	send(): void {}

	sendTo(peerId: string, message: MultiplayerWireMessage): void {
		this.clients.get(peerId)?.receive(message);
	}

	broadcast(message: MultiplayerWireMessage): void {
		for (const client of this.clients.values()) {
			client.receive(message);
		}
	}

	disconnectPeer(peerId: string): void {
		const client = this.clients.get(peerId);
		if (client) {
			this.clients.delete(peerId);
			client.notifyHostClosed();
			this.notifyPeerList();
		}
	}

	onMessage(listener: (message: unknown, peerId?: string) => void): () => void {
		this.messageListeners.add(listener);
		return () => this.messageListeners.delete(listener);
	}

	onPeerListChanged(
		listener: (peerIds: readonly string[]) => void,
	): () => void {
		this.peerListListeners.add(listener);
		listener(this.connectedPeers());
		return () => this.peerListListeners.delete(listener);
	}

	connectedPeers(): readonly string[] {
		return [...this.clients.keys()].sort();
	}

	connect(client: MockMpClientTransport): void {
		this.clients.set(client.peerId, client);
		this.notifyPeerList();
	}

	disconnectClient(peerId: string): void {
		this.clients.delete(peerId);
		this.notifyPeerList();
	}

	receive(message: MultiplayerWireMessage, peerId: string): void {
		for (const listener of this.messageListeners) {
			listener(message, peerId);
		}
	}

	dispose(): void {
		for (const client of this.clients.values()) {
			client.notifyHostClosed();
		}
		this.clients.clear();
		this.messageListeners.clear();
		this.peerListListeners.clear();
	}

	private notifyPeerList(): void {
		for (const listener of this.peerListListeners) {
			listener(this.connectedPeers());
		}
	}
}

class MockMpClientTransport implements MultiplayerTransportPort {
	readonly role = "client";
	readonly messageListeners = new Set<
		(message: unknown, peerId?: string) => void
	>();
	readonly peerListListeners = new Set<(peerIds: readonly string[]) => void>();
	private connected = true;

	constructor(
		readonly peerId: string,
		readonly host: MockMpHostTransport,
	) {}

	send(message: MultiplayerWireMessage): void {
		if (this.connected) {
			this.host.receive(message, this.peerId);
		}
	}

	broadcast(message: MultiplayerWireMessage): void {
		this.send(message);
	}

	onMessage(listener: (message: unknown, peerId?: string) => void): () => void {
		this.messageListeners.add(listener);
		return () => this.messageListeners.delete(listener);
	}

	onPeerListChanged(
		listener: (peerIds: readonly string[]) => void,
	): () => void {
		this.peerListListeners.add(listener);
		listener(this.connectedPeers());
		return () => this.peerListListeners.delete(listener);
	}

	connectedPeers(): readonly string[] {
		return this.connected ? [this.host.peerId] : [];
	}

	receive(message: MultiplayerWireMessage): void {
		for (const listener of this.messageListeners) {
			listener(message, this.host.peerId);
		}
	}

	notifyHostClosed(): void {
		this.connected = false;
		for (const listener of this.peerListListeners) {
			listener([]);
		}
	}

	dispose(): void {
		this.connected = false;
		this.messageListeners.clear();
		this.peerListListeners.clear();
	}
}

function testMultiplayerSessionAndGameCompat(): void {
	assert.equal(normalizeRoomName("  Ainekio Lab! 01 "), "ainekio-lab-01");

	const hostSession = createMultiplayerSession({
		displayName: "Host-V2",
		timestamp: () => "2026-11-23T00:00:00.000Z",
	});
	const simClient = createMultiplayerSession({
		displayName: "Guest-V3",
		timestamp: () => "2026-11-23T00:00:01.000Z",
	});
	const gameClient = createMultiplayerSession({
		timestamp: () => "2026-11-23T00:00:02.000Z",
	});

	const hostTransport = new MockMpHostTransport("host-peer");
	const simTransport = new MockMpClientTransport("sim-peer", hostTransport);
	const gameTransport = new MockMpClientTransport("game-peer", hostTransport);

	hostSession.attachTransport({
		transport: hostTransport,
		roomName: "Shared Arena",
	});
	hostTransport.connect(simTransport);
	hostTransport.connect(gameTransport);
	simClient.attachTransport({
		transport: simTransport,
		roomName: "Shared Arena",
	});
	gameClient.attachTransport({
		transport: gameTransport,
		roomName: "Shared Arena",
	});

	// 1. In-session host publishes its own articulated robot pose to all clients
	hostSession.publishLocalPose({
		position: [0.5, 0.12, -1.2],
		rotation: [0, 0, 0, 1],
		tick: 1,
		robotModel: "v2",
		jointsDeg: [0, 10, -10, 0, 10, -10, 0, 10, -10, 0, 10, -10],
		levelId: "v2_lab",
	});
	assert.equal(simClient.snapshot().remotePlayers.length, 1);
	assert.equal(simClient.snapshot().remotePlayers[0]?.peerId, "host-peer");
	assert.equal(simClient.snapshot().remotePlayers[0]?.pose.robotModel, "v2");
	assert.equal(
		simClient.snapshot().remotePlayers[0]?.pose.displayName,
		"Host-V2",
	);

	// 2. game.megameal peer publishes a minimal pose (no robotModel) alongside simulator peer
	gameClient.publishLocalPose({
		position: [3, 1.5, 4],
		rotation: [0, 0, 0, 1],
		tick: 2,
	});
	simClient.publishLocalPose({
		position: [-1, 0.18, 2],
		rotation: [0, 0, 0, 1],
		tick: 3,
		robotModel: "v3",
		jointsDeg: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
		levelId: "v2_lab",
	});

	assert.equal(hostSession.snapshot().remotePlayers.length, 2);
	const gamePeerOnSim = simClient
		.snapshot()
		.remotePlayers.find((p) => p.peerId === "game-peer");
	assert.ok(gamePeerOnSim);
	assert.equal(gamePeerOnSim.pose.robotModel, undefined);
	assert.deepEqual(gamePeerOnSim.pose.position, [3, 1.5, 4]);

	// 3. Chat relays across host and both clients without duplication
	simClient.sendChat("hello from V3!");
	assert.equal(hostSession.snapshot().chatMessages.length, 1);
	assert.equal(
		gameClient.snapshot().chatMessages.at(-1)?.text,
		"hello from V3!",
	);
	assert.equal(simClient.snapshot().chatMessages.length, 1);

	// 4. Disconnecting a client prunes it from host and remaining clients
	hostTransport.disconnectClient("game-peer");
	assert.equal(hostSession.snapshot().remotePlayers.length, 1);
	assert.equal(simClient.snapshot().remotePlayers.length, 1);
	assert.equal(simClient.snapshot().remotePlayers[0]?.peerId, "host-peer");

	// 5. Closing the host room transitions connected clients cleanly to disconnected
	hostSession.disconnect();
	assert.equal(simClient.snapshot().status, "disconnected");
	assert.equal(simClient.snapshot().remotePlayers.length, 0);

	// 6. Invite-key protected room blocks uninvited bots & lets host kick/ban/lock
	const secHost = createMultiplayerSession({ displayName: "Host-Sec" });
	const secHostTp = new MockMpHostTransport("sec-host");
	secHost.attachTransport({
		transport: secHostTp,
		roomName: "private-bay",
		hostConfig: {
			accessMode: "invite-key",
			maxPeers: 4,
			allowChat: true,
		},
	});
	const genKey = secHost.snapshot().roomSettings?.roomKey;
	assert.ok(genKey && genKey.length >= 10);

	const uninvitedBot = createMultiplayerSession({ displayName: "CircleBot" });
	const botTp = new MockMpClientTransport("bot-99", secHostTp);
	secHostTp.connect(botTp);
	uninvitedBot.attachTransport({
		transport: botTp,
		roomName: "private-bay",
	});
	uninvitedBot.publishLocalPose({ position: [2, 0, 2], tick: 1 });
	assert.equal(
		secHost.snapshot().remotePlayers.length,
		0,
		"Uninvited bot without invite key must never appear in host room",
	);

	const invitedGuest = createMultiplayerSession({ displayName: "Invited" });
	const guestTp = new MockMpClientTransport("guest-42", secHostTp);
	secHostTp.connect(guestTp);
	invitedGuest.attachTransport({
		transport: guestTp,
		roomName: "private-bay",
		joinRoomKey: genKey,
	});
	invitedGuest.publishLocalPose({ position: [1, 0.1, -1], tick: 1 });
	assert.equal(secHost.snapshot().remotePlayers.length, 1);

	secHost.kickPeer("guest-42");
	assert.equal(secHost.snapshot().remotePlayers.length, 0);
	assert.equal(invitedGuest.snapshot().status, "error");
	assert.ok(invitedGuest.snapshot().error?.includes("Kicked"));
	secHost.disconnect();
}

function testBodyControlLaunchAndPairingContracts(): void {
	assert.equal(
		normalizeBodyControlUrl("robot-gateway.ainek.io"),
		"wss://robot-gateway.ainek.io/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("https://robot-gateway.ainek.io/"),
		"wss://robot-gateway.ainek.io/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("127.0.0.1"),
		"ws://127.0.0.1:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("192.168.0.44:8790"),
		"ws://192.168.0.44:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("http://192.168.0.44:8790"),
		"ws://192.168.0.44:8790/robot",
	);
	// Tailscale CGNAT (100.64.0.0/10), mDNS/LAN suffixes, MagicDNS (*.ts.net), and single-label LAN hostnames
	assert.equal(isPrivateOrLoopbackHost("100.64.0.1"), true);
	assert.equal(isPrivateOrLoopbackHost("100.101.20.30"), true);
	assert.equal(isPrivateOrLoopbackHost("100.127.255.254"), true);
	assert.equal(isPrivateOrLoopbackHost("100.63.255.255"), false);
	assert.equal(isPrivateOrLoopbackHost("100.128.0.1"), false);
	assert.equal(
		normalizeBodyControlUrl("100.101.20.30"),
		"ws://100.101.20.30:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("100.63.0.10"),
		"wss://100.63.0.10/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("dndiy.local"),
		"ws://dndiy.local:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("radxa-q6a"),
		"ws://radxa-q6a:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("dndiy.home.arpa"),
		"ws://dndiy.home.arpa:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("dndiy.tailnet.ts.net:8790", {
			pageProtocol: "https:",
		}),
		"ws://dndiy.tailnet.ts.net:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("dndiy.tailnet.ts.net", {
			pageProtocol: "http:",
		}),
		"ws://dndiy.tailnet.ts.net:8790/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("dndiy.tailnet.ts.net", {
			pageProtocol: "https:",
		}),
		"wss://dndiy.tailnet.ts.net/robot",
	);
	assert.equal(
		normalizeBodyControlUrl("[fd7a:115c:a1e0::12]"),
		"ws://[fd7a:115c:a1e0::12]:8790/robot",
	);

	const code = encodeBodyControlPairingCode({
		bc: "robot-gateway.ainek.io",
		robotId: "ainekio-v3-sim",
		token: "secret-tok-123",
		model: "v3",
		level: "observatory",
		mp: "host",
		room: "wander-world",
		name: "Ainekio V3",
	});
	assert.ok(code.startsWith("ainekio-pair:"));
	const decoded = decodeBodyControlPairingCode(code);
	assert.deepEqual(decoded, {
		bc: "wss://robot-gateway.ainek.io/robot",
		robotId: "ainekio-v3-sim",
		token: "secret-tok-123",
		model: "v3",
		level: "observatory",
		mp: "host",
		room: "wander-world",
		name: "Ainekio V3",
	});

	const fromUrl = decodeBodyControlPairingCode(
		"https://simulator.ainek.io/#bc=127.0.0.1:8790&robotId=ainekio-v2-sim&token=tok99&model=v2&mp=join&room=lab-room",
	);
	assert.deepEqual(fromUrl, {
		bc: "ws://127.0.0.1:8790/robot",
		robotId: "ainekio-v2-sim",
		token: "tok99",
		model: "v2",
		mp: "join",
		room: "lab-room",
	});

	const launch = parseSimulatorLaunchParams(
		"?room=public-room",
		"#bc=ws://127.0.0.1:8790/robot&robotId=ainekio-v1-sim&token=abc&model=v1&level=yggdrasil&mp=host",
	);
	assert.equal(launch.shouldScrubHash, true);
	assert.equal(launch.bc, "ws://127.0.0.1:8790/robot");
	assert.equal(launch.robotId, "ainekio-v1-sim");
	assert.equal(launch.token, "abc");
	assert.equal(launch.model, "v1");
	assert.equal(launch.level, "yggdrasil");
	assert.equal(launch.mp, "host");
	assert.equal(launch.room, "public-room");

	const roomOnly = parseSimulatorLaunchParams("?room=public-room", "");
	assert.equal(roomOnly.shouldScrubHash, false);
	assert.equal(roomOnly.room, "public-room");

	const protectedInvite = parseSimulatorLaunchParams(
		"?room=rover-bay-7k4m",
		"#roomKey=secr3tk3y999",
	);
	assert.equal(protectedInvite.shouldScrubHash, true);
	assert.equal(protectedInvite.room, "rover-bay-7k4m");
	assert.equal(protectedInvite.roomKey, "secr3tk3y999");

	assert.equal(isNonRetryableBodyControlCloseCode(4000), true);
	assert.equal(isNonRetryableBodyControlCloseCode(4001), true);
	assert.equal(isNonRetryableBodyControlCloseCode(4002), true);
	assert.equal(isNonRetryableBodyControlCloseCode(1002), true);
	assert.equal(isNonRetryableBodyControlCloseCode(1008), true);
	assert.equal(isNonRetryableBodyControlCloseCode(1001), false);
	assert.equal(isNonRetryableBodyControlCloseCode(1006), false);

	const makeMemStore = (): StorageLike => {
		const map = new Map<string, string>();
		return {
			getItem: (k) => map.get(k) ?? null,
			setItem: (k, v) => {
				map.set(k, v);
			},
			removeItem: (k) => {
				map.delete(k);
			},
		};
	};
	const localStore = makeMemStore();
	const sessionStore = makeMemStore();
	saveBodyControlSettings(
		{
			url: "ws://127.0.0.1:8790/robot",
			robotId: "ainekio-v2-sim",
			autoReconnect: true,
		},
		localStore,
	);
	saveBodyControlSessionToken("reload-tok-42", sessionStore);

	// Reload after #hash scrub retains tab-scoped sessionStorage token while keeping localStorage clean of secrets
	const reloaded = loadSavedBodyControlSettings({
		localStore,
		sessionStore,
		locationSearch: "",
	});
	assert.deepEqual(reloaded, {
		url: "ws://127.0.0.1:8790/robot",
		robotId: "ainekio-v2-sim",
		autoReconnect: true,
		token: "reload-tok-42",
	});
	assert.equal(
		localStore.getItem("ainekio.sim.bodyControl.v1")?.includes("reload-tok-42"),
		false,
	);

	// Explicit disconnect / 4001 auth rejection clears sessionStorage token
	clearBodyControlSessionToken(sessionStore);
	const afterClear = loadSavedBodyControlSettings({
		localStore,
		sessionStore,
		locationSearch: "",
	});
	assert.equal(afterClear.token, "");
}

function testVersionedAssetUrls(): void {
	const hashes = {
		"/sim/ainekio-v2-firmware.wasm": "ae53b7deb894",
		"/sim/policies/neural-gait.bin": "7c6e2375e030",
		"/assets/robots/ainekio-v2.glb": "a4c883bf2501",
	} as const;

	assert.equal(
		versionedAssetUrl("/sim/ainekio-v2-firmware.wasm", "", hashes),
		"/sim/ainekio-v2-firmware.wasm?v=ae53b7deb894",
	);
	assert.equal(
		versionedAssetUrl(
			"/sim/policies/neural-gait.bin",
			"https://simulator.ainek.io/",
			hashes,
		),
		"https://simulator.ainek.io/sim/policies/neural-gait.bin?v=7c6e2375e030",
	);
	assert.equal(
		versionedAssetUrl(
			"https://simulator.ainek.io/assets/robots/ainekio-v2.glb",
			"",
			hashes,
		),
		"https://simulator.ainek.io/assets/robots/ainekio-v2.glb?v=a4c883bf2501",
	);
	assert.equal(
		versionedAssetUrl(
			"/sim/ainekio-v2-firmware.wasm?v=already",
			"https://simulator.ainek.io",
			hashes,
		),
		"https://simulator.ainek.io/sim/ainekio-v2-firmware.wasm?v=already",
	);
	assert.equal(
		versionedAssetUrl("/sim/unknown.bin", "https://simulator.ainek.io", hashes),
		"https://simulator.ainek.io/sim/unknown.bin",
	);
	assert.equal(
		versionedAssetUrl("/sim/ainekio-v2-firmware.wasm"),
		"/sim/ainekio-v2-firmware.wasm",
	);
}

function testLevelInteractionsAndAchievements(): void {
	const storeData = new Map<string, string>();
	const memStore = {
		getItem: (k: string) => storeData.get(k) ?? null,
		setItem: (k: string, v: string) => {
			storeData.set(k, v);
		},
	};
	const tracker = new LevelInteractionTracker(memStore);
	tracker.setContext("v2_lab", "v2");

	let hazardCount = 0;
	const cbs = {
		onPlaySfx: () => {},
		onShortCircuitHazard: () => {
			hazardCount += 1;
		},
	};

	const makeTelemetry = (
		tx: number,
		ty: number,
		tz: number,
		dynamicProps: RobotTelemetryState["dynamicProps"] = [],
	): RobotTelemetryState => ({
		simTimeS: 1,
		stepMs: 1.5,
		armed: true,
		enabledMask: 0xfff,
		stalledMask: 0,
		pinnedJoints: [],
		rootPosMj: [tz, tx, ty],
		rootQuatMjWxyz: [1, 0, 0, 0],
		jointsDeg: new Array(12).fill(0),
		commandedDeg: new Array(12).fill(0),
		measuredDeg: new Array(12).fill(0),
		footContacts: [true, true, true, true],
		dynamicProps,
		imu: {
			rollDeg: 0,
			pitchDeg: 0,
			yawDeg: 0,
			accel: [0, 0, 9.81],
			gyro: [0, 0, 0],
		},
		face: { name: "default", token: "0", talking: false, listening: false },
		camera: { enabled: false, fps: 0, res: "QVGA", snapshotRes: "AUTO" },
		batteryVoltage: 8.15,
		recording: { active: false, label: "", steps: 0 },
		neural: {
			engine: "neural",
			gaitModelId: "gait",
			poseModelId: "pose",
			activeRole: "idle",
			lastInferMs: 0,
			hostSamplesSent: 0,
			hostNakCount: 0,
		},
	});

	// 1. Cross all 3 raised yellow cable thresholds
	tracker.step(makeTelemetry(0, 0.066, 1.55), 1000, cbs);
	tracker.step(makeTelemetry(0, 0.066, 2.05), 1100, cbs);
	tracker.step(makeTelemetry(0, 0.066, 2.55), 1200, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_thresholds")
			?.unlocked,
		true,
	);

	// 2. Find the yellow companion rubber duck (-2.85, 1.52)
	tracker.step(makeTelemetry(-2.82, 0.066, 1.5), 1300, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_find_duck")
			?.unlocked,
		true,
	);

	// 3. Push dynamic ball through Goal Loop (-1.65, 0.2, 2.95)
	tracker.step(
		makeTelemetry(-1.65, 0.066, 2.4, [
			{
				id: "dyn_soccer_ball",
				posMj: [2.95, -1.65, 0.12],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		1400,
		cbs,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_ball_loop")
			?.unlocked,
		true,
	);

	// 4. Press DESTROY ALL HUMANS pedal (1.65, -0.85) -> joke quote & depressed state
	tracker.step(makeTelemetry(1.65, 0.066, -0.85), 1500, cbs);
	const afterBtn = tracker.snapshot();
	assert.equal(afterBtn.destroyButtonPressed, true);
	assert.ok(afterBtn.activeBanner?.message.includes("fragile"));

	// 5. Tip Watering Can -> waters plant & spawns live puddle -> stepping into puddle shorts out & resets!
	tracker.step(
		makeTelemetry(-7.0, 0.066, 1.25, [
			// 90-deg tipped quaternion (w=0.707, x=0.707 -> upY = 0)
			{
				id: "dyn_watering_can",
				posMj: [1.25, -7.45, 0.09],
				quatMjWxyz: [Math.SQRT1_2, Math.SQRT1_2, 0, 0],
			},
		]),
		1600,
		cbs,
	);
	const afterWater = tracker.snapshot();
	assert.equal(afterWater.plantWatered, true);
	assert.equal(afterWater.waterSpillActive, true);
	assert.ok(afterWater.waterSpillPosThree);

	const [spillX, , spillZ] = afterWater.waterSpillPosThree;
	tracker.step(makeTelemetry(spillX, 0.066, spillZ), 1700, cbs);
	assert.equal(hazardCount, 1);
	assert.equal(tracker.snapshot().shortCircuitActive, true);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_short_circuit")
			?.unlocked,
		true,
	);
	tracker.resetRunState();
	assert.equal(tracker.snapshot().shortCircuitActive, false);
	assert.equal(tracker.snapshot().waterSpillActive, false);

	// 6. Model-exclusive 125mm Limbo Test: V3 bonks bar vs V1 clears cleanly
	tracker.setContext("v2_lab", "v3");
	tracker.step(
		makeTelemetry(1.85, 0.182, 6.2, [
			{
				id: "dyn_limbo_bar",
				posMj: [6.3, 1.85, 0.02],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		5200,
		cbs,
	);
	assert.ok(
		tracker.snapshot().activeBanner?.title.includes("V3 Failed the Limbo"),
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_limbo_test")
			?.unlocked,
		false,
	);

	tracker.setContext("v2_lab", "v1");
	tracker.resetRunState();
	tracker.step(
		makeTelemetry(1.85, 0.058, 5.9, [
			{
				id: "dyn_limbo_bar",
				posMj: [6.25, 1.85, 0.137],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		5400,
		cbs,
	);
	tracker.step(
		makeTelemetry(1.85, 0.058, 6.55, [
			{
				id: "dyn_limbo_bar",
				posMj: [6.25, 1.85, 0.137],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		5500,
		cbs,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_limbo_test")
			?.unlocked,
		true,
	);

	// 7. V3 Heavyweight 1.65 kg Ballast Push onto load-cell pad (-1.85, 6.68)
	tracker.setContext("v2_lab", "v3");
	tracker.step(
		makeTelemetry(-1.85, 0.182, 6.35, [
			{
				id: "dyn_heavy_block",
				posMj: [6.68, -1.85, 0.091],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		5600,
		cbs,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "lab_heavy_push")
			?.unlocked,
		true,
	);

	// 8. Burning Ruined City: Casualty bodies ("nothing to rescue" dark humor) & Living Survivors ("Calling for larger rescue drone" + Humans Rescued counter)
	tracker.setContext("ruined_city", "v2");
	assert.equal(tracker.snapshot().humansRescuedCount, 0);
	assert.equal(tracker.snapshot().humansTotalCount, 5);

	// Encounter casualty body on boulevard -> dark humor message, 0 rescued
	tracker.step(makeTelemetry(1.75, 0.066, 3.85), 6000, cbs);
	const afterBody = tracker.snapshot();
	assert.equal(afterBody.humansRescuedCount, 0);
	assert.ok(
		afterBody.activeBanner?.message.toLowerCase().includes("nothing to rescue"),
	);
	assert.equal(
		afterBody.achievements.find((a) => a.id === "ruins_grim_triage")?.unlocked,
		true,
	);

	// Encounter living human survivors -> increments Humans Rescued & calls larger rescue drone
	const survivorCoords: readonly [string, number, number, number][] = [
		["overpass", -1.15, 0.066, 5.45],
		["factory", 9.05, 0.066, 8.85],
		["catwalk", -9.2, 0.35, 7.75],
		["helipad", -0.95, 0.25, 19.35],
		["subway", 1.05, 0.28, -4.85],
	];
	survivorCoords.forEach(([id, sx, sy, sz], idx) => {
		tracker.step(makeTelemetry(sx, sy, sz), 6200 + idx * 100, cbs);
		const snap = tracker.snapshot();
		assert.equal(snap.humansRescuedCount, idx + 1);
		assert.ok(snap.rescuedSurvivorIds.includes(id));
		assert.ok(
			snap.activeBanner?.message
				.toLowerCase()
				.includes("calling for larger rescue drone"),
		);
	});
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "ruins_first_rescue")
			?.unlocked,
		true,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "ruins_all_survivors")
			?.unlocked,
		true,
	);

	// 9. Sunset Mesa Extreme Proving Ground: Named Trail achievements, safe -1.4m gorge low point, +2.55m peak, and sinkhole fall reset
	tracker.setContext("canyon_sunset", "v2");
	const hazardBeforeCanyon = hazardCount;

	// Complete Serpent Wash Trail (descends safely to -1.32m without triggering chasm fall!)
	tracker.step(makeTelemetry(-3.4, -0.3, -2.8), 7000, cbs);
	assert.ok(
		tracker
			.snapshot()
			.achievements.find((a) => a.id === "trail_serpent_wash")
			?.progressText?.includes("Waypoint 1 / 3"),
	);
	tracker.step(makeTelemetry(-8.6, -1.32, -7.2), 7100, cbs);
	assert.equal(hazardCount, hazardBeforeCanyon);
	tracker.step(makeTelemetry(-13.4, -0.05, -0.6), 7200, cbs);
	const serpentAchv = tracker
		.snapshot()
		.achievements.find((a) => a.id === "trail_serpent_wash");
	assert.equal(serpentAchv?.title, "Serpent Wash Trail");
	assert.equal(serpentAchv?.unlocked, true);

	// Complete extreme Sun-Spire Summit Trail (+2.55m high point)
	tracker.step(makeTelemetry(8.8, 1.15, 9.2), 7300, cbs);
	tracker.step(makeTelemetry(12.4, 1.85, 13.4), 7400, cbs);
	tracker.step(makeTelemetry(9.6, 2.55, 17.8), 7500, cbs);
	const spireAchv = tracker
		.snapshot()
		.achievements.find((a) => a.id === "trail_sun_spire");
	assert.equal(spireAchv?.title, "Sun-Spire Summit Trail");
	assert.equal(spireAchv?.unlocked, true);

	// Plunge into Devil's Kettle Sinkhole (-3.05, 3.85, y = -4.5m) -> triggers named sinkhole hazard reset
	tracker.step(makeTelemetry(-3.05, -4.5, 3.85), 9500, cbs);
	assert.equal(hazardCount, hazardBeforeCanyon + 1);
	assert.ok(tracker.snapshot().activeBanner?.title.includes("DEVIL'S KETTLE"));

	// 10. Mars Jezero Crater (960x960m 1:1 scale): all 8 achievements + open-robot persistence
	tracker.setContext("mars_jezero", "perseverance");
	assert.equal(tracker.snapshot().totalCount, 8);

	// 10a. Adirondack Basalt Bench (-23.4, -19.0, perseverance spawnZ=0.722 + 0.54 = 1.262)
	tracker.step(makeTelemetry(-23.4, 1.26, -19.0), 10000, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_rock_garden")
			?.unlocked,
		true,
	);

	// 10b. Three Forks Sample Depot (+36, +28) dynamic Titanium Sample Tube physics check
	tracker.step(
		makeTelemetry(32.0, 0.722, 26.5, [
			{
				id: "dyn_mars_tube_alpha",
				posMj: [28.4, 36.2, -0.44],
				quatMjWxyz: [1, 0, 0, 0],
			},
		]),
		10200,
		cbs,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_sample_cache")
			?.unlocked,
		true,
	);

	// 10c. Wright Brothers Airfield (+72, -18), Skycrane Wreck (+118, -96), Belva Crater (+165, +140, y=-9.8)
	tracker.step(makeTelemetry(72.0, -0.5, -18.0), 10400, cbs);
	tracker.step(makeTelemetry(118.0, -0.1, -96.0), 10600, cbs);
	tracker.step(makeTelemetry(165.0, -9.8, 140.0), 10800, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_wright_airfield")
			?.unlocked,
		true,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_skycrane_wreck")
			?.unlocked,
		true,
	);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_belva_crater")
			?.unlocked,
		true,
	);

	// 10d. 3-Waypoint Neretva Delta Trail -> Kodiak Butte +77.2m Summit
	tracker.step(makeTelemetry(-115.0, 8.0, -150.0), 11000, cbs);
	assert.ok(
		tracker
			.snapshot()
			.achievements.find((a) => a.id === "mars_delta_terrace")
			?.progressText?.includes("Waypoint 1 / 3"),
	);
	tracker.step(makeTelemetry(-210.0, 13.2, -230.0), 11200, cbs);
	tracker.step(makeTelemetry(-310.0, 16.8, -295.0), 11400, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_delta_terrace")
			?.unlocked,
		true,
	);

	tracker.step(makeTelemetry(-314.0, 77.9, 93.0), 11600, cbs);
	assert.equal(
		tracker.snapshot().achievements.find((a) => a.id === "mars_kodiak_summit")
			?.unlocked,
		true,
	);

	// 10e. 250m Planetary Odometer (simulate continuous 5m steps)
	tracker.resetRunState();
	for (let s = 0; s <= 52; s += 1) {
		tracker.step(makeTelemetry(s * 5.0, 0.722, 0), 12000 + s * 40, cbs);
	}
	assert.equal(tracker.snapshot().unlockedCount, 8);

	// Verify open-robot ("perseverance") achievement attribution survives storage reload!
	const reloaded = new LevelInteractionTracker(memStore);
	reloaded.setContext("mars_jezero", "v2");
	assert.equal(reloaded.snapshot().unlockedCount, 8);
	assert.equal(
		reloaded.snapshot().achievements.find((a) => a.id === "mars_kodiak_summit")
			?.unlockedByModel,
		"perseverance",
	);
}

function testSimulatorHudWorkspaceContracts(): void {
	const store = new Map<string, string>();
	const memStorage = {
		getItem: (key: string) => store.get(key),
		setItem: (key: string, value: string) => {
			store.set(key, value);
		},
		removeItem: (key: string) => {
			store.delete(key);
		},
	};

	const hud = createSimulatorHudWorkspace(memStorage);
	const initial = hud.snapshot();
	assert.equal(initial.hudVisible, true);
	assert.equal(initial.showLabels, false);
	assert.equal(initial.labelMode, "icons");
	assert.equal(initial.activePresetId, "default");
	assert.deepEqual(initial.openPanels, {
		drive: true,
		poses: true,
		vision: false,
		telemetry: false,
		sandbox: false,
		comms: true,
	});

	// If user closes Comms manually, incoming message activity re-opens it automatically
	hud.setPanelOpen("comms", false);
	hud.notifyActivity("comms", 0);
	assert.equal(hud.isPanelOpen("comms"), false);
	hud.notifyActivity("comms", 1);
	assert.equal(hud.isPanelOpen("comms"), true);

	// Low default music volume + active world ambiance & SFX defaults
	assert.equal(DEFAULT_MUSIC_VOLUME, 0.16);
	assert.ok(DEFAULT_MUSIC_VOLUME <= 0.25);
	assert.equal(DEFAULT_AMBIENCE_VOLUME, 0.45);
	assert.equal(DEFAULT_SFX_VOLUME, 0.8);
	// All catalog SFX (UI clicks & world prop cues) must stay subtle & bounded
	for (const [sfxId, def] of Object.entries(WORLD_SFX_CATALOG)) {
		assert.ok(def.volume <= 0.16, `SFX ${sfxId} too loud (${def.volume})`);
		assert.ok(
			def.maxDurationS && def.maxDurationS <= 0.6,
			`SFX ${sfxId} missing bounded maxDurationS`,
		);
		assert.notEqual(
			def.src,
			"/audio/sfx/interface-back.mp3",
			`SFX ${sfxId} must not use 1.36s loud interface-back.mp3`,
		);
	}
	const audioEngine = new WorldAudioEngine();
	audioEngine.unlock();
	assert.equal(
		audioEngine.getState().unlocked,
		true,
		"unlock() must mark audio unlocked immediately inside user gesture",
	);
	audioEngine.dispose();

	for (const lvl of SIMULATOR_LEVELS) {
		assert.ok(
			lvl.audio?.ambientProfile,
			`Level ${lvl.id} missing procedural ambientProfile`,
		);
		assert.ok(
			lvl.audio?.surfaceAcoustic,
			`Level ${lvl.id} missing footstep surfaceAcoustic`,
		);
	}

	// Presets & label preference persist cleanly
	hud.applyPreset("inspector");
	assert.equal(hud.isPanelOpen("vision"), true);
	assert.equal(hud.isPanelOpen("telemetry"), true);
	assert.equal(hud.isPanelOpen("sandbox"), true);
	hud.toggleShowLabels();
	assert.equal(hud.snapshot().showLabels, true);

	const reloaded = createSimulatorHudWorkspace(memStorage);
	assert.equal(reloaded.snapshot().showLabels, true);
	assert.equal(reloaded.snapshot().activePresetId, "inspector");

	// Hamburger menu links & distinct expression/pose icons
	assert.equal(SIMULATOR_DOCS_URL, "https://ainek.io/");
	assert.equal(
		SIMULATOR_GITHUB_ENGINE_URL,
		"https://github.com/Greg-Aster/ainekio-engine",
	);
	assert.equal(
		SIMULATOR_GITHUB_BOT_URL,
		"https://github.com/Greg-Aster/Ainekio-bot",
	);
	const faceIcons = new Set(
		V2_FACE_EXPRESSIONS.map((expr) => faceIconForExpression(expr)),
	);
	assert.equal(
		faceIcons.size,
		V2_FACE_EXPRESSIONS.length,
		"Every V2 face expression should have a dedicated visor SVG icon",
	);
	assert.equal(poseIconForMotion("stand"), "pose-stand");
	assert.equal(poseIconForMotion("wave_fr"), "pose-wave");
}

function testGamepadPs4AndStandardMapping(): void {
	const makeButtons = (
		pressedIndices: readonly number[],
		analogValues: Readonly<Record<number, number>> = {},
	) =>
		Array.from({ length: 17 }, (_, idx) => ({
			pressed: pressedIndices.includes(idx),
			value: analogValues[idx] ?? (pressedIndices.includes(idx) ? 1 : 0),
		}));

	// 1. Standard W3C DualShock 4 (Chrome / Safari / Edge on laptop over USB or Bluetooth)
	const ds4Standard: GamepadLike = {
		index: 0,
		id: "Sony Interactive Entertainment Wireless Controller (STANDARD GAMEPAD Vendor: 054c Product: 09cc)",
		connected: true,
		mapping: "standard",
		axes: [0.05, -1.0, 0.8, 0.0], // tiny drift on LX (< deadzone), full forward LY, right stick yaw RX
		buttons: makeButtons([0, 7], { 7: 0.5 }), // Cross (Stand) + half R2 throttle
	};
	const prof = detectGamepadProfile(ds4Standard);
	assert.equal(prof.brand, "ps4");
	assert.equal(prof.shortLabel, "PS4");
	assert.equal(prof.displayName, "PS4 DualShock 4");

	const poller = new GamepadPoller();
	const f1 = poller.poll([ds4Standard]);
	assert.ok(f1);
	assert.ok(Math.abs(f1.leftX) < 0.08);
	assert.ok(f1.leftY < -0.98);
	assert.ok(f1.rightX > 0.7);
	assert.equal(f1.r2, 0.5);
	assert.deepEqual(f1.justPressed, ["south"]);

	// Holding Cross on next frame does NOT re-fire rising-edge justPressed
	const f2 = poller.poll([ds4Standard]);
	assert.ok(f2);
	assert.deepEqual(f2.justPressed, []);

	// 2. Raw Linux / Firefox DualShock 4 HID (mapping === "", axes[2]/axes[5] resting at -1 triggers, axes[3]/axes[4] = Right Stick!)
	const ds4RawHid: GamepadLike = {
		index: 1,
		id: "054c-09cc-Sony Interactive Entertainment Wireless Controller",
		connected: true,
		mapping: "",
		axes: [0.0, 0.0, -1.0, 0.0, 0.0, -1.0, 0.0, -1.0], // Resting triggers (-1) must NOT spin camera; hatY=-1 = D-Pad Up!
		buttons: makeButtons([]),
	};
	const fRaw = poller.poll([null, ds4RawHid]);
	assert.ok(fRaw);
	assert.equal(fRaw.profile.brand, "ps4");
	assert.equal(fRaw.rightX, 0);
	assert.equal(fRaw.rightY, 0);
	assert.equal(fRaw.l2, 0);
	assert.equal(fRaw.r2, 0);
	assert.deepEqual(fRaw.justPressed, ["dpadUp"]);

	// 3. Speed modulation with L2 precision brake & R2 sprint boost
	assert.equal(computeGamepadWalkSpeed(100, 0, 0, false), 100);
	assert.ok(computeGamepadWalkSpeed(100, 1.0, 0, false) <= 55);
	assert.ok(computeGamepadWalkSpeed(100, 0, 1.0, false) >= 170);
	assert.equal(computeGamepadWalkSpeed(100, 0, 1.0, true), 100);
}

function testFollowCameraCenteringAndRobotTailoring(): void {
	const v1Pose = computeFollowCameraPose({
		modelId: "v1",
		robotPos: [0, FOLLOW_CAMERA_SPECS.v1.nominalRootHeight, 0],
		forwardDir: [0, 0, 1],
		aspect: 1.6,
	});
	const v2Pose = computeFollowCameraPose({
		modelId: "v2",
		robotPos: [0, FOLLOW_CAMERA_SPECS.v2.nominalRootHeight, 0],
		forwardDir: [0, 0, 1],
		aspect: 1.6,
	});
	const v3Pose = computeFollowCameraPose({
		modelId: "v3",
		robotPos: [0, FOLLOW_CAMERA_SPECS.v3.nominalRootHeight, 0],
		forwardDir: [0, 0, 1],
		aspect: 1.6,
	});

	// Zero lateral offset: camera & lookTarget must lie strictly on the robot's forward axis (X = 0)
	assert.ok(Math.abs(v1Pose.position[0]) < 1e-9);
	assert.ok(Math.abs(v1Pose.lookTarget[0]) < 1e-9);
	assert.ok(Math.abs(v2Pose.position[0]) < 1e-9);
	assert.ok(Math.abs(v2Pose.lookTarget[0]) < 1e-9);
	assert.ok(Math.abs(v3Pose.position[0]) < 1e-9);
	assert.ok(Math.abs(v3Pose.lookTarget[0]) < 1e-9);

	// Tailored per-robot scale: v1 < v2 < v3 in chase height and distance
	assert.ok(v1Pose.position[1] < v2Pose.position[1]);
	assert.ok(v2Pose.position[1] < v3Pose.position[1]);
	assert.ok(Math.abs(v1Pose.position[2]) < Math.abs(v2Pose.position[2]));
	assert.ok(Math.abs(v2Pose.position[2]) < Math.abs(v3Pose.position[2]));

	// Portrait aspect pulls back slightly and shifts lookTarget down so robot sits above mobile dock
	assert.ok(
		defaultFollowDistanceForModel("v2", 0.46) >
			defaultFollowDistanceForModel("v2", 1.6),
	);
	const v2Portrait = computeFollowCameraPose({
		modelId: "v2",
		robotPos: [0, FOLLOW_CAMERA_SPECS.v2.nominalRootHeight, 0],
		forwardDir: [0, 0, 1],
		aspect: 0.46,
	});
	assert.equal(v2Portrait.position[0], 0);
	assert.ok(v2Portrait.lookTarget[1] < v2Pose.lookTarget[1]);
}

function testOpenRobotsCatalogAndBudgets(): void {
	assert.equal(ROBOT_MODEL_CATALOG.length, 16);
	for (const robot of ROBOT_MODEL_CATALOG) {
		assert.ok(robot.ready, `${robot.id} must be ready`);
		assert.ok(
			robot.id.length <= 16,
			`${robot.id} must fit @ainekio/engine 16-char multiplayer identifier limit`,
		);
		assert.ok(
			robot.jointCount <= 24,
			`${robot.id} jointCount (${robot.jointCount}) must fit @ainekio/engine MAX_JOINT_COUNT=24`,
		);
		const spec = FOLLOW_CAMERA_SPECS[robot.id];
		assert.ok(spec, `Missing FOLLOW_CAMERA_SPECS for ${robot.id}`);
		const pose = computeFollowCameraPose({
			modelId: robot.id,
			robotPos: [0, spec.nominalRootHeight, 0],
			forwardDir: [0, 0, 1],
			aspect: 1.6,
		});
		assert.ok(Math.abs(pose.position[0]) < 1e-9);

		if (robot.isOpenRobot) {
			const glbPath = path.join(APP_ROOT, "public", robot.glbUrl);
			const xmlPath = path.join(
				APP_ROOT,
				"public",
				"sim",
				"robots",
				`${robot.id}.xml`,
			);
			const cfgPath = path.join(
				APP_ROOT,
				"public",
				"sim",
				"robots",
				`${robot.id}.json`,
			);
			assert.ok(fs.existsSync(glbPath), `Missing GLB ${glbPath}`);
			assert.ok(fs.existsSync(xmlPath), `Missing XML ${xmlPath}`);
			assert.ok(fs.existsSync(cfgPath), `Missing JSON ${cfgPath}`);

			const glbBytes = fs.statSync(glbPath).size;
			assert.ok(
				glbBytes <= 3_000_000,
				`${robot.id}.glb exceeds 3.0 MB lazy-load budget (${glbBytes} bytes)`,
			);

			const glbBuf = fs.readFileSync(glbPath);
			const jsonLen = glbBuf.readUInt32LE(12);
			const gltf = JSON.parse(
				glbBuf.subarray(20, 20 + jsonLen).toString("utf-8"),
			) as {
				nodes?: Array<{ name?: string; extras?: { rigSpecJson?: string } }>;
			};
			const rootNode = (gltf.nodes ?? []).find((n) => n.name === "RobotRoot");
			assert.ok(
				rootNode?.extras?.rigSpecJson,
				`${robot.id}.glb missing rigSpecJson`,
			);
			const rigSpec = JSON.parse(rootNode.extras.rigSpecJson) as {
				tankTracks?: {
					leftJoint?: number;
					rightJoint?: number;
					left?: unknown[];
					right?: unknown[];
				};
			};
			if (robot.id === "mini_tank") {
				assert.equal(rigSpec.tankTracks?.leftJoint, 2);
				assert.equal(rigSpec.tankTracks?.rightJoint, 3);
				assert.equal(rigSpec.tankTracks?.left?.length, 22);
				assert.equal(rigSpec.tankTracks?.right?.length, 22);
			}

			const xmlText = fs.readFileSync(xmlPath, "utf-8");
			const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf-8")) as {
				archetype: string;
				triangles: number;
				jointNames: string[];
				controller: Record<string, unknown>;
			};
			assert.equal(cfg.jointNames.length, robot.jointCount);
			assert.ok(
				cfg.triangles <= 170_000,
				`${robot.id} triangles (${cfg.triangles}) > 170k`,
			);
			if (robot.id === "soccer_omni") {
				assert.ok(
					xmlText.includes('name="rj_2_19"'),
					"soccer_omni.xml must include 3x20 passive rim roller hinges",
				);
				assert.ok(
					!xmlText.includes('name="foot_0"'),
					"soccer_omni.xml must ride on real passive rollers, not torso skids",
				);
				assert.equal(
					(cfg.controller.wheelKinematics as unknown[] | undefined)?.length,
					3,
				);
			}
			if (cfg.archetype !== "rotorcraft") {
				assert.equal(
					cfg.controller.driveForceN,
					undefined,
					`${robot.id} must not use artificial driveForceN`,
				);
				assert.equal(
					cfg.controller.stabilizerKp,
					undefined,
					`${robot.id} must not use artificial stabilizerKp`,
				);
			}
		}
	}

	// Verify true-to-size scale hierarchy from 27g Crazyflie 2 up to 7.4t Mecha George
	assert.ok(
		FOLLOW_CAMERA_SPECS.crazyflie2.defaultDistance <
			FOLLOW_CAMERA_SPECS.v2.defaultDistance,
	);
	assert.ok(
		FOLLOW_CAMERA_SPECS.perseverance.defaultDistance >
			FOLLOW_CAMERA_SPECS.mini_tank.defaultDistance,
	);
	assert.ok(
		FOLLOW_CAMERA_SPECS.mecha_george.defaultDistance >
			FOLLOW_CAMERA_SPECS.perseverance.defaultDistance,
	);
}

function testFollowCameraLooksUpAndPitchLimits(): void {
	const base = {
		modelId: "perseverance" as const,
		robotPos: [0, 0.72, 0] as const,
		forwardDir: [0, 0, 1] as const,
	};
	const level = computeFollowCameraPose({ ...base, pitchOffsetRad: 0 });
	const up = computeFollowCameraPose({
		...base,
		pitchOffsetRad: FOLLOW_PITCH_MIN_RAD,
	});
	const beyond = computeFollowCameraPose({ ...base, pitchOffsetRad: -9 });
	assert.ok(FOLLOW_PITCH_MIN_RAD < -1.0, "follow camera must allow looking up");
	assert.ok(up.lookTarget[1] > level.lookTarget[1] + 1.0);
	assert.ok(up.position[1] <= level.position[1]);
	assert.deepEqual(beyond, up, "pitch below the limit must clamp");
}

function testWorldTransitPortalsAndWaypoints(): void {
	const allIds = SIMULATOR_LEVELS.map((l) => l.id);
	assert.equal(allIds.length, 10);

	const portalsByLevel = new Map<
		SimulatorLevelId,
		readonly LevelPortalSpec[]
	>();
	for (const id of allIds) {
		const lvl = getSimulatorLevel(id);
		assert.ok(lvl.lazyBundleUrl);
		const bundlePath = path.join(APP_ROOT, "public", lvl.lazyBundleUrl);
		const parsed = JSON.parse(fs.readFileSync(bundlePath, "utf8")) as {
			readonly primitives: Array<{
				readonly id: string;
				readonly pos: readonly [number, number, number];
			}>;
			readonly colliders: Array<{
				readonly id: string;
				readonly posMj: readonly [number, number, number];
			}>;
			readonly portals?: readonly LevelPortalSpec[];
		};
		assert.ok(parsed.portals, `${id} must export in-world portals`);
		portalsByLevel.set(id, parsed.portals);

		const primIds = new Set(parsed.primitives.map((p) => p.id));
		const colIds = new Set(parsed.colliders.map((c) => c.id));

		if (id === "v2_lab") {
			// Robotics Lab houses the enclosed World Transit Room with all 9 world doorways
			assert.equal(
				parsed.portals.length,
				9,
				"v2_lab World Transit Room must export 9 labeled portals to all enrichment worlds",
			);
			const expectedTargets = allIds.filter((other) => other !== id).sort();
			const actualTargets = parsed.portals
				.map((p) => p.targetLevelId)
				.slice()
				.sort();
			assert.deepEqual(actualTargets, expectedTargets);

			const hubSign = parsed.primitives.find(
				(p) => p.id === "portal_hub_sign_v2_lab",
			);
			assert.ok(hubSign, "v2_lab missing World Transit Room entrance sign");
			assert.ok(hubSign.pos[2] <= -3.0);
			assert.ok(
				primIds.has("portal_hub_sign_v2_lab_back"),
				"v2_lab World Transit Room must include interior EXIT TO ROBOTICS LAB sign",
			);
			assert.equal(
				findTriggeredLevelPortal(0, 0.066, -5.65, parsed.portals),
				undefined,
				"Transit Room arrival [0, 0, -5.65] must not overlap any doorway trigger",
			);
		} else {
			// Scenic worlds have ONLY ONE subtle, deeply integrated return portal to the World Transit Room
			assert.equal(
				parsed.portals.length,
				1,
				`${id} must export a single unobtrusive Transit Portal (got ${parsed.portals.length})`,
			);
			const returnPortal = parsed.portals[0];
			assert.ok(returnPortal);
			assert.equal(returnPortal.targetLevelId, "v2_lab");
			assert.deepEqual(returnPortal.arrivalPosThree, [0, 0, -5.65]);
			assert.ok(
				Math.abs((returnPortal.arrivalYawRad ?? 0) - Math.PI) < 1e-3,
				`${id} return portal must orient robot facing South into the World Transit Room`,
			);
			assert.ok(
				!primIds.has(`portal_hub_sign_${id}`),
				`${id} must not clutter scenic vista with an extra hub gateway billboard`,
			);
			assert.ok(
				!primIds.has(`portal_side_wall_${id}_w`),
				`${id} must not use generic rectangular side walls`,
			);
		}

		// Verify each level owns its bespoke thematic portal landmark
		const bespokeLandmarkByLevel: Record<SimulatorLevelId, string> = {
			v2_lab: "portal_side_wall_v2_lab_w",
			solitude: "portal_sol_arch_stone_v2_lab_2",
			graveyard: "portal_crypt_gable_roof",
			yggdrasil: "portal_ygg_moss_island",
			mars_jezero: "portal_mars_lander_deck",
			observatory: "portal_obs_rotunda_plaza",
			miranda: "portal_mir_carousel_deck",
			"sci-fi-room": "portal_scifi_stargate_v2_lab",
			canyon_sunset: "portal_cyn_rockspan_v2_lab_2",
			ruined_city: "portal_ruins_culvert_v2_lab",
		};
		assert.ok(
			primIds.has(bespokeLandmarkByLevel[id]),
			`${id} missing bespoke portal landmark ${bespokeLandmarkByLevel[id]}`,
		);
		if (id === "graveyard") {
			assert.ok(
				primIds.has("portal_grave_pit_mouth_v2_lab") &&
					primIds.has("portal_grave_coffin_lid_v2_lab"),
				"graveyard single portal must feature a sunken open tomb & askew coffin lid",
			);
		}

		// Verify each doorway has overhead sign, chin-camera eye-level sign, shimmer curtain, and solid jambs
		for (const portal of parsed.portals) {
			assert.ok(
				portal.posThree[2] <= -3.3,
				`${id}->${portal.targetLevelId} portal must sit safely behind spawn (z=${portal.posThree[2]})`,
			);
			assert.equal(
				findTriggeredLevelPortal(0, 0.066, 0, [portal]),
				undefined,
				`${id}->${portal.targetLevelId} must never overlap spawn (0,0,0)`,
			);
			assert.ok(
				primIds.has(`portal_door_sign_${id}__${portal.targetLevelId}`),
				`Missing overhead doorway sign for ${id}->${portal.targetLevelId}`,
			);
			assert.ok(
				primIds.has(`portal_eye_sign_${id}__${portal.targetLevelId}`),
				`Missing robot eye-level sign for ${id}->${portal.targetLevelId}`,
			);
			assert.ok(
				primIds.has(`portal_shimmer_${id}_${portal.targetLevelId}`),
				`Missing portal shimmer curtain for ${id}->${portal.targetLevelId}`,
			);
			assert.ok(
				colIds.has(`portal_jamb_${id}_${portal.targetLevelId}_l`) &&
					colIds.has(`portal_jamb_${id}_${portal.targetLevelId}_r`),
				`Missing solid doorway jamb colliders for ${id}->${portal.targetLevelId}`,
			);
		}
	}

	// Verify runtime doorway trigger, SFX, banner, and anti-loop cooldown in LevelInteractionTracker
	const labPortals = portalsByLevel.get("v2_lab") ?? [];
	const marsPortal = labPortals.find((p) => p.targetLevelId === "mars_jezero");
	assert.ok(marsPortal);

	const tracker = new LevelInteractionTracker(null);
	tracker.setContext("v2_lab", "v2", labPortals);

	const entered: SimulatorLevelId[] = [];
	const playedSfx: string[] = [];
	const makeTel = (
		tx: number,
		ty: number,
		tz: number,
	): RobotTelemetryState => ({
		simTimeS: 1,
		stepMs: 20,
		armed: true,
		enabledMask: 0xfff,
		stalledMask: 0,
		pinnedJoints: [],
		rootPosMj: [tz, tx, ty],
		rootQuatMjWxyz: [1, 0, 0, 0],
		jointsDeg: new Array(12).fill(0),
		commandedDeg: new Array(12).fill(0),
		measuredDeg: new Array(12).fill(0),
		footContacts: [true, true, true, true],
		imu: {
			rollDeg: 0,
			pitchDeg: 0,
			yawDeg: 0,
			accel: [0, 0, 9.81],
			gyro: [0, 0, 0],
		},
		face: { name: "default", token: "0", talking: false, listening: false },
		camera: { enabled: true, fps: 5, res: "VGA", snapshotRes: "960P" },
		batteryVoltage: 8.15,
		recording: { active: false, label: "", steps: 0 },
		neural: {
			engine: "neural",
			gaitModelId: "gait",
			poseModelId: "pose",
			activeRole: "gait",
			lastInferMs: 0,
			hostSamplesSent: 0,
			hostNakCount: 0,
		},
	});
	const cbs = {
		onShortCircuitHazard: () => {},
		onPlaySfx: (sfx: string) => playedSfx.push(sfx),
		onEnterPortal: (p: LevelPortalSpec) => entered.push(p.targetLevelId),
	};

	// Standing at spawn (0, 0.066, 0) triggers nothing
	tracker.step(makeTel(0, 0.066, 0), 1000, cbs);
	assert.deepEqual(entered, []);

	// Walking through the Mars doorway triggers transit once + plays portal-activate SFX
	const [px, , pz] = marsPortal.posThree;
	tracker.step(makeTel(px, 0.066, pz), 3500, cbs);
	assert.deepEqual(entered, ["mars_jezero"]);
	assert.ok(playedSfx.includes("portal-activate"));
	assert.ok(tracker.snapshot().activeBanner?.title.includes("Mars"));

	// Remaining inside or stepping during 2.4s cooldown does not double-fire
	tracker.step(makeTel(px, 0.066, pz), 3600, cbs);
	assert.equal(entered.length, 1);

	// After arriving on Mars at (0, 0.066, 0) and walking back through Mars's Robotics Lab doorway after cooldown, returns home!
	const marsPortals = portalsByLevel.get("mars_jezero") ?? [];
	const homePortal = marsPortals.find((p) => p.targetLevelId === "v2_lab");
	assert.ok(homePortal);
	tracker.setContext("mars_jezero", "v2", marsPortals);
	tracker.step(makeTel(0, 0.066, 0), 6200, cbs);
	tracker.step(
		makeTel(homePortal.posThree[0], 0.066, homePortal.posThree[2]),
		6500,
		cbs,
	);
	assert.deepEqual(entered, ["mars_jezero", "v2_lab"]);
}

function testRobotAudioMonitorBypassAndVoiceEndpoint(): void {
	assert.equal(
		isVirtualMonitorAudioLabel("Monitor of Built-in Audio Analog Stereo"),
		true,
	);
	assert.equal(
		isVirtualMonitorAudioLabel("alsa_output.pci-0000_00_1f.3.monitor"),
		true,
	);
	assert.equal(
		isVirtualMonitorAudioLabel("Handy Recorder stereo mix Analog Stereo"),
		false,
	);
	assert.equal(isVirtualMonitorAudioLabel("Default"), false);

	// 80-3000 Hz voice band rejects high-frequency >4 kHz hiss while scoring speech energy
	const bins = new Uint8Array(1024);
	for (let i = 300; i < 1024; i += 1) {
		bins[i] = 200; // >7 kHz at 48 kHz sampleRate / 2048 FFT
	}
	assert.equal(computeVoiceBandVolumeFromBins(bins, 48000, 2048), 0);
	for (let i = 10; i <= 60; i += 1) {
		bins[i] = 120; // ~234 Hz - 1406 Hz speech fundamentals & formants
	}
	assert.ok(computeVoiceBandVolumeFromBins(bins, 48000, 2048) >= 12);

	// Single transient click (<3 frames) does not arm post-speech silence auto-close
	const clickTracker = new VoiceEndpointTracker({
		silenceMs: 1400,
		noSpeechTimeoutMs: 8000,
	});
	assert.equal(clickTracker.step(20, 40, 0.2), null);
	assert.equal(clickTracker.speechDetected, false);
	assert.equal(clickTracker.step(1600, 0, 0.001), null);
	assert.equal(clickTracker.step(8020, 0, 0.001), "no_speech");

	// Sustained voice (>=3 frames / 60 ms) followed by 1.4 s pause auto-sends utterance
	const speechTracker = new VoiceEndpointTracker({
		silenceMs: 1400,
		noSpeechTimeoutMs: 8000,
	});
	assert.equal(speechTracker.step(20, 35, 0.08), null);
	assert.equal(speechTracker.step(40, 35, 0.08), null);
	assert.equal(speechTracker.step(60, 35, 0.08), null);
	assert.equal(speechTracker.speechDetected, true);
	assert.equal(speechTracker.step(1400, 0, 0.001), null);
	assert.equal(speechTracker.step(1460, 0, 0.001), "speech_complete");
}

function testCommsRouterAndStandaloneFreestyleContracts(): void {
	// 1. Inline space-prefix morphing into Target Pill
	assert.deepEqual(morphCommsInputPrefix("@fs make biscuits"), {
		target: "freestyle",
		remaining: "make biscuits",
	});
	assert.deepEqual(morphCommsInputPrefix("/fs "), {
		target: "freestyle",
		remaining: "",
	});
	assert.deepEqual(morphCommsInputPrefix("@body crouch"), {
		target: "body",
		remaining: "crouch",
	});
	assert.deepEqual(morphCommsInputPrefix("@ai hello there"), {
		target: "ainekio",
		remaining: "hello there",
	});
	assert.deepEqual(morphCommsInputPrefix("/r gg everyone"), {
		target: "room",
		remaining: "gg everyone",
	});
	assert.equal(morphCommsInputPrefix("@fs"), null);
	assert.equal(morphCommsInputPrefix("do a happy dance"), null);

	// 2. Submit-time prefix parsing
	assert.deepEqual(parseCommsSubmitTarget("/fs face happy; bow"), {
		target: "freestyle",
		text: "face happy; bow",
	});
	assert.deepEqual(parseCommsSubmitTarget("@body stop"), {
		target: "body",
		text: "stop",
	});
	assert.deepEqual(parseCommsSubmitTarget("just plain text"), {
		target: null,
		text: "just plain text",
	});

	// 3. Raw freestyle-dsl-v1 auto-detection (<2 ms PoseManifold fast-path vs NL :8794)
	assert.equal(
		detectRawFreestyleDsl("dsl: face happy; knead amp=18 n=2"),
		"face happy; knead amp=18 n=2",
	);
	assert.equal(
		detectRawFreestyleDsl("face happy; knead amp=18 n=2"),
		"face happy; knead amp=18 n=2",
	);
	assert.equal(detectRawFreestyleDsl("bow spd=75"), "bow spd=75");
	assert.equal(detectRawFreestyleDsl("bow"), "bow");
	assert.equal(detectRawFreestyleDsl("face excited"), "face excited");
	assert.equal(
		detectRawFreestyleDsl("do a playful bow then wag happily"),
		null,
	);
	assert.equal(
		detectRawFreestyleDsl("stretch out and greet the visitor"),
		null,
	);

	// 4. Target availability & zero-peer smart auto-default routing
	assert.deepEqual(
		computeAvailableCommsTargets({ bcConnected: false, mpConnected: false }),
		["body"],
	);
	assert.deepEqual(
		computeAvailableCommsTargets({ bcConnected: true, mpConnected: true }),
		["freestyle", "body", "ainekio", "room"],
	);

	// Offline WASM with 0 peers (even if hosting an empty room) -> @body (never @room)
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: false,
			robotModel: "v2",
			aiConnected: false,
			aiFenced: false,
			mpConnected: true,
			remotePeerCount: 0,
			roomMuted: false,
		}),
		"body",
	);
	// Standalone Body Control V2 (MetaHuman offline, 0 peers) -> @freestyle
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: true,
			robotModel: "v2",
			aiConnected: false,
			aiFenced: false,
			mpConnected: true,
			remotePeerCount: 0,
			roomMuted: false,
		}),
		"freestyle",
	);
	// Body Control + MetaHuman online & unfenced -> @ainekio
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: true,
			robotModel: "v2",
			aiConnected: true,
			aiFenced: false,
			mpConnected: true,
			remotePeerCount: 0,
			roomMuted: false,
		}),
		"ainekio",
	);
	// Engaging Solo / Mute AI fence switches default from @ainekio -> @freestyle
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: true,
			robotModel: "v2",
			aiConnected: true,
			aiFenced: true,
			mpConnected: true,
			remotePeerCount: 0,
			roomMuted: false,
		}),
		"freestyle",
	);
	// Remote peer joins room -> auto-switches to @room unless roomMuted is active
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: true,
			robotModel: "v2",
			aiConnected: false,
			aiFenced: false,
			mpConnected: true,
			remotePeerCount: 2,
			roomMuted: false,
		}),
		"room",
	);
	assert.equal(
		resolveAutoCommsTarget({
			bcConnected: true,
			robotModel: "v2",
			aiConnected: false,
			aiFenced: false,
			mpConnected: true,
			remotePeerCount: 2,
			roomMuted: true,
		}),
		"freestyle",
	);
}

testCoordinateTransforms();
testCommsRouterAndStandaloneFreestyleContracts();
testRobotAudioMonitorBypassAndVoiceEndpoint();
testWorldTransitPortalsAndWaypoints();
testFollowCameraLooksUpAndPitchLimits();
testOrbitCameraLookUpAndContinuity();
testFollowCameraCenteringAndRobotTailoring();
testOpenRobotsCatalogAndBudgets();
testProtocolBinaryCodecs();
testCameraResolutions();
testDetachedLevelsAndAssets();
testNeuralPoliciesAndManifoldParity();
testMultiplayerSessionAndGameCompat();
testBodyControlLaunchAndPairingContracts();
testVersionedAssetUrls();
testLevelInteractionsAndAchievements();
testSimulatorHudWorkspaceContracts();
testGamepadPs4AndStandardMapping();
console.log(
	"All simulator.ainek.io contract, asset, multiplayer, Body Control launch/pairing, Neural Gait, Neural Pose, and PoseManifold parity checks passed.",
);
