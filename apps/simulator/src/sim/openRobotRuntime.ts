/**
 * Universal 500 Hz MuJoCo Physics & Locomotion Controller Runtime for the 13
 * Open-Source / Public-Domain / CC0 Production Robots in simulator.ainek.io:
 *
 *   - "omni-3wheel"  : Rhoban Soccer Omni (120-deg 3-wheel holonomic + kicker)
 *   - "wheeled-diff" : ROBOTIS TurtleBot3 Burger (diff-drive + 360 LiDAR)
 *   - "tracked-tank" : Tracked UGV Tank (6-roadwheel skid-steer + turret/gun)
 *   - "rover-6x6"    : NASA Perseverance (double-Ackermann + spot-turn + mast/arm)
 *   - "rotorcraft"   : NASA Ingenuity & Crazyflie 2.1 (6-DOF SE(3) flight controller)
 *   - "quadruped"    : Google Barkour vB & Solo-12 (12-DOF diagonal trot CPG)
 *   - "biped"        : ToddlerBot, Berkeley Humanoid, ROBOTIS OP3, Mecha George & Leela
 */

import type { NeuralMotionCatalogItem, RobotModelId } from "./contracts.js";

const DEG2RAD = Math.PI / 180;
const RAD2DEG = 180 / Math.PI;

export type OpenRobotArchetype =
	| "omni-3wheel"
	| "wheeled-diff"
	| "tracked-tank"
	| "rover-6x6"
	| "rotorcraft"
	| "quadruped"
	| "biped";

export type OpenRobotPhysicsConfig = {
	readonly schemaVersion: number;
	readonly id: RobotModelId;
	readonly archetype: OpenRobotArchetype;
	readonly physicsHz: number;
	readonly controlHz: number;
	readonly standingRootHeightM: number;
	readonly massKg: number;
	readonly dimensionsM: readonly [number, number, number];
	readonly triangles: number;
	readonly jointNames: readonly string[];
	readonly jointKinds: readonly ("hinge" | "slide")[];
	readonly actuatorModes: readonly ("position" | "velocity")[];
	readonly referenceJointDeg: readonly number[];
	readonly qadr: readonly number[];
	readonly vadr: readonly number[];
	readonly initQpos: readonly number[];
	readonly torsoBodyId: number;
	readonly floorGeomId: number;
	readonly footGeomIds: readonly number[];
	readonly quatSensorAdr: number;
	readonly gyroSensorAdr: number;
	readonly accelSensorAdr: number;
	readonly controller: Record<string, unknown>;
	readonly postures: Readonly<Record<string, Readonly<Record<string, number>>>>;
	readonly availableClips: readonly string[];
};

type MjModelLike = {
	nq: number;
	nv: number;
	nu: number;
	ngeom: number;
};

type MjDataLike = {
	time: number;
	ncon: number;
	qpos: Float64Array;
	qvel: Float64Array;
	ctrl: Float64Array;
	xfrc_applied: Float64Array;
	sensordata: Float64Array;
	contact: {
		size(): number;
		get(
			index: number,
		): { geom1: number; geom2: number; delete(): void } | undefined;
	};
};

function clamp(v: number, lo: number, hi: number): number {
	return Math.max(lo, Math.min(hi, v));
}

export function wrapDeg180(deg: number): number {
	const m = (((deg + 180) % 360) + 360) % 360;
	return m - 180;
}

function rotateBodyVecToWorld(
	qw: number,
	qx: number,
	qy: number,
	qz: number,
	bx: number,
	by: number,
	bz: number,
): [number, number, number] {
	// v' = v + 2 * w * (q_vec x v) + 2 * (q_vec x (q_vec x v))
	const tx = 2 * (qy * bz - qz * by);
	const ty = 2 * (qz * bx - qx * bz);
	const tz = 2 * (qx * by - qy * bx);
	return [
		bx + qw * tx + (qy * tz - qz * ty),
		by + qw * ty + (qz * tx - qx * tz),
		bz + qw * tz + (qx * ty - qy * tx),
	];
}

function rotateWorldVecToBody(
	qw: number,
	qx: number,
	qy: number,
	qz: number,
	wx: number,
	wy: number,
	wz: number,
): [number, number, number] {
	return rotateBodyVecToWorld(qw, -qx, -qy, -qz, wx, wy, wz);
}

function eulerRpyFromQuatWxyz(
	w: number,
	x: number,
	y: number,
	z: number,
): { readonly roll: number; readonly pitch: number; readonly yaw: number } {
	const roll = Math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y));
	const pitch = Math.asin(clamp(2 * (w * y - z * x), -1, 1));
	const yaw = Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z));
	return { roll, pitch, yaw };
}

export class OpenRobotInstance {
	readonly config: OpenRobotPhysicsConfig;
	armed = true;
	activeRole: "idle" | "gait" | "pose" | "native" = "idle";
	activeMotionId: string | undefined = undefined;
	motionStartedSimS = 0;

	// Normalized walk command: [fwd (-1..1), lat (-1..1), turn (-1..1), speedScale (0.2..2.0)]
	walkCmd: [number, number, number, number] = [0, 0, 0, 1];
	walkVertical = 0;
	baseFloorZ = 0;
	activeTwist: [number, number, number] = [0, 0, 0];

	phaseRad = 0;
	walkRamp = 0;
	flightMode: "flying" | "landed" = "flying";
	targetHoverZ = 0.5;
	commandedDeg: Float64Array;
	goalDeg: Float64Array;

	constructor(config: OpenRobotPhysicsConfig) {
		this.config = config;
		const n = config.jointNames.length;
		this.commandedDeg = new Float64Array(n);
		this.goalDeg = new Float64Array(n);
		for (let i = 0; i < n; i += 1) {
			const r = config.referenceJointDeg[i] ?? 0;
			this.commandedDeg[i] = r;
			this.goalDeg[i] = r;
		}
	}

	buildMotionCatalog(): NeuralMotionCatalogItem[] {
		const labels: Record<string, string> = {
			stand: "Stand / Ready",
			neutral: "Neutral",
			sit: this.config.archetype === "rotorcraft" ? "Land" : "Sit / Crouch",
			lay: this.config.archetype === "rotorcraft" ? "Touchdown" : "Lay Down",
			bow: "Bow",
			stretch: "Stretch",
			wave: "Wave / Action",
			shake: "Spin / Shake",
			dance: "Dance",
		};
		return this.config.availableClips.map((id) => ({
			id,
			label: labels[id] ?? id,
			sourceTitle: `${this.config.id} (${this.config.archetype})`,
		}));
	}

