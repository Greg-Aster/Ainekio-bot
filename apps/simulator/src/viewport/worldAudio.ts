/**
 * World Music, Procedural Environmental Ambiance, Spatial Audio Regions,
 * System/Message SFX, and MuJoCo Foot-Contact Acoustic Engine for simulator.ainek.io.
 *
 * - Zero third-party audio dependencies (native HTMLAudioElement + Web Audio API).
 * - Low background music volume by default (16%) paired with continuous
 *   per-world procedural ambiance (lab ventilation, desert canyon wind,
 *   burning ruins fire crackle, graveyard moor wind, coastal breeze, etc.).
 * - Multi-layered physical quadruped footsteps tuned to surface material
 *   (metal, stone, rubble, meadow) and robot chassis weight class (V1/V2/V3).
 * - Crisp synthesized message-ping chimes, camera shutter, link arpeggios,
 *   achievement fanfare, and short-circuit electric arcs.
 */

import {
	type LevelAmbientProfile,
	type LevelAudioSpec,
	type RobotModelId,
	type SimulatorAudioState,
	type WorldSfxId,
	getRobotModelDescriptor,
	mujocoPositionToThree,
	versionedAssetUrl,
} from "../sim/contracts";

const NON_STEPPING_ROBOT_MODELS = new Set<RobotModelId>([
	"soccer_omni",
	"turtlebot3",
	"mini_tank",
	"perseverance",
	"ingenuity",
	"crazyflie2",
]);

type SfxDef = {
	readonly src: string;
	readonly volume: number;
	readonly rate?: number;
	readonly rateJitter?: number;
	readonly cooldownMs?: number;
	readonly maxDurationS?: number;
};

export type SystemSfxId =
	| "message-in"
	| "message-out"
	| "mic-on"
	| "mic-off"
	| "snap"
	| "link-up"
	| "link-down"
	| "estop"
	| "achievement"
	| "short-circuit";

export const WORLD_SFX_CATALOG: Record<WorldSfxId, SfxDef> = {
	select: {
		src: "/audio/sfx/interface-click-tone.mp3",
		volume: 0.14,
		rate: 1.05,
		rateJitter: 0.03,
		cooldownMs: 55,
		maxDurationS: 0.12,
	},
	soft: {
		src: "/audio/sfx/interface-click-tone.mp3",
		volume: 0.1,
		rateJitter: 0.03,
		cooldownMs: 55,
		maxDurationS: 0.1,
	},
	open: {
		src: "/audio/sfx/interface-open.mp3",
		volume: 0.09,
		rateJitter: 0.03,
		cooldownMs: 110,
		maxDurationS: 0.2,
	},
	back: {
		src: "/audio/sfx/interface-click-tone.mp3",
		volume: 0.11,
		rate: 0.9,
		rateJitter: 0.03,
		cooldownMs: 90,
		maxDurationS: 0.12,
	},
	sweep: {
		src: "/audio/sfx/interface-sweep.mp3",
		volume: 0.08,
		rate: 1.05,
		rateJitter: 0.04,
		cooldownMs: 100,
		maxDurationS: 0.2,
	},
	"portal-activate": {
		src: "/audio/sfx/portal-activate.mp3",
		volume: 0.1,
		rateJitter: 0.02,
		cooldownMs: 380,
		maxDurationS: 0.55,
	},
	"portal-awaken": {
		src: "/audio/sfx/portal-awaken.mp3",
		volume: 0.14,
		rateJitter: 0.02,
		cooldownMs: 420,
		maxDurationS: 0.55,
	},
	"portal-impact": {
		src: "/audio/sfx/portal-impact.mp3",
		volume: 0.11,
		rate: 0.9,
		rateJitter: 0.05,
		cooldownMs: 180,
		maxDurationS: 0.5,
	},
	"portal-reveal": {
		src: "/audio/sfx/portal-reveal.mp3",
		volume: 0.11,
		rateJitter: 0.03,
		cooldownMs: 200,
		maxDurationS: 0.5,
	},
};

export const DEFAULT_MUSIC_VOLUME = 0.16;
export const DEFAULT_AMBIENCE_VOLUME = 0.45;
export const DEFAULT_SFX_VOLUME = 0.8;

const STORAGE_KEY = "ainekio_sim_audio_v2";

type PersistedAudioPrefs = {
	enabled?: boolean;
	musicVolume?: number;
	ambienceVolume?: number;
	sfxVolume?: number;
	footstepsEnabled?: boolean;
};

type MusicChannel = {
	readonly src: string;
	readonly label: string;
	readonly element: HTMLAudioElement;
	currentVolume: number;
	targetVolume: number;
	playRequested: boolean;
};

type AmbienceRig = {
	readonly profile: LevelAmbientProfile;
	readonly masterGain: GainNode;
	readonly sources: AudioScheduledSourceNode[];
	readonly extraTimers: number[];
};

function clamp01(value: number): number {
	return Math.max(0, Math.min(1, Number.isFinite(value) ? value : 0));
}

export class WorldAudioEngine {
	readonly #onStateChange?: (() => void) | undefined;
	#audioCtx: AudioContext | undefined;
	#sfxMasterGain: GainNode | undefined;
	#ambienceBusGain: GainNode | undefined;
	#ambienceRig: AmbienceRig | undefined;
	#pinkNoiseLoopBuffer: AudioBuffer | undefined;

	#sfxBufferCache = new Map<string, AudioBuffer>();
	#sfxInFlight = new Map<string, Promise<AudioBuffer | undefined>>();
	#sfxLastPlayedMs = new Map<string, number>();

	#channels = new Map<string, MusicChannel>();
	#fadeTimer: number | undefined;
	#activeLevelAudio: LevelAudioSpec | undefined;
	#lastRobotPosThree: [number, number, number] = [0, 0, 0];
	#lastTelemetryMs = 0;

	#enabled = true;
	#unlocked = false;
	#musicVolume = DEFAULT_MUSIC_VOLUME;
	#ambienceVolume = DEFAULT_AMBIENCE_VOLUME;
	#sfxVolume = DEFAULT_SFX_VOLUME;
	#footstepsEnabled = true;
	#duckedByRobotSpeech = false;
	#activeTrackLabel = "";

	#prevFootContacts: [boolean, boolean, boolean, boolean] = [
		false,
		false,
		false,
		false,
	];
	#lastFootTapMs: [number, number, number, number] = [0, 0, 0, 0];
	#lastAnyFootstepMs = 0;
	#lastFrameBurstMs = 0;
	#stridePhase = 0;
	#strideToggleIdx = 0;
	#wasActivelyWalking = false;
	#stepNoiseBuffer: AudioBuffer | undefined;
	#disposed = false;

	constructor(onStateChange?: () => void) {
		this.#onStateChange = onStateChange;
		this.#loadPrefs();
	}

	getState(): SimulatorAudioState {
		let musicPlaying = false;
		for (const ch of this.#channels.values()) {
			if (!ch.element.paused && ch.currentVolume > 0.004) {
				musicPlaying = true;
				break;
			}
		}
		const ambiencePlaying =
			Boolean(this.#ambienceRig) &&
			this.#enabled &&
			this.#unlocked &&
			this.#ambienceVolume > 0.005 &&
			this.#audioCtx?.state === "running";
		return {
			enabled: this.#enabled,
			unlocked: this.#unlocked,
			playing: musicPlaying || ambiencePlaying,
			musicVolume: this.#musicVolume,
			ambienceVolume: this.#ambienceVolume,
			sfxVolume: this.#sfxVolume,
			footstepsEnabled: this.#footstepsEnabled,
			activeTrackLabel:
				this.#activeTrackLabel || this.#activeLevelAudio?.label || "",
		};
	}

	unlock(): void {
		if (this.#disposed || !this.#enabled) {
			return;
		}
		const wasUnlocked = this.#unlocked;
		this.#unlocked = true;
		const ctx = this.#ensureContext();
		if (ctx) {
			if (ctx.state === "running") {
				this.#markContextRunning();
			} else if (ctx.state === "suspended") {
				void ctx
					.resume()
					.then(() => {
						if (!this.#disposed && ctx.state === "running") {
							this.#markContextRunning();
						}
					})
					.catch(() => {});
			}
		}
		// Prime and synchronously start any active HTMLAudioElement track inside
		// the user gesture stack frame so Firefox/Safari/Chrome permit playback.
		this.#recomputeMusicTargets(true);
		this.#syncAmbienceRig();
		if (!wasUnlocked) {
			this.#notify();
		}
	}

	setEnabled(enabled: boolean): void {
		if (this.#disposed) {
			return;
		}
		this.#enabled = enabled;
		if (enabled) {
			const ctx = this.#ensureContext();
			if (ctx) {
				if (ctx.state === "running") {
					this.#markContextRunning();
				} else if (ctx.state === "suspended") {
					void ctx
						.resume()
						.then(() => {
							if (!this.#disposed && ctx.state === "running") {
								this.#markContextRunning();
							}
						})
						.catch(() => {});
				}
			}
		} else {
			for (const ch of this.#channels.values()) {
				ch.targetVolume = 0;
				ch.currentVolume = 0;
				ch.element.volume = 0;
				if (!ch.element.paused) {
					ch.element.pause();
				}
			}
			this.#stopAmbienceRig();
		}
		this.#savePrefs();
		this.#recomputeMusicTargets(enabled);
		this.#syncAmbienceRig();
		this.#notify();
	}

	setMusicVolume(volume: number): void {
		this.#musicVolume = clamp01(volume);
		this.#savePrefs();
		this.#recomputeMusicTargets(false);
		this.#notify();
	}

	setAmbienceVolume(volume: number): void {
		this.#ambienceVolume = clamp01(volume);
		this.#updateAmbienceGain();
		this.#syncAmbienceRig();
		this.#savePrefs();
		this.#notify();
	}

	setSfxVolume(volume: number): void {
		this.#sfxVolume = clamp01(volume);
		if (this.#sfxMasterGain) {
			this.#sfxMasterGain.gain.value = this.#sfxVolume;
		}
		this.#savePrefs();
		this.#notify();
	}

	setFootstepsEnabled(enabled: boolean): void {
		this.#footstepsEnabled = enabled;
		this.#savePrefs();
		this.#notify();
	}

	setRobotSpeechDucking(ducked: boolean): void {
		if (this.#duckedByRobotSpeech === ducked) {
			return;
		}
		this.#duckedByRobotSpeech = ducked;
		this.#recomputeMusicTargets(false);
		this.#updateAmbienceGain();
	}

	setLevelAudio(audio: LevelAudioSpec | undefined): void {
		if (this.#disposed) {
			return;
		}
		this.#activeLevelAudio = audio;
		this.#activeTrackLabel = audio?.label ?? "";
		this.#prevFootContacts = [false, false, false, false];
		this.#stridePhase = 0;
		this.#wasActivelyWalking = false;
		this.#recomputeMusicTargets(false);
		this.#syncAmbienceRig();
		this.#notify();
	}

	updateRobotTelemetry(
		rootPosMj: readonly [number, number, number],
		footContacts: readonly [boolean, boolean, boolean, boolean],
		isMoving: boolean,
		robotModel: RobotModelId = "v2",
		activelyWalking = false,
		meanJointDeltaDeg = 0,
	): void {
		if (this.#disposed) {
			return;
		}
		const now = performance.now();
		const dtS =
			this.#lastTelemetryMs > 0
				? Math.min(0.2, Math.max(0.005, (now - this.#lastTelemetryMs) / 1000))
				: 0.02;
		this.#lastTelemetryMs = now;

		const [tx, ty, tz] = mujocoPositionToThree(rootPosMj);
		const planarStepMeters = Math.hypot(
			tx - this.#lastRobotPosThree[0],
			tz - this.#lastRobotPosThree[2],
		);
		const planarSpeedMps = planarStepMeters / dtS;
		const jointSpeedDegS = Math.max(0, meanJointDeltaDeg) / dtS;
		this.#lastRobotPosThree = [tx, ty, tz];

		if (
			planarStepMeters > 0.08 &&
			this.#activeLevelAudio?.regions &&
			this.#activeLevelAudio.regions.length > 0
		) {
			this.#recomputeMusicTargets(false);
		}

		const activelyStepping =
			activelyWalking ||
			planarSpeedMps > 0.032 ||
			(isMoving && jointSpeedDegS > 18);
		const walkJustStarted = activelyWalking && !this.#wasActivelyWalking;
		this.#wasActivelyWalking = activelyWalking;

		if (
			this.#enabled &&
			this.#unlocked &&
			this.#footstepsEnabled &&
			this.#sfxVolume > 0.02 &&
			activelyStepping &&
			!NON_STEPPING_ROBOT_MODELS.has(robotModel)
		) {
			const motionNorm = Math.max(
				planarSpeedMps / 0.15,
				jointSpeedDegS / 115,
				activelyWalking ? 0.85 : 0.72,
			);
			const speedNorm = Math.max(0.75, Math.min(1.2, motionNorm));

			const canStartNewBurst = now - this.#lastFrameBurstMs >= 65;
			let sameFrameTapCount = 0;
			for (let i = 0; i < 4; i += 1) {
				const contact = Boolean(footContacts[i]);
				const prev = this.#prevFootContacts[i];
				const lastTap = this.#lastFootTapMs[i] ?? 0;
				if (
					canStartNewBurst &&
					sameFrameTapCount < 2 &&
					contact &&
					!prev &&
					now - lastTap >= 145
				) {
					this.#lastFootTapMs[i] = now;
					this.#lastAnyFootstepMs = now;
					this.#stridePhase = 0;
					const offsetS = sameFrameTapCount * 0.028;
					sameFrameTapCount += 1;
					this.#playFootstepTap(i, robotModel, speedNorm, offsetS);
				}
				this.#prevFootContacts[i] = contact;
			}
			if (sameFrameTapCount > 0) {
				this.#lastFrameBurstMs = now;
			}

			// Immediate first-stride lift cue when initiating locomotion from rest so
			// even brief taps on an arrow key produce responsive footstep feedback.
			if (
				walkJustStarted &&
				sameFrameTapCount === 0 &&
				now - this.#lastAnyFootstepMs >= 150
			) {
				const footIdx = this.#strideToggleIdx % 4;
				this.#strideToggleIdx += 1;
				this.#lastFootTapMs[footIdx] = now;
				this.#lastAnyFootstepMs = now;
				this.#lastFrameBurstMs = now;
				this.#stridePhase = 0;
				this.#playFootstepTap(footIdx, robotModel, speedNorm * 0.88, 0.035);
			} else if (
				sameFrameTapCount === 0 &&
				(activelyWalking || planarSpeedMps > 0.035)
			) {
				// Stride- & joint-cadence fallback for low-clearance native walks,
				// crab strafing, or turning in place where feet skim terrain without
				// breaking MuJoCo contact across a full 10-substep window.
				const strideMeters =
					robotModel === "mecha_george" || robotModel === "mecha_leela"
						? 1.6
						: robotModel === "berkeley_biped" || robotModel === "barkour_vb"
							? 0.28
							: robotModel === "solo12" ||
									robotModel === "toddlerbot" ||
									robotModel === "robotis_op3"
								? 0.14
								: robotModel === "v3"
									? 0.06
									: robotModel === "v1"
										? 0.034
										: 0.04;
				const jointCycleDeg = 16;
				this.#stridePhase +=
					planarStepMeters / strideMeters +
					(activelyWalking
						? Math.max(0, meanJointDeltaDeg) / jointCycleDeg
						: 0);
				const minCadenceMs =
					robotModel === "mecha_george" || robotModel === "mecha_leela"
						? 460
						: robotModel === "v3"
							? 245
							: 205;
				if (
					this.#stridePhase >= 1.0 &&
					now - this.#lastAnyFootstepMs >= minCadenceMs
				) {
					this.#stridePhase = 0;
					this.#lastAnyFootstepMs = now;
					this.#lastFrameBurstMs = now;
					const footIdx = this.#strideToggleIdx % 4;
					this.#strideToggleIdx += 1;
					this.#lastFootTapMs[footIdx] = now;
					this.#playFootstepTap(footIdx, robotModel, speedNorm * 0.92, 0);
				}
			}
		} else {
			this.#stridePhase = 0;
			for (let i = 0; i < 4; i += 1) {
				this.#prevFootContacts[i] = Boolean(footContacts[i]);
			}
		}
	}

	playSystemSfx(id: SystemSfxId): void {
		if (this.#disposed || !this.#enabled || this.#sfxVolume <= 0.005) {
			return;
		}
		const nowMs = performance.now();
		const cooldownKey = `sys:${id}`;
		const last =
			this.#sfxLastPlayedMs.get(cooldownKey) ?? Number.NEGATIVE_INFINITY;
		const cooldown = id === "message-in" || id === "message-out" ? 90 : 70;
		if (nowMs - last < cooldown) {
			return;
		}
		this.#sfxLastPlayedMs.set(cooldownKey, nowMs);

		const ctx = this.#ensureContext();
		if (!ctx || !this.#sfxMasterGain) {
			return;
		}
		if (ctx.state === "suspended") {
			void ctx
				.resume()
				.then(() => {
					if (!this.#disposed && ctx.state === "running") {
						this.#markContextRunning();
						this.#synthesizeSystemSfx(ctx, id);
					}
				})
				.catch(() => {});
			return;
		}
		this.#markContextRunning();
		this.#synthesizeSystemSfx(ctx, id);
	}

	playSfx(id: WorldSfxId): void {
		if (this.#disposed || !this.#enabled || this.#sfxVolume <= 0.005) {
			return;
		}
		const def = WORLD_SFX_CATALOG[id];
		if (!def) {
			return;
		}
		const now = performance.now();
		const last = this.#sfxLastPlayedMs.get(id) ?? Number.NEGATIVE_INFINITY;
		if (def.cooldownMs && now - last < def.cooldownMs) {
			return;
		}
		this.#sfxLastPlayedMs.set(id, now);

		const ctx = this.#ensureContext();
		if (!ctx || !this.#sfxMasterGain) {
			return;
		}
		const resolvedSrc = versionedAssetUrl(def.src);
		const cached = this.#sfxBufferCache.get(resolvedSrc);
		if (ctx.state === "suspended") {
			void ctx
				.resume()
				.then(() => {
					if (!this.#disposed && ctx.state === "running") {
						this.#markContextRunning();
					}
				})
				.catch(() => {});
		} else {
			this.#markContextRunning();
			if (!cached) {
				this.#playTactileUiTransient(ctx, id);
			}
		}

		if (cached && ctx.state === "running") {
			this.#triggerBuffer(ctx, cached, def);
			return;
		}
		void this.#loadSfxBuffer(ctx, resolvedSrc).then((buf) => {
			if (!buf || this.#disposed || !this.#enabled || ctx.state !== "running") {
				return;
			}
			this.#triggerBuffer(ctx, buf, def);
		});
	}

	playServoClick(pinned: boolean): void {
		if (this.#disposed || !this.#enabled || this.#sfxVolume <= 0.005) {
			return;
		}
		const ctx = this.#ensureContext();
		if (!ctx || !this.#sfxMasterGain || ctx.state !== "running") {
			return;
		}
		const now = ctx.currentTime;
		const osc = ctx.createOscillator();
		const gain = ctx.createGain();
		osc.type = "sine";
		osc.frequency.setValueAtTime(pinned ? 460 : 620, now);
		osc.frequency.exponentialRampToValueAtTime(pinned ? 240 : 820, now + 0.05);
		gain.gain.setValueAtTime(0.0001, now);
		gain.gain.linearRampToValueAtTime(0.08, now + 0.005);
		gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.06);
		osc.connect(gain);
		gain.connect(this.#sfxMasterGain);
		osc.start(now);
		osc.stop(now + 0.065);
	}

	dispose(): void {
		if (this.#disposed) {
			return;
		}
		this.#disposed = true;
		if (this.#fadeTimer !== undefined) {
			window.clearInterval(this.#fadeTimer);
			this.#fadeTimer = undefined;
		}
		this.#stopAmbienceRig();
		for (const ch of this.#channels.values()) {
			ch.element.pause();
			ch.element.removeAttribute("src");
			ch.element.load();
		}
		this.#channels.clear();
		this.#sfxBufferCache.clear();
		this.#sfxInFlight.clear();
		if (this.#audioCtx) {
			void this.#audioCtx.close().catch(() => {});
			this.#audioCtx = undefined;
		}
		this.#sfxMasterGain = undefined;
		this.#ambienceBusGain = undefined;
	}

	// ---- Internals ----

	#markContextRunning(): void {
		const wasUnlocked = this.#unlocked;
		this.#unlocked = true;
		this.#syncAmbienceRig();
		if (!wasUnlocked) {
			this.#recomputeMusicTargets(false);
			this.#notify();
		}
	}

	#ensureContext(): AudioContext | undefined {
		if (this.#audioCtx) {
			return this.#audioCtx;
		}
		if (typeof AudioContext === "undefined") {
			return undefined;
		}
		const ctx = new AudioContext();
		const sfxMaster = ctx.createGain();
		sfxMaster.gain.value = this.#sfxVolume;
		sfxMaster.connect(ctx.destination);

		const ambBus = ctx.createGain();
		ambBus.gain.value = this.#effectiveAmbienceGain();
		ambBus.connect(ctx.destination);

		ctx.onstatechange = () => {
			if (this.#disposed) {
				return;
			}
			const running = ctx.state === "running";
			if (running) {
				this.#markContextRunning();
			}
		};

		this.#audioCtx = ctx;
		this.#sfxMasterGain = sfxMaster;
		this.#ambienceBusGain = ambBus;
		return ctx;
	}

	#effectiveAmbienceGain(): number {
		if (!this.#enabled) {
			return 0;
		}
		const duck = this.#duckedByRobotSpeech ? 0.35 : 1.0;
		return clamp01(this.#ambienceVolume * duck);
	}

	#updateAmbienceGain(): void {
		if (!this.#ambienceBusGain || !this.#audioCtx) {
			return;
		}
		const target = this.#effectiveAmbienceGain();
		const now = this.#audioCtx.currentTime;
		this.#ambienceBusGain.gain.cancelScheduledValues(now);
		this.#ambienceBusGain.gain.setTargetAtTime(target, now, 0.08);
	}

	#ensurePinkNoiseLoop(ctx: AudioContext): AudioBuffer {
		if (this.#pinkNoiseLoopBuffer) {
			return this.#pinkNoiseLoopBuffer;
		}
		const seconds = 4;
		const len = Math.max(1, Math.floor(ctx.sampleRate * seconds));
		const buf = ctx.createBuffer(2, len, ctx.sampleRate);
		for (let ch = 0; ch < 2; ch += 1) {
			const out = buf.getChannelData(ch);
			let b0 = 0;
			let b1 = 0;
			let b2 = 0;
			let b3 = 0;
			let b4 = 0;
			let b5 = 0;
			let b6 = 0;
			for (let i = 0; i < len; i += 1) {
				const white = Math.random() * 2 - 1;
				b0 = 0.99886 * b0 + white * 0.0555179;
				b1 = 0.99332 * b1 + white * 0.0750759;
				b2 = 0.969 * b2 + white * 0.153852;
				b3 = 0.8665 * b3 + white * 0.3104856;
				b4 = 0.55 * b4 + white * 0.5329522;
				b5 = -0.7616 * b5 - white * 0.016898;
				const pink = (b0 + b1 + b2 + b3 + b4 + b5 + b6 + white * 0.5362) * 0.08;
				b6 = white * 0.115926;
				// Smooth crossfade envelope near loop seam to avoid any click
				const edgeSamples = Math.floor(ctx.sampleRate * 0.08);
				let fade = 1;
				if (i < edgeSamples) {
					fade = i / edgeSamples;
				} else if (i > len - edgeSamples) {
					fade = (len - i) / edgeSamples;
				}
				out[i] = pink * fade;
			}
		}
		this.#pinkNoiseLoopBuffer = buf;
		return buf;
	}

	#stopAmbienceRig(): void {
		const rig = this.#ambienceRig;
		if (!rig) {
			return;
		}
		this.#ambienceRig = undefined;
		for (const timer of rig.extraTimers) {
			window.clearInterval(timer);
		}
		for (const src of rig.sources) {
			try {
				src.stop();
			} catch {
				// ignore
			}
			try {
				src.disconnect();
			} catch {
				// ignore
			}
		}
		try {
			rig.masterGain.disconnect();
		} catch {
			// ignore
		}
	}

	#syncAmbienceRig(): void {
		const desiredProfile = this.#activeLevelAudio?.ambientProfile ?? "lab-hum";
		const shouldRun =
			!this.#disposed &&
			this.#enabled &&
			this.#unlocked &&
			this.#ambienceVolume > 0.005 &&
			this.#audioCtx?.state === "running";

		if (!shouldRun) {
			this.#stopAmbienceRig();
			return;
		}
		if (this.#ambienceRig?.profile === desiredProfile) {
			this.#updateAmbienceGain();
			return;
		}

		this.#stopAmbienceRig();
		const ctx = this.#audioCtx;
		const bus = this.#ambienceBusGain;
		if (!ctx || !bus) {
			return;
		}
		this.#updateAmbienceGain();

		const rigGain = ctx.createGain();
		const now = ctx.currentTime;
		rigGain.gain.setValueAtTime(0.0001, now);
		rigGain.gain.linearRampToValueAtTime(1.0, now + 0.6);
		rigGain.connect(bus);

		const sources: AudioScheduledSourceNode[] = [];
		const extraTimers: number[] = [];

		// Filtered pink-noise environmental bed
		const noiseSrc = ctx.createBufferSource();
		noiseSrc.buffer = this.#ensurePinkNoiseLoop(ctx);
		noiseSrc.loop = true;

		const filter = ctx.createBiquadFilter();
		const noiseGain = ctx.createGain();

		const lfo = ctx.createOscillator();
		const lfoDepth = ctx.createGain();
		lfo.type = "sine";

		switch (desiredProfile) {
			case "lab-hum": {
				filter.type = "lowpass";
				filter.frequency.value = 310;
				filter.Q.value = 0.8;
				noiseGain.gain.value = 0.14;
				lfo.frequency.value = 0.07;
				lfoDepth.gain.value = 45;

				// Subtle clean ventilation / test-bench harmonic hum
				const hum = ctx.createOscillator();
				const humGain = ctx.createGain();
				hum.type = "sine";
				hum.frequency.value = 118;
				humGain.gain.value = 0.012;
				hum.connect(humGain);
				humGain.connect(rigGain);
				hum.start(now);
				sources.push(hum);
				break;
			}
			case "canyon-wind": {
				filter.type = "bandpass";
				filter.frequency.value = 440;
				filter.Q.value = 1.65;
				noiseGain.gain.value = 0.2;
				lfo.frequency.value = 0.12;
				lfoDepth.gain.value = 180;
				break;
			}
			case "mars-wind": {
				// Thin CO2 Martian atmosphere (0.02 kg/m^3) attenuates >250 Hz strongly,
				// leaving the signature low, hollow SuperCam microphone dust-wind roar.
				filter.type = "bandpass";
				filter.frequency.value = 195;
				filter.Q.value = 1.85;
				noiseGain.gain.value = 0.24;
				lfo.frequency.value = 0.085;
				lfoDepth.gain.value = 82;

				const subGust = ctx.createOscillator();
				const subGain = ctx.createGain();
				subGust.type = "sine";
				subGust.frequency.value = 54;
				subGain.gain.value = 0.011;
				subGust.connect(subGain);
				subGain.connect(rigGain);
				subGust.start(now);
				sources.push(subGust);
				break;
			}
			case "moor-wind": {
				filter.type = "bandpass";
				filter.frequency.value = 290;
				filter.Q.value = 2.4;
				noiseGain.gain.value = 0.22;
				lfo.frequency.value = 0.09;
				lfoDepth.gain.value = 120;
				break;
			}
			case "ruins-fire": {
				filter.type = "lowpass";
				filter.frequency.value = 420;
				filter.Q.value = 0.9;
				noiseGain.gain.value = 0.18;
				lfo.frequency.value = 0.15;
				lfoDepth.gain.value = 95;

				// Gentle distant fire-crackle impulses
				const crackleTimer = window.setInterval(() => {
					if (
						this.#disposed ||
						!this.#enabled ||
						ctx.state !== "running" ||
						this.#ambienceVolume <= 0.01
					) {
						return;
					}
					if (Math.random() < 0.6) {
						this.#playFireCracklePop(ctx, rigGain);
					}
				}, 260);
				extraTimers.push(crackleTimer);
				break;
			}
			case "hull-drone": {
				filter.type = "lowpass";
				filter.frequency.value = 240;
				filter.Q.value = 1.2;
				noiseGain.gain.value = 0.16;
				lfo.frequency.value = 0.06;
				lfoDepth.gain.value = 45;

				const drone = ctx.createOscillator();
				const droneGain = ctx.createGain();
				drone.type = "triangle";
				drone.frequency.value = 62;
				droneGain.gain.value = 0.02;
				drone.connect(droneGain);
				droneGain.connect(rigGain);
				drone.start(now);
				sources.push(drone);
				break;
			}
			case "astral-room": {
				filter.type = "bandpass";
				filter.frequency.value = 620;
				filter.Q.value = 2.0;
				noiseGain.gain.value = 0.14;
				lfo.frequency.value = 0.08;
				lfoDepth.gain.value = 110;

				const pad = ctx.createOscillator();
				const padGain = ctx.createGain();
				pad.type = "sine";
				pad.frequency.value = 264;
				padGain.gain.value = 0.01;
				pad.connect(padGain);
				padGain.connect(rigGain);
				pad.start(now);
				sources.push(pad);
				break;
			}
			default: {
				// coastal-breeze / forest-breeze / meadow-wind
				filter.type = "bandpass";
				filter.frequency.value = 520;
				filter.Q.value = 1.25;
				noiseGain.gain.value = 0.18;
				lfo.frequency.value = 0.11;
				lfoDepth.gain.value = 150;
				break;
			}
		}

		lfo.connect(lfoDepth);
		lfoDepth.connect(filter.frequency);
		noiseSrc.connect(filter);
		filter.connect(noiseGain);
		noiseGain.connect(rigGain);

		noiseSrc.start(now);
		lfo.start(now);
		sources.push(noiseSrc, lfo);

		this.#ambienceRig = {
			profile: desiredProfile,
			masterGain: rigGain,
			sources,
			extraTimers,
		};
	}

	#playFireCracklePop(ctx: AudioContext, destination: AudioNode): void {
		const buf = this.#ensureStepNoiseBuffer(ctx);
		const now = ctx.currentTime;
		const src = ctx.createBufferSource();
		src.buffer = buf;
		src.playbackRate.value = 1.2 + Math.random() * 1.4;

		const bp = ctx.createBiquadFilter();
		bp.type = "bandpass";
		bp.frequency.value = 1500 + Math.random() * 1800;
		bp.Q.value = 2.8;

		const g = ctx.createGain();
		const peak = 0.024 + Math.random() * 0.036;
		g.gain.setValueAtTime(peak, now);
		g.gain.exponentialRampToValueAtTime(0.0001, now + 0.026);

		src.connect(bp);
		bp.connect(g);
		g.connect(destination);
		src.start(now);
		src.stop(now + 0.032);
	}

	#ensureStepNoiseBuffer(ctx: AudioContext): AudioBuffer {
		if (this.#stepNoiseBuffer) {
			return this.#stepNoiseBuffer;
		}
		// Full-energy broadband transient burst (no pre-baked exponential decay so
		// filter + GainNode envelopes retain full acoustic punch above 250 Hz).
		const len = Math.max(1, Math.floor(ctx.sampleRate * 0.1));
		const buf = ctx.createBuffer(1, len, ctx.sampleRate);
		const data = buf.getChannelData(0);
		const fadeIn = Math.max(1, Math.floor(ctx.sampleRate * 0.001));
		const fadeOut = Math.max(1, Math.floor(ctx.sampleRate * 0.01));
		for (let i = 0; i < len; i += 1) {
			let env = 1;
			if (i < fadeIn) {
				env = i / fadeIn;
			} else if (i > len - fadeOut) {
				env = (len - i) / fadeOut;
			}
			data[i] = (Math.random() * 2 - 1) * env;
		}
		this.#stepNoiseBuffer = buf;
		return buf;
	}

	#playFootstepTap(
		footIndex: number,
		robotModel: RobotModelId,
		speedNorm: number,
		startOffsetS = 0,
	): void {
		const ctx = this.#ensureContext();
		if (!ctx || !this.#sfxMasterGain) {
			return;
		}
		let t0 = ctx.currentTime + Math.max(0, startOffsetS);
		if (ctx.state === "suspended") {
			if (!this.#enabled || !this.#unlocked) {
				return;
			}
			void ctx
				.resume()
				.then(() => {
					if (!this.#disposed && ctx.state === "running") {
						this.#markContextRunning();
					}
				})
				.catch(() => {});
			t0 += 0.015;
		} else if (ctx.state !== "running") {
			return;
		}

		const surface = this.#activeLevelAudio?.surfaceAcoustic ?? "metal";
		const velScale = Math.max(0.75, Math.min(1.2, speedNorm));

		// Subtle left/right stereo placement per leg
		const outNode: AudioNode = (() => {
			if (typeof ctx.createStereoPanner === "function") {
				const panner = ctx.createStereoPanner();
				// RL(0)=left, RR(1)=right, FL(2)=left, FR(3)=right
				panner.pan.value = footIndex % 2 === 0 ? -0.22 : 0.22;
				panner.connect(this.#sfxMasterGain);
				return panner;
			}
			return this.#sfxMasterGain;
		})();

		const jitter = 0.93 + Math.random() * 0.14;
		const massKg = getRobotModelDescriptor(robotModel).massKg;
		const modelPitch =
			massKg > 1000
				? 0.36
				: massKg > 10
					? 0.62
					: robotModel === "v3"
						? 0.76
						: robotModel === "v1"
							? 1.18
							: 1.0;
		const modelWeight =
			massKg > 1000
				? 2.2
				: massKg > 10
					? 1.38
					: robotModel === "v3"
						? 1.18
						: robotModel === "v1"
							? 0.88
							: 1.0;

		// 1a. Subtle chassis weight thud (76-190 Hz, gentle 20ms resonator decay)
		const thudOsc = ctx.createOscillator();
		const thudGain = ctx.createGain();
		thudOsc.type = "triangle";
		thudOsc.frequency.setValueAtTime(190 * modelPitch * jitter, t0);
		thudOsc.frequency.exponentialRampToValueAtTime(76 * modelPitch, t0 + 0.058);

		const thudPeak = clamp01(0.088 * modelWeight * velScale);
		thudGain.gain.setValueAtTime(0.0001, t0);
		thudGain.gain.linearRampToValueAtTime(thudPeak, t0 + 0.003);
		thudGain.gain.setTargetAtTime(0.0001, t0 + 0.003, 0.02);
		thudOsc.connect(thudGain);
		thudGain.connect(outNode);
		thudOsc.start(t0);
		thudOsc.stop(t0 + 0.085);

		// 1b. Light polymer sole tap (160-395 Hz) — audible on laptop & monitor
		// speakers while remaining gentle and unobtrusive during continuous walking.
		const knockOsc = ctx.createOscillator();
		const knockGain = ctx.createGain();
		knockOsc.type = "sine";
		const knockTop =
			(surface === "meadow" ? 290 : surface === "stone" ? 415 : 385) *
			modelPitch *
			jitter;
		knockOsc.frequency.setValueAtTime(knockTop, t0);
		knockOsc.frequency.exponentialRampToValueAtTime(
			160 * modelPitch,
			t0 + 0.036,
		);

		const knockPeak = clamp01(
			(surface === "meadow" ? 0.058 : 0.082) * modelWeight * velScale,
		);
		knockGain.gain.setValueAtTime(0.0001, t0);
		knockGain.gain.linearRampToValueAtTime(knockPeak, t0 + 0.0025);
		knockGain.gain.setTargetAtTime(0.0001, t0 + 0.0025, 0.014);
		knockOsc.connect(knockGain);
		knockGain.connect(outNode);
		knockOsc.start(t0);
		knockOsc.stop(t0 + 0.068);

		// 2. Soft surface contact texture (metal deck / stone / rubble / meadow)
		const noiseSrc = ctx.createBufferSource();
		noiseSrc.buffer = this.#ensureStepNoiseBuffer(ctx);
		noiseSrc.playbackRate.value = modelPitch * jitter;

		const filter = ctx.createBiquadFilter();
		let texPeak = 0.115 * velScale;
		let texTau = 0.015;
		if (surface === "meadow") {
			filter.type = "lowpass";
			filter.frequency.value = 760 * jitter;
			filter.Q.value = 0.8;
			texPeak = 0.075 * velScale;
			texTau = 0.018;
		} else if (surface === "stone") {
			filter.type = "bandpass";
			filter.frequency.value = 960 * jitter;
			filter.Q.value = 1.05;
			texPeak = 0.118 * velScale;
			texTau = 0.014;
		} else if (surface === "rubble") {
			filter.type = "bandpass";
			filter.frequency.value = 1120 * jitter;
			filter.Q.value = 0.9;
			texPeak = 0.13 * velScale;
			texTau = 0.019;
		} else {
			// metal lab deck
			filter.type = "bandpass";
			filter.frequency.value = 1040 * jitter;
			filter.Q.value = 1.05;
			texPeak = 0.112 * velScale;
			texTau = 0.015;
		}

		const texGain = ctx.createGain();
		texGain.gain.setValueAtTime(0.0001, t0);
		texGain.gain.linearRampToValueAtTime(clamp01(texPeak), t0 + 0.0025);
		texGain.gain.setTargetAtTime(0.0001, t0 + 0.0025, texTau);
		noiseSrc.connect(filter);
		filter.connect(texGain);
		texGain.connect(outNode);
		noiseSrc.start(t0);
		noiseSrc.stop(t0 + 0.075);

		// 3. Whisper-quiet linkage articulation cue
		const servoOsc = ctx.createOscillator();
		const servoGain = ctx.createGain();
		servoOsc.type = "sine";
		const servoBase = (footIndex < 2 ? 300 : 330) * modelPitch * jitter;
		servoOsc.frequency.setValueAtTime(servoBase, t0);
		servoOsc.frequency.linearRampToValueAtTime(servoBase * 1.1, t0 + 0.028);
		servoGain.gain.setValueAtTime(0.0001, t0);
		servoGain.gain.linearRampToValueAtTime(0.014 * velScale, t0 + 0.004);
		servoGain.gain.setTargetAtTime(0.0001, t0 + 0.004, 0.01);
		servoOsc.connect(servoGain);
		servoGain.connect(outNode);
		servoOsc.start(t0);
		servoOsc.stop(t0 + 0.044);
	}

	#synthesizeSystemSfx(ctx: AudioContext, id: SystemSfxId): void {
		const dest = this.#sfxMasterGain;
		if (!dest) {
			return;
		}
		const now = ctx.currentTime;

		const tone = (
			type: OscillatorType,
			freqStart: number,
			freqEnd: number,
			startOffset: number,
			duration: number,
			peakGain: number,
		) => {
			const osc = ctx.createOscillator();
			const g = ctx.createGain();
			osc.type = type;
			const t0 = now + startOffset;
			osc.frequency.setValueAtTime(freqStart, t0);
			if (freqEnd !== freqStart) {
				osc.frequency.exponentialRampToValueAtTime(
					Math.max(20, freqEnd),
					t0 + duration,
				);
			}
			g.gain.setValueAtTime(0.0001, t0);
			g.gain.linearRampToValueAtTime(clamp01(peakGain), t0 + 0.008);
			g.gain.exponentialRampToValueAtTime(0.0001, t0 + duration);
			osc.connect(g);
			g.connect(dest);
			osc.start(t0);
			osc.stop(t0 + duration + 0.01);
		};

		switch (id) {
			case "message-in":
				// Warm, polite two-note chime (D5 -> A5) balanced with room mix
				tone("sine", 587.33, 587.33, 0, 0.13, 0.12);
				tone("sine", 880.0, 880.0, 0.072, 0.2, 0.135);
				tone("sine", 1760.0, 1760.0, 0.072, 0.12, 0.024);
				break;
			case "message-out":
				// Subtle soft outgoing pop
				tone("sine", 420, 523.25, 0, 0.075, 0.075);
				break;
			case "mic-on":
				tone("sine", 493.88, 659.25, 0, 0.09, 0.095);
				break;
			case "mic-off":
				tone("sine", 659.25, 493.88, 0, 0.09, 0.085);
				break;
			case "snap": {
				// Subtle mechanical camera shutter click
				const noise = ctx.createBufferSource();
				noise.buffer = this.#ensureStepNoiseBuffer(ctx);
				noise.playbackRate.value = 1.8;
				const bp = ctx.createBiquadFilter();
				bp.type = "bandpass";
				bp.frequency.value = 2100;
				bp.Q.value = 1.4;
				const g = ctx.createGain();
				g.gain.setValueAtTime(0.11, now);
				g.gain.exponentialRampToValueAtTime(0.0001, now + 0.034);
				noise.connect(bp);
				bp.connect(g);
				g.connect(dest);
				noise.start(now);
				noise.stop(now + 0.04);
				tone("sine", 1120, 780, 0.036, 0.04, 0.065);
				break;
			}
			case "link-up":
				tone("sine", 523.25, 523.25, 0, 0.085, 0.09);
				tone("sine", 659.25, 659.25, 0.065, 0.085, 0.1);
				tone("sine", 783.99, 783.99, 0.13, 0.17, 0.115);
				break;
			case "link-down":
				tone("sine", 659.25, 659.25, 0, 0.085, 0.09);
				tone("sine", 493.88, 392.0, 0.07, 0.16, 0.095);
				break;
			case "estop":
				// Soft damped mechanical relay drop
				tone("triangle", 230, 88, 0, 0.12, 0.1);
				tone("sine", 165, 68, 0.035, 0.12, 0.085);
				break;
			case "achievement":
				tone("sine", 523.25, 523.25, 0, 0.11, 0.1);
				tone("sine", 659.25, 659.25, 0.075, 0.11, 0.11);
				tone("sine", 783.99, 783.99, 0.15, 0.13, 0.12);
				tone("sine", 1046.5, 1046.5, 0.225, 0.26, 0.13);
				break;
			case "short-circuit":
				tone("triangle", 580, 130, 0, 0.18, 0.12);
				tone("sine", 390, 92, 0.045, 0.18, 0.095);
				this.#playFireCracklePop(ctx, dest);
				break;
		}
	}

	#playTactileUiTransient(ctx: AudioContext, id: WorldSfxId): void {
		const dest = this.#sfxMasterGain;
		if (!dest) {
			return;
		}
		const now = ctx.currentTime;
		const osc = ctx.createOscillator();
		const g = ctx.createGain();
		osc.type = "sine";
		let f0 = 580;
		let f1 = 680;
		let dur = 0.028;
		let peak = 0.045;
		if (id === "open" || id === "portal-reveal") {
			f0 = 480;
			f1 = 690;
			dur = 0.042;
			peak = 0.055;
		} else if (id === "back") {
			f0 = 560;
			f1 = 450;
			dur = 0.034;
			peak = 0.045;
		} else if (id === "sweep") {
			f0 = 440;
			f1 = 600;
			dur = 0.036;
			peak = 0.04;
		} else if (id === "portal-impact") {
			f0 = 175;
			f1 = 64;
			dur = 0.075;
			peak = 0.1;
		}
		osc.frequency.setValueAtTime(f0, now);
		osc.frequency.exponentialRampToValueAtTime(f1, now + dur);
		g.gain.setValueAtTime(0.0001, now);
		g.gain.linearRampToValueAtTime(peak, now + 0.004);
		g.gain.exponentialRampToValueAtTime(0.0001, now + dur);
		osc.connect(g);
		g.connect(dest);
		osc.start(now);
		osc.stop(now + dur + 0.008);
	}

	#loadSfxBuffer(
		ctx: AudioContext,
		src: string,
	): Promise<AudioBuffer | undefined> {
		const existing = this.#sfxInFlight.get(src);
		if (existing) {
			return existing;
		}
		const promise = fetch(src)
			.then((res) => (res.ok ? res.arrayBuffer() : undefined))
			.then((buf) => (buf ? ctx.decodeAudioData(buf.slice(0)) : undefined))
			.then((decoded) => {
				if (decoded) {
					this.#sfxBufferCache.set(src, decoded);
				}
				return decoded;
			})
			.catch(() => undefined)
			.finally(() => {
				this.#sfxInFlight.delete(src);
			});
		this.#sfxInFlight.set(src, promise);
		return promise;
	}

	#triggerBuffer(ctx: AudioContext, buffer: AudioBuffer, def: SfxDef): void {
		if (!this.#sfxMasterGain) {
			return;
		}
		const now = ctx.currentTime;
		const source = ctx.createBufferSource();
		source.buffer = buffer;
		const baseRate = def.rate ?? 1;
		const jitter = def.rateJitter
			? (Math.random() * 2 - 1) * def.rateJitter
			: 0;
		const rate = Math.max(0.5, Math.min(2, baseRate + jitter));
		source.playbackRate.value = rate;

		const gain = ctx.createGain();
		const peak = clamp01(def.volume);
		gain.gain.setValueAtTime(peak, now);
		if (def.maxDurationS && def.maxDurationS > 0.03) {
			const fadeStart = Math.max(0.015, def.maxDurationS * 0.55);
			gain.gain.setValueAtTime(peak, now + fadeStart);
			gain.gain.exponentialRampToValueAtTime(0.0001, now + def.maxDurationS);
			source.connect(gain);
			gain.connect(this.#sfxMasterGain);
			source.start(now);
			source.stop(now + def.maxDurationS + 0.01);
			return;
		}
		source.connect(gain);
		gain.connect(this.#sfxMasterGain);
		source.start(now);
	}

	#ensureMusicChannel(src: string, label: string): MusicChannel {
		const existing = this.#channels.get(src);
		if (existing) {
			return existing;
		}
		const element = new Audio();
		element.src = versionedAssetUrl(src);
		element.loop = true;
		element.preload = "auto";
		element.volume = 0;
		const channel: MusicChannel = {
			src,
			label,
			element,
			currentVolume: 0,
			targetVolume: 0,
			playRequested: false,
		};
		this.#channels.set(src, channel);
		return channel;
	}

	#startChannelPlaybackNow(ch: MusicChannel): void {
		if (ch.targetVolume <= 0.002 || !ch.element.paused || ch.playRequested) {
			return;
		}
		ch.playRequested = true;
		void ch.element
			.play()
			.then(() => {
				ch.playRequested = false;
				this.#markContextRunning();
				this.#notify();
			})
			.catch(() => {
				ch.playRequested = false;
			});
	}

	#recomputeMusicTargets(fromUserGesture = false): void {
		for (const ch of this.#channels.values()) {
			ch.targetVolume = 0;
		}

		const spec = this.#activeLevelAudio;
		if (
			!spec ||
			!this.#enabled ||
			(!this.#unlocked && !fromUserGesture) ||
			this.#musicVolume <= 0.002
		) {
			this.#ensureFadeLoop();
			return;
		}

		const duck = this.#duckedByRobotSpeech ? 0.35 : 1.0;
		const masterScale = this.#musicVolume * duck;

		let dominantLabel = spec.label;
		let dominantWeight = 0;
		let regionInfluenceSum = 0;

		if (spec.regions && spec.regions.length > 0) {
			const [rx, , rz] = this.#lastRobotPosThree;
			for (const region of spec.regions) {
				const dist = Math.hypot(
					rx - region.posThree[0],
					rz - region.posThree[2],
				);
				let influence = 0;
				if (dist <= region.radius) {
					influence = 1;
				} else if (dist < region.radius + region.falloff) {
					influence =
						1 - (dist - region.radius) / Math.max(0.1, region.falloff);
				}
				if (influence > 0.02) {
					const ch = this.#ensureMusicChannel(region.track, region.label);
					const vol = clamp01(region.volume * influence * masterScale);
					ch.targetVolume = Math.max(ch.targetVolume, vol);
					if (fromUserGesture) {
						this.#startChannelPlaybackNow(ch);
					}
					regionInfluenceSum = Math.min(1, regionInfluenceSum + influence);
					if (influence > dominantWeight) {
						dominantWeight = influence;
						dominantLabel = region.label;
					}
				}
			}
		}

		const baseWeight = Math.max(0.22, 1 - regionInfluenceSum * 0.78);
		const baseChannel = this.#ensureMusicChannel(spec.track, spec.label);
		baseChannel.targetVolume = Math.max(
			baseChannel.targetVolume,
			clamp01(spec.volume * baseWeight * masterScale),
		);
		if (fromUserGesture) {
			this.#startChannelPlaybackNow(baseChannel);
		}

		if (dominantLabel !== this.#activeTrackLabel) {
			this.#activeTrackLabel = dominantLabel;
			this.#notify();
		}

		this.#ensureFadeLoop();
	}

	#ensureFadeLoop(): void {
		if (
			this.#fadeTimer !== undefined ||
			this.#disposed ||
			typeof window === "undefined" ||
			this.#channels.size === 0
		) {
			return;
		}
		this.#fadeTimer = window.setInterval(() => {
			this.#stepMusicFades();
		}, 50);
		this.#stepMusicFades();
	}

	#stepMusicFades(): void {
		let anyActive = false;
		let playingChanged = false;
		const step = 0.025;

		for (const [src, ch] of this.#channels) {
			const wasPlaying = !ch.element.paused && ch.currentVolume > 0.004;
			if (ch.targetVolume > 0.002 && ch.element.paused && !ch.playRequested) {
				this.#startChannelPlaybackNow(ch);
			}

			const delta = ch.targetVolume - ch.currentVolume;
			if (Math.abs(delta) <= step) {
				ch.currentVolume = ch.targetVolume;
			} else {
				ch.currentVolume += Math.sign(delta) * step;
			}
			ch.element.volume = clamp01(ch.currentVolume);

			if (ch.currentVolume <= 0.002 && ch.targetVolume <= 0.002) {
				if (!ch.element.paused) {
					ch.element.pause();
				}
				const isCurrentLevelTrack =
					this.#activeLevelAudio?.track === src ||
					(this.#activeLevelAudio?.regions?.some((r) => r.track === src) ??
						false);
				if (!isCurrentLevelTrack) {
					ch.element.removeAttribute("src");
					ch.element.load();
					this.#channels.delete(src);
				}
			} else if (Math.abs(ch.targetVolume - ch.currentVolume) > 0.001) {
				anyActive = true;
			}

			const isPlayingNow = !ch.element.paused && ch.currentVolume > 0.004;
			if (isPlayingNow !== wasPlaying) {
				playingChanged = true;
			}
		}

		if (playingChanged) {
			this.#notify();
		}
		if (!anyActive && this.#fadeTimer !== undefined) {
			window.clearInterval(this.#fadeTimer);
			this.#fadeTimer = undefined;
		}
	}

	#loadPrefs(): void {
		if (typeof window === "undefined") {
			return;
		}
		try {
			const raw = window.localStorage.getItem(STORAGE_KEY);
			if (!raw) {
				const nav = navigator as Navigator & {
					connection?: { saveData?: boolean };
				};
				if (nav.connection?.saveData) {
					this.#enabled = false;
				}
				return;
			}
			const parsed = JSON.parse(raw) as PersistedAudioPrefs;
			if (typeof parsed.enabled === "boolean") {
				this.#enabled = parsed.enabled;
			}
			if (typeof parsed.musicVolume === "number") {
				this.#musicVolume = clamp01(parsed.musicVolume);
			}
			if (typeof parsed.ambienceVolume === "number") {
				this.#ambienceVolume = clamp01(parsed.ambienceVolume);
			}
			if (typeof parsed.sfxVolume === "number") {
				this.#sfxVolume = clamp01(parsed.sfxVolume);
			}
			if (typeof parsed.footstepsEnabled === "boolean") {
				this.#footstepsEnabled = parsed.footstepsEnabled;
			}
		} catch {
			// Ignore malformed storage entries
		}
	}

	#savePrefs(): void {
		if (typeof window === "undefined") {
			return;
		}
		try {
			const payload: PersistedAudioPrefs = {
				enabled: this.#enabled,
				musicVolume: this.#musicVolume,
				ambienceVolume: this.#ambienceVolume,
				sfxVolume: this.#sfxVolume,
				footstepsEnabled: this.#footstepsEnabled,
			};
			window.localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
		} catch {
			// Ignore storage quota errors
		}
	}

	#notify(): void {
		this.#onStateChange?.();
	}
}