	reset(
		mjData: MjDataLike,
		spawnMj: readonly [number, number, number],
		spawnYawRad = 0,
	): void {
		const cfg = this.config;
		this.armed = true;
		this.activeRole = "idle";
		this.activeMotionId = undefined;
		this.walkCmd = [0, 0, 0, 1];
		this.walkVertical = 0;
		this.activeTwist = [0, 0, 0];
		this.phaseRad = 0;
		this.walkRamp = 0;

		mjData.qvel.fill(0);
		mjData.ctrl.fill(0);
		mjData.xfrc_applied.fill(0);

		for (let i = 0; i < cfg.initQpos.length && i < mjData.qpos.length; i += 1) {
			mjData.qpos[i] = cfg.initQpos[i] ?? 0;
		}
		mjData.qpos[0] = spawnMj[0];
		mjData.qpos[1] = spawnMj[1];
		const baseFloorZ = Math.max(0, spawnMj[2] - 0.066);
		this.baseFloorZ = baseFloorZ;

		if (cfg.archetype === "rotorcraft") {
			const hoverH = Number(cfg.controller.hoverHeightM ?? 0.5);
			this.flightMode = "flying";
			this.targetHoverZ = baseFloorZ + hoverH;
			mjData.qpos[2] = this.targetHoverZ;
		} else {
			this.flightMode = "landed";
			mjData.qpos[2] = baseFloorZ + cfg.standingRootHeightM;
		}
		const halfYaw = spawnYawRad * 0.5;
		mjData.qpos[3] = Math.cos(halfYaw);
		mjData.qpos[4] = 0;
		mjData.qpos[5] = 0;
		mjData.qpos[6] = Math.sin(halfYaw);

		for (let j = 0; j < cfg.jointNames.length; j += 1) {
			const ref = cfg.referenceJointDeg[j] ?? 0;
			this.commandedDeg[j] = ref;
			this.goalDeg[j] = ref;
			if (cfg.actuatorModes[j] === "position") {
				mjData.ctrl[j] =
					cfg.jointKinds[j] === "slide" ? ref * 0.001 : ref * DEG2RAD;
			} else {
				mjData.ctrl[j] = 0;
			}
		}
	}

	startOrUpdateWalk(
		forward: number,
		lateral: number,
		turn: number,
		speed: number,
		simTimeS: number,
		vertical = 0,
	): void {
		const fwd = clamp(forward / 100, -1, 1);
		const lat = clamp(lateral / 100, -1, 1);
		const trn = clamp(turn / 100, -1, 1);
		const spd = clamp(speed / 100, 0.2, 2.0);
		const vert = clamp(vertical / 100, -1, 1);
		this.armed = true;
		this.walkCmd = [fwd, lat, trn, spd];
		this.walkVertical = vert;
		this.activeRole = "gait";
		this.activeMotionId = undefined;

		if (
			this.config.archetype === "rotorcraft" &&
			this.flightMode === "landed" &&
			(vert > 0.05 || (vert >= -0.05 && Math.hypot(fwd, lat, trn) > 0.06))
		) {
			this.flightMode = "flying";
			const hoverH = Number(this.config.controller.hoverHeightM ?? 0.5);
			const minClimbZ =
				this.baseFloorZ +
				(vert > 0.05 ? this.config.standingRootHeightM + 0.08 : hoverH);
			this.targetHoverZ = Math.max(this.targetHoverZ, minClimbZ);
		}
		void simTimeS;
	}

	startMotion(motionName: string, mjData: MjDataLike): void {
		const clean =
			motionName === "wave_fr" || motionName === "wave_fl"
				? "wave"
				: motionName;
		this.armed = true;
		this.walkCmd = [0, 0, 0, 1];
		this.walkVertical = 0;
		this.activeTwist = [0, 0, 0];
		this.walkRamp = 0;
		this.activeRole = "pose";
		this.activeMotionId = clean;
		this.motionStartedSimS = mjData.time;

		const cfg = this.config;
		for (let j = 0; j < cfg.jointNames.length; j += 1) {
			this.goalDeg[j] = cfg.referenceJointDeg[j] ?? 0;
		}
		const preset = cfg.postures[clean];
		if (preset) {
			for (const [k, val] of Object.entries(preset)) {
				const idx = Number(k);
				if (Number.isInteger(idx) && idx >= 0 && idx < this.goalDeg.length) {
					this.goalDeg[idx] = val;
				}
			}
		}

		if (cfg.archetype === "rotorcraft") {
			if (clean === "sit" || clean === "lay") {
				this.flightMode = "landed";
			} else {
				this.flightMode = "flying";
				const hoverH = Number(cfg.controller.hoverHeightM ?? 0.5);
				const curZ = mjData.qpos[2] ?? hoverH;
				this.targetHoverZ = Math.max(curZ, hoverH);
			}
		}
	}

	stopMotion(detach: boolean): void {
		this.walkCmd = [0, 0, 0, 1];
		this.walkVertical = 0;
		this.activeTwist = [0, 0, 0];
		this.walkRamp = 0;
		this.activeRole = "idle";
		this.activeMotionId = undefined;
		if (detach) {
			this.armed = false;
		} else {
			for (let j = 0; j < this.config.jointNames.length; j += 1) {
				this.goalDeg[j] = this.config.referenceJointDeg[j] ?? 0;
			}
		}
	}

	stepSubstep(
		mjModel: MjModelLike,
		mjData: MjDataLike,
		dt: number,
		userWrench: Float64Array | undefined,
		footContacts: readonly [boolean, boolean, boolean, boolean],
		gravityMps2 = 9.80665,
		airDensityKgM3 = 1.225,
	): void {
		void mjModel;
		const cfg = this.config;
		const torsoBase = cfg.torsoBodyId * 6;
		const wrench = [0, 0, 0, 0, 0, 0];

		const qw = mjData.qpos[3] ?? 1;
		const qx = mjData.qpos[4] ?? 0;
		const qy = mjData.qpos[5] ?? 0;
		const qz = mjData.qpos[6] ?? 0;
		const { roll, pitch, yaw } = eulerRpyFromQuatWxyz(qw, qx, qy, qz);
		void yaw;

		const vxW = mjData.qvel[0] ?? 0;
		const vyW = mjData.qvel[1] ?? 0;
		const vzW = mjData.qvel[2] ?? 0;
		const wxB = mjData.qvel[3] ?? 0;
		const wyB = mjData.qvel[4] ?? 0;
		const wzB = mjData.qvel[5] ?? 0;
		const [vbx, vby, vbz] = rotateWorldVecToBody(qw, qx, qy, qz, vxW, vyW, vzW);
		void vbz;

		if (!this.armed) {
			for (let i = 0; i < mjData.ctrl.length; i += 1) {
				mjData.ctrl[i] = 0;
			}
			for (let k = 0; k < 6; k += 1) {
				mjData.xfrc_applied[torsoBase + k] = userWrench?.[k] ?? 0;
			}
			return;
		}

		const [fwd, lat, trn, spd] = this.walkCmd;
		const isWalking = this.activeRole === "gait";
		const elapsedPose = Math.max(0, mjData.time - this.motionStartedSimS);
		const anyFootContact =
			footContacts[0] || footContacts[1] || footContacts[2] || footContacts[3];
		const anyContact = mjData.ncon > 0 || anyFootContact;

		switch (cfg.archetype) {
			case "omni-3wheel": {
				const maxV = Number(cfg.controller.maxLinearMS ?? 1.45);
				const maxW = Number(cfg.controller.maxYawRadS ?? 6.5);
				const wheelKin = cfg.controller.wheelKinematics as
					| Array<{
							cx: number;
							cy: number;
							tx: number;
							ty: number;
							rEff: number;
					  }>
					| undefined;

				let cmdVx = isWalking ? fwd * maxV * Math.min(1.5, spd) : 0;
				let cmdVy = isWalking ? lat * maxV * Math.min(1.5, spd) : 0;
				let cmdWz = isWalking ? trn * maxW * Math.min(1.5, spd) : 0;
				let kickM = 0;

				if (this.activeRole === "pose") {
					if (this.activeMotionId === "wave" && elapsedPose < 0.35) {
						kickM = -0.01;
					} else if (this.activeMotionId === "shake" && elapsedPose < 1.6) {
						cmdWz = Math.sin(elapsedPose * 14) * 5.5;
					} else if (this.activeMotionId === "dance" && elapsedPose < 3.2) {
						cmdVx = Math.cos(elapsedPose * 5) * 0.45;
						cmdVy = Math.sin(elapsedPose * 5) * 0.45;
						cmdWz = 4.5;
						if (Math.sin(elapsedPose * 10) > 0.75) kickM = -0.01;
					}
				}
				this.activeTwist = [cmdVx, cmdVy, cmdWz];

				// 100% pure wheel-motor actuation against 3x20 physical passive rim rollers (zero xfrc_applied!)
				const movingOmni =
					isWalking ||
					(this.activeRole === "pose" &&
						(this.activeMotionId === "shake" ||
							this.activeMotionId === "dance"));
				this.walkRamp = movingOmni
					? Math.min(1, this.walkRamp + dt * 5.5)
					: Math.max(0, this.walkRamp - dt * 8.0);
				if (wheelKin && wheelKin.length >= 3) {
					const rVx = cmdVx * this.walkRamp;
					const rVy = cmdVy * this.walkRamp;
					const rWz = cmdWz * this.walkRamp;
					const wzClosed = movingOmni ? rWz + 3.0 * (rWz - wzB) : -1.5 * wzB;
					for (let i = 0; i < 3; i += 1) {
						const wk = wheelKin[i];
						if (!wk) continue;
						const vRim =
							rVx * wk.tx +
							rVy * wk.ty +
							wzClosed * (wk.cx * wk.ty - wk.cy * wk.tx);
						mjData.ctrl[i] = -vRim / Math.max(0.01, wk.rEff);
					}
				}
				mjData.ctrl[3] = kickM;
				this.commandedDeg[3] = kickM * 1000;
				break;
			}

			case "wheeled-diff": {
				const rWheel = Number(cfg.controller.wheelRadiusM ?? 0.033);
				const trackW = Number(cfg.controller.trackWidthM ?? 0.16);
				const maxV = Number(cfg.controller.maxLinearMS ?? 0.65);
				const maxW = Number(cfg.controller.maxYawRadS ?? 3.4);
				const lidarW = Number(cfg.controller.lidarSpinRadS ?? 18.85);

				let vLin = isWalking ? fwd * maxV * Math.min(1.6, spd) : 0;
				let wYaw = isWalking ? trn * maxW * Math.min(1.6, spd) : 0;
				if (this.activeRole === "pose") {
					if (this.activeMotionId === "wave" && elapsedPose < 1.4) {
						wYaw = Math.sin(elapsedPose * 10) * 3.0;
					} else if (this.activeMotionId === "shake" && elapsedPose < 1.6) {
						wYaw = Math.sin(elapsedPose * 15) * 4.0;
					} else if (this.activeMotionId === "dance" && elapsedPose < 3.4) {
						vLin = Math.sin(elapsedPose * 6) * 0.28;
						wYaw = Math.cos(elapsedPose * 3) * 3.6;
					}
				}
				this.activeTwist = [vLin, 0, wYaw];
				mjData.ctrl[0] = (vLin - 0.5 * trackW * wYaw) / rWheel;
				mjData.ctrl[1] = (vLin + 0.5 * trackW * wYaw) / rWheel;
				mjData.ctrl[2] = lidarW;
				break;
			}

			case "tracked-tank": {
				const rWheel = Number(cfg.controller.wheelRadiusM ?? 0.14);
				const trackW = Number(cfg.controller.trackWidthM ?? 0.76);
				const maxV = Number(cfg.controller.maxLinearMS ?? 3.4);
				const maxW = Number(cfg.controller.maxYawRadS ?? 2.4);

				const vLin = isWalking ? fwd * maxV * Math.min(1.6, spd) : 0;
				let wYaw = isWalking ? trn * maxW * Math.min(1.5, spd) : 0;
				let turretDeg = isWalking ? trn * 18 - lat * 35 : this.goalDeg[0] ?? 0;
				let gunDeg = this.goalDeg[1] ?? 0;

				if (this.activeRole === "pose") {
					if (this.activeMotionId === "wave" && elapsedPose < 2.4) {
						turretDeg = Math.sin(elapsedPose * 4.2) * 42;
						gunDeg = 12 + Math.sin(elapsedPose * 8.4) * 14;
					} else if (this.activeMotionId === "dance" && elapsedPose < 3.6) {
						wYaw = Math.sin(elapsedPose * 3.2) * 2.0;
						turretDeg = -Math.sin(elapsedPose * 3.2) * 65;
						gunDeg = 16 + Math.cos(elapsedPose * 6.4) * 12;
					}
				}
				this.activeTwist = [vLin, 0, wYaw];
				this.slewJointDeg(0, turretDeg, 140 * dt);
				this.slewJointDeg(1, gunDeg, 95 * dt);
				mjData.ctrl[0] = (this.commandedDeg[0] ?? 0) * DEG2RAD;
				mjData.ctrl[1] = (this.commandedDeg[1] ?? 0) * DEG2RAD;

				const wl = (vLin - 0.85 * trackW * wYaw) / rWheel;
				const wr = (vLin + 0.85 * trackW * wYaw) / rWheel;
				const leftIdx = (cfg.controller.leftWheelCtrlIndices as number[]) ?? [
					2, 4, 5,
				];
				const rightIdx = (cfg.controller.rightWheelCtrlIndices as number[]) ?? [
					3, 6, 7,
				];
				for (const idx of leftIdx) mjData.ctrl[idx] = wl;
				for (const idx of rightIdx) mjData.ctrl[idx] = wr;
				break;
			}

			case "rover-6x6": {
				const rWheel = Number(cfg.controller.wheelRadiusM ?? 0.2625);
				const wbHalf = Number(cfg.controller.wheelbaseHalfM ?? 1.13);
				const trHalf = Number(cfg.controller.trackHalfM ?? 1.06);
				const maxV = Number(cfg.controller.maxLinearMS ?? 1.85);
				const maxW = Number(cfg.controller.maxYawRadS ?? 1.15);

				const vLin = isWalking ? fwd * maxV * Math.min(1.6, spd) : 0;
				const wYaw = isWalking ? trn * maxW * Math.min(1.5, spd) : 0;
				this.activeTwist = [vLin, 0, wYaw];

				let steerTargetsDeg = [0, 0, 0, 0]; // fl, fr, rl, rr
				let wheelOmega = [0, 0, 0, 0, 0, 0]; // fl, fr, ml, mr, rl, rr

				if (isWalking && Math.abs(fwd) < 0.09 && Math.abs(trn) >= 0.08) {
					// Authentic Mars Rover Spot-Turn: toe corner wheels tangent to rover circle!
					const toeDeg = Math.atan2(wbHalf, trHalf) * RAD2DEG;
					steerTargetsDeg = [-toeDeg, toeDeg, toeDeg, -toeDeg];
					const rCorner = Math.hypot(wbHalf, trHalf);
					const wCorner = (wYaw * rCorner) / rWheel;
					const wMid = (wYaw * trHalf) / rWheel;
					wheelOmega = [-wCorner, wCorner, -wMid, wMid, -wCorner, wCorner];
				} else if (isWalking) {
					const steerRad = clamp(trn * 0.52, -0.65, 0.65);
					const sDeg = steerRad * RAD2DEG;
					steerTargetsDeg = [sDeg, sDeg, -sDeg, -sDeg];
					const diff = 0.55 * trHalf * wYaw;
					const wl = (vLin - diff) / rWheel;
					const wr = (vLin + diff) / rWheel;
					wheelOmega = [wl, wr, wl, wr, wl, wr];
				}

				for (let s = 0; s < 4; s += 1) {
					this.slewJointDeg(s, steerTargetsDeg[s] ?? 0, 95 * dt);
					mjData.ctrl[s] = (this.commandedDeg[s] ?? 0) * DEG2RAD;
				}
				for (let w = 0; w < 6; w += 1) {
					mjData.ctrl[4 + w] = wheelOmega[w] ?? 0;
				}

				// SuperCam Mast (10:yaw, 11:pitch) + Robotic Arm (12:arm_pitch)
				let mastYaw = isWalking ? trn * 26 : this.goalDeg[10] ?? 0;
				let mastPitch = this.goalDeg[11] ?? 0;
				let armPitch = this.goalDeg[12] ?? 0;
				if (this.activeRole === "pose") {
					if (this.activeMotionId === "wave" && elapsedPose < 3.0) {
						mastYaw = Math.sin(elapsedPose * 3.5) * 38;
						armPitch = 28 + Math.sin(elapsedPose * 5.2) * 18;
					} else if (this.activeMotionId === "dance" && elapsedPose < 3.8) {
						mastYaw = Math.sin(elapsedPose * 4.5) * 52;
						mastPitch = Math.cos(elapsedPose * 4.5) * 16;
						armPitch = 22 + Math.sin(elapsedPose * 4.5) * 20;
					}
				}
				this.slewJointDeg(10, mastYaw, 90 * dt);
				this.slewJointDeg(11, mastPitch, 75 * dt);
				this.slewJointDeg(12, armPitch, 65 * dt);
				mjData.ctrl[10] = (this.commandedDeg[10] ?? 0) * DEG2RAD;
				mjData.ctrl[11] = (this.commandedDeg[11] ?? 0) * DEG2RAD;
				mjData.ctrl[12] = (this.commandedDeg[12] ?? 0) * DEG2RAD;
				break;
			}

			case "rotorcraft": {
				const hoverH = Number(cfg.controller.hoverHeightM ?? 0.45);
				const boostH = Number(cfg.controller.boostHeightM ?? 0.9);
				const maxV = Number(cfg.controller.maxHorizontalMS ?? 2.5);
				const maxW = Number(cfg.controller.maxYawRadS ?? 3.2);
				const maxTilt = Number(cfg.controller.maxTiltRad ?? 0.36);
				const spinW = Number(cfg.controller.rotorSpinRadS ?? 34);
				const altKp = Number(cfg.controller.altKp ?? 12);
				const altKd = Number(cfg.controller.altKd ?? 6);
				const attKp = Number(cfg.controller.attKp ?? 4);
				const attKd = Number(cfg.controller.attKd ?? 1);
				const dragC = Number(cfg.controller.dragCoeff ?? 0.1);
				const rotors = (cfg.controller.rotorJoints as number[]) ?? [0, 1];

				const curZ = mjData.qpos[2] ?? 0;
				const gLocal = Math.max(0.1, gravityMps2);
				// In Mars's 0.02 kg/m^3 CO2 atmosphere (1.6% Earth density), tiny 45mm micro-quadrotor props
				// (Crazyflie 2.1) spin at stall limit and barely skim ~0.28m in ground effect, whereas NASA's
				// Ingenuity (1.2m coaxial carbon-fiber blades @ 2,537 RPM) maintains full high-altitude authority!
				const thinMarsAirMicroDrone =
					airDensityKgM3 < 0.1 && cfg.id === "crazyflie2";
				if (this.flightMode === "landed") {
					// Gentle controlled descent until skids touch the ground, then spin down!
					if (!anyContact && curZ > cfg.standingRootHeightM + 0.02) {
						const descendAcc = altKp * (-0.35 - vzW) * 0.35;
						const thrust = clamp(
							cfg.massKg * (gLocal + descendAcc),
							0,
							cfg.massKg * (gLocal * 2.2),
						);
						const [fx, fy, fz] = rotateBodyVecToWorld(
							qw,
							qx,
							qy,
							qz,
							0,
							0,
							thrust,
						);
						const txB = -attKp * roll - attKd * wxB;
						const tyB = -attKp * pitch - attKd * wyB;
						const tzB = -attKd * wzB;
						const [tx, ty, tz] = rotateBodyVecToWorld(
							qw,
							qx,
							qy,
							qz,
							txB,
							tyB,
							tzB,
						);
						wrench[0] = fx - dragC * vxW;
						wrench[1] = fy - dragC * vyW;
						wrench[2] = fz;
						wrench[3] = tx;
						wrench[4] = ty;
						wrench[5] = tz;
						for (const r of rotors) mjData.ctrl[r] = spinW * 0.65;
					} else {
						for (const r of rotors) mjData.ctrl[r] = 0;
					}
					break;
				}

				// Flying mode: integrate manual vertical climb/descent + auto-clear rising terrain
				const vertCmd = isWalking ? this.walkVertical : 0;
				const maxClimbZ = thinMarsAirMicroDrone
					? curZ + 0.28
					: this.baseFloorZ + 92.0;
				if (Math.abs(vertCmd) > 0.04) {
					const climbRateMS =
						(cfg.id === "ingenuity"
							? 2.85
							: thinMarsAirMicroDrone
								? 0.35
								: 1.15) * Math.min(1.5, spd);
					const minZ = Math.min(this.baseFloorZ - 25.0, curZ - 1.5);
					this.targetHoverZ = clamp(
						this.targetHoverZ + vertCmd * climbRateMS * dt,
						minZ,
						maxClimbZ,
					);
					if (
						vertCmd < -0.15 &&
						anyContact &&
						this.targetHoverZ <= curZ + 0.025 &&
						Math.hypot(fwd, lat) < 0.15
					) {
						this.flightMode = "landed";
						for (const r of rotors) mjData.ctrl[r] = 0;
						break;
					}
				} else if (anyFootContact && vzW >= -0.3) {
					this.targetHoverZ = Math.max(this.targetHoverZ, curZ + hoverH * 0.65);
				}
				const cruiseOffset =
					spd > 1.25 && Math.abs(vertCmd) < 0.04 ? boostH - hoverH : 0;
				let zGoal =
					this.targetHoverZ +
					cruiseOffset +
					0.015 * Math.sin(mjData.time * 2.6);

				let cmdVx = isWalking ? fwd * maxV * Math.min(1.5, spd) : 0;
				let cmdVy = isWalking ? lat * maxV * Math.min(1.5, spd) : 0;
				let cmdWz = isWalking ? trn * maxW * Math.min(1.4, spd) : 0;
				let rollAdd = 0;
				let pitchAdd = 0;

				if (this.activeRole === "pose") {
					if (this.activeMotionId === "wave" && elapsedPose < 2.2) {
						rollAdd = Math.sin(elapsedPose * 8.5) * 0.24;
					} else if (this.activeMotionId === "bow" && elapsedPose < 2.0) {
						pitchAdd = Math.sin(Math.min(Math.PI, elapsedPose * 2.2)) * 0.26;
					} else if (this.activeMotionId === "dance" && elapsedPose < 3.6) {
						cmdVx = Math.cos(elapsedPose * 4.2) * (maxV * 0.45);
						cmdVy = Math.sin(elapsedPose * 4.2) * (maxV * 0.45);
						cmdWz = 2.8;
						zGoal += 0.08 * Math.sin(elapsedPose * 8.4);
					}
				}
				this.activeTwist = [cmdVx, cmdVy, cmdWz];

				// Pitch nose-down (+pitch) to fly forward (+X_mj); roll left (-roll) to strafe left (+Y_mj)
				const desPitch = clamp(
					0.24 * (cmdVx - vbx) + pitchAdd,
					-maxTilt,
					maxTilt,
				);
				const desRoll = clamp(
					-0.24 * (cmdVy - vby) + rollAdd,
					-maxTilt,
					maxTilt,
				);

				const tiltCos = Math.max(0.4, Math.cos(roll) * Math.cos(pitch));
				const cappedZGoal = thinMarsAirMicroDrone
					? Math.min(zGoal, this.baseFloorZ + 0.34)
					: zGoal;
				const zAcc =
					gLocal +
					(altKp * (cappedZGoal - curZ) - altKd * vzW) /
						Math.max(0.025, cfg.massKg);
				const maxThrustMult = thinMarsAirMicroDrone ? gLocal * 1.08 : 26.0;
				const totalThrust = clamp(
					(cfg.massKg * zAcc) / tiltCos,
					0,
					cfg.massKg * maxThrustMult,
				);

				const tauX = attKp * (desRoll - roll) - attKd * wxB;
				const tauY = attKp * (desPitch - pitch) - attKd * wyB;
				const tauZ = attKp * 0.55 * (cmdWz - wzB);

				const [fx, fy, fz] = rotateBodyVecToWorld(
					qw,
					qx,
					qy,
					qz,
					0,
					0,
					totalThrust,
				);
				const [tx, ty, tz] = rotateBodyVecToWorld(
					qw,
					qx,
					qy,
					qz,
					tauX,
					tauY,
					tauZ,
				);
				wrench[0] = fx - dragC * vxW;
				wrench[1] = fy - dragC * vyW;
				wrench[2] = fz - dragC * 0.5 * vzW;
				wrench[3] = tx;
				wrench[4] = ty;
				wrench[5] = tz;

				for (const r of rotors) {
					mjData.ctrl[r] = spinW * (1 + 0.25 * Math.hypot(fwd, lat));
				}
				break;
			}

			case "quadruped": {
				const cadHz = Number(cfg.controller.cadenceHz ?? 2.5);
				const legs = cfg.controller.legs as Array<{
					abd: number;
					hip: number;
					knee: number;
					abdSign: number;
					hipSign: number;
					kneeLiftDeg: number;
					hipSwingDeg: number;
				}>;
				const fallenQuad = Math.abs(roll) > 1.25 || Math.abs(pitch) > 1.25;

				if (isWalking && !fallenQuad) {
					this.phaseRad =
						(this.phaseRad + 2 * Math.PI * cadHz * clamp(spd, 0.5, 1.55) * dt) %
						(2 * Math.PI);
					this.activeTwist = [
						fwd * 0.85 * spd,
						lat * 0.45 * spd,
						trn * 1.9 * spd,
					];

					for (let l = 0; l < 4; l += 1) {
						const lg = legs[l];
						if (!lg) continue;
						// Diagonal trot: FL(0)+RR(3) in phase, FR(1)+RL(2) +PI
						const legPhase =
							(this.phaseRad + (l === 1 || l === 2 ? Math.PI : 0)) %
							(2 * Math.PI);
						const s = Math.sin(legPhase);
						const c = Math.cos(legPhase);
						const lift01 = Math.max(0, s);

						const yawDiff = l === 0 || l === 2 ? -trn * 0.45 : trn * 0.45;
						const fwdDrive = clamp(fwd + yawDiff, -1.25, 1.25);
						const latTurn = l === 0 || l === 1 ? trn * 0.5 : -trn * 0.5;
						const latDrive = clamp(lat + latTurn, -1.1, 1.1);

						const refAbd = cfg.referenceJointDeg[lg.abd] ?? 0;
						const refHip = cfg.referenceJointDeg[lg.hip] ?? 0;
						const refKnee = cfg.referenceJointDeg[lg.knee] ?? 0;

						const abdTarget = refAbd + lg.abdSign * latDrive * 11.5 * c;
						const hipTarget =
							refHip +
							lg.hipSign *
								(fwdDrive * lg.hipSwingDeg * c -
									clamp(pitch * RAD2DEG * 0.25, -8, 8));
						const kneeTarget = refKnee + lg.kneeLiftDeg * lift01;

						this.slewJointDeg(lg.abd, abdTarget, 420 * dt);
						this.slewJointDeg(lg.hip, hipTarget, 520 * dt);
						this.slewJointDeg(lg.knee, kneeTarget, 620 * dt);
					}
				} else {
					for (let j = 0; j < cfg.jointNames.length; j += 1) {
						let target = fallenQuad
							? cfg.referenceJointDeg[j] ?? 0
							: this.goalDeg[j] ?? 0;
						if (this.activeRole === "pose" && !fallenQuad) {
							if (this.activeMotionId === "wave" && elapsedPose < 2.4) {
								const fl = legs[1]; // front-right wave
								if (fl && j === fl.hip) target -= fl.hipSign * 38;
								if (fl && j === fl.knee)
									target +=
										fl.kneeLiftDeg * (0.8 + 0.5 * Math.sin(elapsedPose * 10));
								if (fl && j === fl.abd)
									target += Math.sin(elapsedPose * 10) * 16;
							} else if (this.activeMotionId === "dance" && elapsedPose < 3.6) {
								const lIdx = Math.floor(j / 3);
								if (j % 3 === 2) {
									target +=
										(legs[lIdx]?.kneeLiftDeg ?? 20) *
										0.35 *
										Math.sin(elapsedPose * 8 + (lIdx % 2) * Math.PI);
								}
							}
						}
						this.slewJointDeg(j, target, 260 * dt);
					}
				}

				// 100% pure joint-servo ground reaction forces (ZERO xfrc_applied stabilizer!)
				for (let j = 0; j < cfg.jointNames.length; j += 1) {
					mjData.ctrl[j] = (this.commandedDeg[j] ?? 0) * DEG2RAD;
				}
				break;
			}

			case "biped": {
				const cadHz = Number(cfg.controller.cadenceHz ?? 1.8);
				const maxV = Number(cfg.controller.maxLinearMS ?? 0.8);
				const hipSwing = Number(cfg.controller.hipSwingDeg ?? 12);
				const kneeLift = Number(cfg.controller.kneeLiftDeg ?? 22);
				const swayDeg = Number(cfg.controller.swayRollDeg ?? 4.0);
				const ankKp = Number(cfg.controller.ankKp ?? 0.55);
				const ankKd = Number(cfg.controller.ankKd ?? 0.08);
				const ankRollKp = Number(cfg.controller.ankRollKp ?? 0.5);
				const ankRollKd = Number(cfg.controller.ankRollKd ?? 0.08);
				const captureGain = Number(cfg.controller.captureGain ?? 0.55);
				const velCaptureGain = Number(cfg.controller.velCaptureGain ?? 16.0);
				const fwdLeanRad = Number(cfg.controller.forwardLeanRad ?? 0.025);
				const scaleL = Math.sqrt(Math.max(0.2, cfg.standingRootHeightM));

				type BipedLegSpec = {
					hipYaw?: number;
					hipRoll?: number;
					hipPitch: number;
					knee: number;
					anklePitch: number;
					ankleRoll?: number;
					footPitch?: number;
					sweepBackSign: number;
					kneeLiftSign: number;
					soleLevelHipSign: number;
					soleLevelKneeSign: number;
					ankBalPitchSign: number;
					ankBalRollSign: number;
					hipSwayRollSign: number;
					hipYawTurnSign: number;
				};
				const lLeg = cfg.controller.leftLeg as BipedLegSpec;
				const rLeg = cfg.controller.rightLeg as BipedLegSpec;
				const arms = cfg.controller.arms as
					| {
							lPitch: number;
							rPitch: number;
							lSign: number;
							rSign: number;
							swingDeg: number;
					  }
					| undefined;
				const torsoYawJ = cfg.controller.torsoYawJoint as number | undefined;
				const waistRollJ = cfg.controller.waistRollJoint as number | undefined;
				const waistRollDeg = Number(cfg.controller.waistRollDeg ?? 0);
				const ankleSwayDeg = Number(
					cfg.controller.ankleSwayDeg ?? swayDeg * 0.55,
				);
				const headYawJ = cfg.controller.headYawJoint as number | undefined;
				const headPitchJ = cfg.controller.headPitchJoint as number | undefined;

				const slewRate = cfg.massKg > 500 ? 180 * dt : 420 * dt;
				const fallenBiped = Math.abs(roll) > 0.92 || Math.abs(pitch) > 0.92;

				if (fallenBiped) {
					// Genuinely tipped over past recovery (> 53 deg): stop cycling legs and settle under gravity!
					this.activeTwist = [0, 0, 0];
					for (let j = 0; j < cfg.jointNames.length; j += 1) {
						this.slewJointDeg(
							j,
							cfg.referenceJointDeg[j] ?? 0,
							slewRate * 0.35,
						);
						mjData.ctrl[j] = (this.commandedDeg[j] ?? 0) * DEG2RAD;
					}
					break;
				}

				this.walkRamp = isWalking
					? Math.min(1, this.walkRamp + dt * 2.2)
					: Math.max(0, this.walkRamp - dt * 4.0);
				const ramp = this.walkRamp;

				const cmdVx = isWalking ? fwd * maxV * Math.min(1.3, spd) * ramp : 0;
				const cmdVy = isWalking
					? lat * maxV * 0.45 * Math.min(1.2, spd) * ramp
					: 0;
				const cmdWz = isWalking
					? trn * (cfg.massKg > 500 ? 0.95 : 1.8) * Math.min(1.3, spd) * ramp
					: 0;

				const desPitch = isWalking
					? fwd * fwdLeanRad * ramp
					: this.activeRole === "pose" && this.activeMotionId === "bow"
						? 0.16
						: 0;
				const pitchErrDeg = (pitch - desPitch) * RAD2DEG;
				const wyDegS = wyB * RAD2DEG;
				const rollErrDeg = roll * RAD2DEG;
				const wxDegS = wxB * RAD2DEG;

				// Physical ZMP ankle reflexes (strictly bounded by sole geometry — tips over if pushed past foot edge!)
				const ankBalPitchDeg = clamp(
					ankKp * pitchErrDeg + ankKd * wyDegS,
					-14,
					14,
				);
				const ankBalRollDeg = clamp(
					ankRollKp * rollErrDeg + ankRollKd * wxDegS,
					-10,
					10,
				);
				// Raibert Attitude + Velocity Capture-Point foot placement!
				const captureStepDeg = clamp(
					captureGain * (pitchErrDeg + 0.14 * wyDegS) +
						(velCaptureGain / scaleL) * (vbx - cmdVx),
					-14,
					14,
				);
				const captureRollDeg = clamp(
					0.32 * rollErrDeg + 0.05 * wxDegS - (8.0 / scaleL) * (vby - cmdVy),
					-8,
					8,
				);

				if (isWalking) {
					const strideScale =
						ramp * clamp(Math.hypot(fwd, lat * 0.8, trn * 0.6), 0.25, 1.15);
					this.phaseRad =
						(this.phaseRad +
							2 * Math.PI * cadHz * clamp(spd, 0.55, 1.35) * dt) %
						(2 * Math.PI);

					const sL = Math.sin(this.phaseRad);
					const cL = Math.cos(this.phaseRad);
					const sR = -sL;
					const cR = -cL;
					const liftL = Math.max(0, sL);
					const liftR = Math.max(0, sR);

					for (let j = 0; j < cfg.jointNames.length; j += 1) {
						this.goalDeg[j] = cfg.referenceJointDeg[j] ?? 0;
					}

					const applyLeg = (
						leg: BipedLegSpec,
						lift: number,
						cPhase: number,
						isLeft: boolean,
					) => {
						const hRef = cfg.referenceJointDeg[leg.hipPitch] ?? 0;
						const kRef = cfg.referenceJointDeg[leg.knee] ?? 0;
						const aRef = cfg.referenceJointDeg[leg.anklePitch] ?? 0;

						// Differential stride for mechs without hipYaw, plus subtle yaw assist
						const diffTurn =
							leg.hipYaw === undefined
								? isLeft
									? -trn * 0.45
									: trn * 0.45
								: isLeft
									? -trn * 0.2
									: trn * 0.2;
						const fwdLeg = clamp(fwd + diffTurn, -1.1, 1.1) * ramp;

						// Stance (cPhase: -1 -> +1): sweep foot backward (+sweepBackSign) to push body +X forward!
						// Swing (lift > 0): flex hip forward (-sweepBackSign) for foot clearance + Raibert Capture-Point!
						const hDeltaFromSweep =
							leg.sweepBackSign *
							(fwdLeg * hipSwing * cPhase -
								lift * (kneeLift * 0.45 * strideScale + captureStepDeg));
						const kDelta = leg.kneeLiftSign * (lift * kneeLift * strideScale);
						const stanceWeight = 1 - 0.8 * lift;
						const soleLevelDelta =
							leg.soleLevelHipSign * hDeltaFromSweep +
							leg.soleLevelKneeSign * kDelta;

						this.goalDeg[leg.hipPitch] = hRef + hDeltaFromSweep;
						this.goalDeg[leg.knee] = kRef + kDelta;
						this.goalDeg[leg.anklePitch] =
							aRef +
							soleLevelDelta +
							stanceWeight * leg.ankBalPitchSign * ankBalPitchDeg;

						if (leg.footPitch !== undefined) {
							const fRef = cfg.referenceJointDeg[leg.footPitch] ?? 0;
							this.goalDeg[leg.footPitch] =
								fRef +
								soleLevelDelta +
								stanceWeight * leg.ankBalPitchSign * ankBalPitchDeg;
						}
						if (leg.hipRoll !== undefined) {
							const rRef = cfg.referenceJointDeg[leg.hipRoll] ?? 0;
							const latStep = lat * 5.5 * ramp * cPhase;
							const rollTarget =
								rRef +
								leg.hipSwayRollSign *
									(swayDeg * sL + latStep + lift * captureRollDeg) +
								(leg.ankleRoll === undefined
									? stanceWeight * leg.ankBalRollSign * ankBalRollDeg
									: 0);
							this.goalDeg[leg.hipRoll] = rollTarget;
						}
						if (leg.ankleRoll !== undefined) {
							const arRef = cfg.referenceJointDeg[leg.ankleRoll] ?? 0;
							this.goalDeg[leg.ankleRoll] =
								arRef +
								leg.ankBalRollSign *
									(ankleSwayDeg * sL + stanceWeight * ankBalRollDeg);
						}
						if (leg.hipYaw !== undefined) {
							const yRef = cfg.referenceJointDeg[leg.hipYaw] ?? 0;
							this.goalDeg[leg.hipYaw] =
								yRef + leg.hipYawTurnSign * trn * 11 * ramp * cPhase;
						}
					};

					applyLeg(lLeg, liftL, cL, true);
					applyLeg(rLeg, liftR, cR, false);

					if (arms) {
						const lArmRef = cfg.referenceJointDeg[arms.lPitch] ?? 0;
						const rArmRef = cfg.referenceJointDeg[arms.rPitch] ?? 0;
						this.goalDeg[arms.lPitch] =
							lArmRef + arms.lSign * (-cL * arms.swingDeg * strideScale);
						this.goalDeg[arms.rPitch] =
							rArmRef + arms.rSign * (-cR * arms.swingDeg * strideScale);
					}
					if (torsoYawJ !== undefined) {
						this.goalDeg[torsoYawJ] = trn * 14 * ramp + sL * 4 * strideScale;
					}
					if (waistRollJ !== undefined) {
						this.goalDeg[waistRollJ] = waistRollDeg * sL * ramp;
					}
					if (headYawJ !== undefined) {
						this.goalDeg[headYawJ] = trn * 20 * ramp;
					}

					for (let j = 0; j < cfg.jointNames.length; j += 1) {
						this.slewJointDeg(j, this.goalDeg[j] ?? 0, slewRate);
					}
					this.activeTwist = [cmdVx, cmdVy, cmdWz];
				} else {
					for (let j = 0; j < cfg.jointNames.length; j += 1) {
						let target = this.goalDeg[j] ?? 0;
						if (this.activeRole === "pose") {
							if (this.activeMotionId === "wave" && elapsedPose < 2.6) {
								if (arms && j === arms.rPitch) {
									target += Math.sin(elapsedPose * 8) * 18;
								} else if (torsoYawJ !== undefined && j === torsoYawJ) {
									target = Math.sin(elapsedPose * 4.5) * 24;
								}
							} else if (this.activeMotionId === "dance" && elapsedPose < 3.8) {
								if (torsoYawJ !== undefined && j === torsoYawJ) {
									target = Math.sin(elapsedPose * 5.2) * 24;
								}
								if (headPitchJ !== undefined && j === headPitchJ) {
									target = Math.cos(elapsedPose * 10.4) * 12;
								}
								if (arms && (j === arms.lPitch || j === arms.rPitch)) {
									target += Math.sin(elapsedPose * 5.2) * 28;
								}
								if (j === lLeg.knee || j === rLeg.knee) {
									const legSpec = j === lLeg.knee ? lLeg : rLeg;
									target +=
										legSpec.kneeLiftSign *
										10 *
										Math.abs(Math.sin(elapsedPose * 5.2));
								}
							}
						}
						// Apply active standing ZMP ankle/hip balance feedback!
						if (this.activeMotionId !== "sit") {
							if (j === lLeg.anklePitch || j === lLeg.footPitch) {
								target += lLeg.ankBalPitchSign * ankBalPitchDeg;
							} else if (j === rLeg.anklePitch || j === rLeg.footPitch) {
								target += rLeg.ankBalPitchSign * ankBalPitchDeg;
							}
							if (lLeg.ankleRoll !== undefined && j === lLeg.ankleRoll) {
								target += lLeg.ankBalRollSign * ankBalRollDeg;
							} else if (rLeg.ankleRoll !== undefined && j === rLeg.ankleRoll) {
								target += rLeg.ankBalRollSign * ankBalRollDeg;
							} else if (lLeg.ankleRoll === undefined && j === lLeg.hipRoll) {
								target += lLeg.ankBalRollSign * ankBalRollDeg;
							} else if (rLeg.ankleRoll === undefined && j === rLeg.hipRoll) {
								target += rLeg.ankBalRollSign * ankBalRollDeg;
							}
						}
						this.slewJointDeg(j, target, slewRate * 0.8);
					}
				}

				// 100% pure joint-servo actuation — ZERO invisible stabilizer wrench!
				for (let j = 0; j < cfg.jointNames.length; j += 1) {
					mjData.ctrl[j] = (this.commandedDeg[j] ?? 0) * DEG2RAD;
				}
				break;
			}
		}

		for (let k = 0; k < 6; k += 1) {
			mjData.xfrc_applied[torsoBase + k] =
				(wrench[k] ?? 0) + (userWrench?.[k] ?? 0);
		}
	}

	readJointsTelemetry(mjData: MjDataLike): {
		readonly jointsDeg: number[];
		readonly commandedDeg: number[];
		readonly measuredDeg: number[];
	} {
		const cfg = this.config;
		const jointsDeg: number[] = [];
		const commandedDeg: number[] = [];
		const measuredDeg: number[] = [];

		for (let j = 0; j < cfg.jointNames.length; j += 1) {
			const rawQ = mjData.qpos[cfg.qadr[j] ?? 0] ?? 0;
			let val: number;
			if (cfg.jointKinds[j] === "slide") {
				val = Math.round(rawQ * 1000 * 100) / 100; // mm
			} else if (cfg.actuatorModes[j] === "velocity") {
				val = Math.round(wrapDeg180(rawQ * RAD2DEG) * 100) / 100;
			} else {
				val = Math.round(rawQ * RAD2DEG * 100) / 100;
			}
			jointsDeg.push(val);
			measuredDeg.push(val);
			commandedDeg.push(
				cfg.actuatorModes[j] === "velocity"
					? val
					: Math.round((this.commandedDeg[j] ?? 0) * 100) / 100,
			);
		}
		return { jointsDeg, commandedDeg, measuredDeg };
	}

	private slewJointDeg(j: number, targetDeg: number, maxStepDeg: number): void {
		const cur = this.commandedDeg[j] ?? 0;
		const delta = clamp(targetDeg - cur, -maxStepDeg, maxStepDeg);
		this.commandedDeg[j] = cur + delta;
	}
}
