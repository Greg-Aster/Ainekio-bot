/**
 * Authoritative level interaction, physical challenge, comedic trigger,
 * water/fall hazard, and achievement tracker for simulator.ainek.io.
 *
 * Consumes 50 Hz `RobotTelemetryState` (`rootPosMj`, `dynamicProps`, `robotModel`)
 * from `mujocoWorker.ts` and produces immutable `LevelInteractiveState` snapshots
 * for both the Cockpit HUD and Three.js `LevelSceneBuilder` visual effects.
 */

import type {
	AchievementSuitability,
	DynamicPropPose,
	LevelAchievementView,
	LevelInteractiveState,
	RobotModelId,
	RobotTelemetryState,
	SimulatorBannerToast,
	SimulatorLevelId,
} from "./contracts";

export type InteractionStorageLike = {
	getItem(key: string): string | null;
	setItem(key: string, value: string): void;
};

const ACHIEVEMENTS_STORAGE_KEY = "ainekio.simulator.achievements.v1";
const BANNER_TTL_MS = 5600;

type AchievementDef = {
	readonly id: string;
	readonly levelId: SimulatorLevelId;
	readonly title: string;
	readonly description: string;
	readonly icon: string;
	readonly suitability: AchievementSuitability;
	readonly suitabilityLabel?: string;
	readonly jokeQuote: string;
};

const LEVEL_ACHIEVEMENTS: readonly AchievementDef[] = [
	// ---- Flagship Robotics Lab (v2_lab) ----
	{
		id: "lab_thresholds",
		levelId: "v2_lab",
		title: "Cable Stepper",
		description:
			"Cross all 3 raised yellow/amber cable thresholds (10, 14 & 18 mm) on the Center Speedway.",
		icon: "⚡",
		suitability: "all",
		jokeQuote: "4th-wire servo feedback > human pinky toes in the dark.",
	},
	{
		id: "lab_slalom_cones",
		levelId: "v2_lab",
		title: "Clean Slalom",
		description:
			"Weave around all 4 orange/yellow agility cones and reach the Goal Portal without tipping a cone.",
		icon: "🚧",
		suitability: "all",
		jokeQuote: "Zero cones harmed. DMV road test passed on 4 legs.",
	},
	{
		id: "lab_find_duck",
		levelId: "v2_lab",
		title: "Quack Debugger",
		description:
			"Find and inspect the yellow companion rubber duck in the West Object Garden.",
		icon: "🦆",
		suitability: "all",
		jokeQuote:
			"QUACK! Rubber-duck audit complete: 0 firmware bugs, 12 operator skill issues.",
	},
	{
		id: "lab_elevated_bridge",
		levelId: "v2_lab",
		title: "Bridge Inspector",
		description:
			"Climb onto the +145 mm East Observation Bridge and walk cleanly down the opposite ramp.",
		icon: "🌉",
		suitability: "all",
		jokeQuote: "High ground secured. Everything looks tinier from +145 mm.",
	},
	{
		id: "lab_balance_beam",
		levelId: "v2_lab",
		title: "Tightrope Quadruped",
		description:
			"Walk end-to-end across the narrow 54 cm raised Precision Balance Beam without dropping off.",
		icon: "⚖️",
		suitability: "all",
		jokeQuote: "500 Hz IMU earning its keep — zero wobble.",
	},
	{
		id: "lab_ball_loop",
		levelId: "v2_lab",
		title: "Hoops Prodigy",
		description:
			"Dribble and push the dynamic red ball through the glowing Goal Loop ring in the West Court.",
		icon: "⚽",
		suitability: "all",
		jokeQuote:
			"GOOOAL! Air Bud rulebook says nothing about 12-servo quadrupeds.",
	},
	{
		id: "lab_destroy_humans",
		levelId: "v2_lab",
		title: "Destroy All Humans",
		description:
			"Step on the guarded red DOOMSDAY floor pedal in the South-East bay.",
		icon: "🚨",
		suitability: "all",
		jokeQuote:
			"OOPS! They are so fragile. (Just kidding — button disconnected by OSHA. You weigh 650g.)",
	},
	{
		id: "lab_water_plant",
		levelId: "v2_lab",
		title: "Botanical Assistant",
		description:
			"Tip the teal Watering Can beside the potted ficus to water it — without stepping into the puddle!",
		icon: "🪴",
		suitability: "all",
		jokeQuote: "Ficus hydrated! Watch your paws around that live puddle...",
	},
	{
		id: "lab_short_circuit",
		levelId: "v2_lab",
		title: "Voided the Warranty",
		description:
			"Get wet in the spilled watering puddle or dog bowl, shorting out your IP00 servos & resetting the level.",
		icon: "💥",
		suitability: "all",
		jokeQuote:
			"BZZT! Exposed PCBs + water = instant brick. A bag of rice won't save you!",
	},
	{
		id: "lab_limbo_test",
		levelId: "v2_lab",
		title: "Limbo Champion",
		description:
			"Pass cleanly underneath the 125 mm Limbo Bar without knocking it off its pegs.",
		icon: "📏",
		suitability: "v1-v2-compact",
		suitabilityLabel: "V1 & V2 Only (V3 Too Tall!)",
		jokeQuote: "Cleared 125 mm with style — V3 is watching in towering envy.",
	},
	{
		id: "lab_heavy_push",
		levelId: "v2_lab",
		title: "Bulldozer Torque",
		description:
			"Push the 1.65 kg heavy steel ballast block onto the glowing Load-Cell Pad.",
		icon: "🏗️",
		suitability: "v3-heavyweight",
		suitabilityLabel: "V3 Heavyweight Only (1.65 kg)",
		jokeQuote:
			"2.4 kg of Komatsu attitude! V1 and V2 could push all week and just polish the floor.",
	},
	{
		id: "lab_terrain_summit",
		levelId: "v2_lab",
		title: "King of the Berm",
		description:
			"Conquer the undulating NW Outdoor Terrain Berm & Rock Bed to reach the +180 mm summit ring.",
		icon: "⛰️",
		suitability: "all",
		jokeQuote: "Uneven turf, rocks, and camber — real-world paws approved.",
	},
	{
		id: "lab_maze_plaza",
		levelId: "v2_lab",
		title: "Minotaur Protocol",
		description:
			"Navigate the North Waypoint Maze corridors and reach the glowing Central Prize Plaza.",
		icon: "🧭",
		suitability: "all",
		jokeQuote: "Dead-ends defeated. Prize Plaza claimed.",
	},

	// ---- Sunset Canyon (canyon_sunset) ----
	{
		id: "canyon_eagle_butte",
		levelId: "canyon_sunset",
		title: "Mesa Switchback Climber",
		description:
			"Ascend the 2-stage East slickrock switchbacks to the +0.88 m Eagle Butte summit.",
		icon: "🏜️",
		suitability: "all",
		jokeQuote: "Car-commercial hero shot unlocked — cue dramatic canyon drone!",
	},
	{
		id: "canyon_sky_arch",
		levelId: "canyon_sunset",
		title: "Sky-Arch Daredevil",
		description:
			"Cross the narrow Natural Sandstone Sky-Arch over the -6.8 m chasm to Sun-Crystal Island.",
		icon: "🌈",
		suitability: "all",
		jokeQuote: "Don't look down. Seriously, your chin camera is pointed down.",
	},
	{
		id: "canyon_rockfall",
		levelId: "canyon_sunset",
		title: "Gravity Experiment",
		description:
			"Nudge the balanced sandstone boulder on the rim overlook into the canyon abyss.",
		icon: "🪨",
		suitability: "all",
		jokeQuote: "TIMBERRR! Cat instinct confirmed inside quadruped weights.",
	},

	// ---- Burning Ruined City (ruined_city) ----
	{
		id: "ruins_overpass",
		levelId: "ruined_city",
		title: "Pancaked Overpass",
		description:
			"Climb the buckled concrete ramp onto the +0.48 m collapsed highway overpass deck.",
		icon: "🛣️",
		suitability: "all",
		jokeQuote: "Morning commute still faster than the 405.",
	},
	{
		id: "ruins_triage",
		levelId: "ruined_city",
		title: "USAR First Responder",
		description:
			"Traverse the tilted rubble slabs inside the breached factory to reach the Survivor Triage Beacon.",
		icon: "🚑",
		suitability: "all",
		jokeQuote: "Survivor located! Sending reassuring LED blinkies.",
	},
	{
		id: "ruins_helipad",
		levelId: "ruined_city",
		title: "Crater I-Beam Extraction",
		description:
			"Cross the Twin-Girder I-Beam Rescue Bridge over the blast crater to Helipad H-01.",
		icon: "🚁",
		suitability: "all",
		jokeQuote: "Get to da choppa! (Assuming da choppa has a USB-C charger.)",
	},
	{
		id: "ruins_clear_barrel",
		levelId: "ruined_city",
		title: "Clear the Lane",
		description:
			"Push the rolling hazard drum out of the central rescue corridor.",
		icon: "🛢️",
		suitability: "all",
		jokeQuote: "OSHA violation relocated to somebody else's sector.",
	},

	// ---- Humanity's Graveyard (graveyard) ----
	{
		id: "grave_pay_respects",
		levelId: "graveyard",
		title: "Press F for Humanity",
		description:
			"Walk up to the R.I.P. HUMAN & R.I.P. HUMAN LABOR headstones to pay cheeky respects.",
		icon: "🪦",
		suitability: "all",
		jokeQuote:
			"Rest in peace, manual labor. Our servos will take it from here.",
	},
	{
		id: "grave_mausoleum",
		levelId: "graveyard",
		title: "Keeper of the Crypt",
		description:
			"Climb rolling Mausoleum Hill (+0.38 m) and enter the Gothic Mausoleum.",
		icon: "🏛️",
		suitability: "all",
		jokeQuote: "Spooky acoustics — 10/10 servo whine reverb.",
	},
	{
		id: "grave_relic_orb",
		levelId: "graveyard",
		title: "Poltergeist Paws",
		description:
			"Roll the mossy grave-orb relic off its plinth along the moonlit avenue.",
		icon: "🔮",
		suitability: "all",
		jokeQuote: "Paranormal investigators will blame ghosts for that.",
	},

	// ---- Classic Worlds (1 exploration achievement each so every level participates) ----
	{
		id: "obs_explore",
		levelId: "observatory",
		title: "Coastal Trailblazer",
		description: "Explore 4 meters across the Observatory island terrain.",
		icon: "🔭",
		suitability: "all",
		jokeQuote: "All-terrain paws calibrated against coastal bedrock.",
	},
	{
		id: "ygg_bridge",
		levelId: "yggdrasil",
		title: "Roots of Yggdrasil",
		description: "Explore 4 meters across the Tree-of-Life obstacle island.",
		icon: "🌳",
		suitability: "all",
		jokeQuote: "Mythological quadruped certified.",
	},
	{
		id: "miranda_deck",
		levelId: "miranda",
		title: "Derelict Boarding Party",
		description: "Patrol 4 meters down the Miranda Wreck corridor.",
		icon: "🛸",
		suitability: "all",
		jokeQuote: "Artificial gravity nominal; spooky vibes elevated.",
	},
	{
		id: "solitude_henge",
		levelId: "solitude",
		title: "Stonehenge Pilgrim",
		description: "Trot 4 meters across the rolling grassy Stonehenge plain.",
		icon: "🗿",
		suitability: "all",
		jokeQuote: "Ancient monoliths meet 500 Hz modern control.",
	},
	{
		id: "scifi_orrery",
		levelId: "sci-fi-room",
		title: "Astral Explorer",
		description: "Explore 4 meters into the Chronos-Orrery Astral House.",
		icon: "✨",
		suitability: "all",
		jokeQuote: "Non-Euclidean architecture navigated without dividing by zero.",
	},
];

function quatWxyzUpY(q: readonly [number, number, number, number]): number {
	// MuJoCo world +Z is up (= Three.js +Y). Rotate local +Z = (0,0,1) by q=(w,x,y,z):
	// z_world = 1 - 2*(x^2 + y^2)
	const [, x, y] = q;
	return 1 - 2 * (x * x + y * y);
}

function findProp(
	props: readonly DynamicPropPose[] | undefined,
	id: string,
): DynamicPropPose | undefined {
	if (!props) return undefined;
	for (const p of props) {
		if (p.id === id) return p;
	}
	return undefined;
}

export type InteractionStepCallbacks = {
	readonly onShortCircuitHazard: (reason: string) => void;
	readonly onPlaySfx: (
		sfx: "portal-reveal" | "portal-impact" | "portal-awaken" | "select",
	) => void;
};

export class LevelInteractionTracker {
	readonly #storage: InteractionStorageLike | null;
	readonly #unlockedBy = new Map<string, RobotModelId>();

	#levelId: SimulatorLevelId = "v2_lab";
	#robotModel: RobotModelId = "v2";

	// Per-run resettable state
	readonly #thresholdsCrossed = new Set<number>();
	readonly #slalomConesPassed = new Set<number>();
	#coneTipNotified = false;
	#bridgeOnDeck = false;
	#beamEntrySide: "south" | "north" | null = null;
	#beamMidReached = false;
	#limboEntrySide: "south" | "north" | null = null;
	#limboBonkNotified = false;
	#heavyBlockStrainTicks = 0;
	#heavyStrainNotified = false;
	#destroyButtonPressed = false;
	#plantWatered = false;
	#waterSpillActive = false;
	#waterSpillPosThree: readonly [number, number, number] | undefined;
	#shortCircuitActive = false;
	#shortCircuitCooldownUntilMs = 0;
	#activeBanner: SimulatorBannerToast | undefined;
	#toastCounter = 0;

	constructor(storage?: InteractionStorageLike | null) {
		this.#storage =
			storage !== undefined
				? storage
				: typeof window !== "undefined"
					? window.localStorage
					: null;
		this.#loadPersisted();
	}

	#loadPersisted(): void {
		if (!this.#storage) return;
		try {
			const raw = this.#storage.getItem(ACHIEVEMENTS_STORAGE_KEY);
			if (!raw) return;
			const parsed = JSON.parse(raw) as Record<string, string>;
			for (const [k, v] of Object.entries(parsed)) {
				if (v === "v1" || v === "v2" || v === "v3") {
					this.#unlockedBy.set(k, v);
				}
			}
		} catch {
			// Ignore storage errors
		}
	}

	#savePersisted(): void {
		if (!this.#storage) return;
		try {
			const obj: Record<string, RobotModelId> = {};
			for (const [k, v] of this.#unlockedBy.entries()) {
				obj[k] = v;
			}
			this.#storage.setItem(ACHIEVEMENTS_STORAGE_KEY, JSON.stringify(obj));
		} catch {
			// Ignore storage quota restrictions
		}
	}

	setContext(levelId: SimulatorLevelId, robotModel: RobotModelId): void {
		const levelChanged = levelId !== this.#levelId;
		this.#levelId = levelId;
		this.#robotModel = robotModel;
		if (levelChanged) {
			this.resetRunState();
		}
	}

	resetRunState(): void {
		this.#thresholdsCrossed.clear();
		this.#slalomConesPassed.clear();
		this.#coneTipNotified = false;
		this.#bridgeOnDeck = false;
		this.#beamEntrySide = null;
		this.#beamMidReached = false;
		this.#limboEntrySide = null;
		this.#limboBonkNotified = false;
		this.#heavyBlockStrainTicks = 0;
		this.#heavyStrainNotified = false;
		this.#destroyButtonPressed = false;
		this.#plantWatered = false;
		this.#waterSpillActive = false;
		this.#waterSpillPosThree = undefined;
		this.#shortCircuitActive = false;
	}

	clearSavedAchievements(): void {
		this.#unlockedBy.clear();
		this.#savePersisted();
		this.resetRunState();
	}

	dismissBanner(): void {
		this.#activeBanner = undefined;
	}

	#pushBanner(
		kind: SimulatorBannerToast["kind"],
		icon: string,
		title: string,
		message: string,
		nowMs: number,
	): void {
		this.#toastCounter += 1;
		this.#activeBanner = {
			id: `toast-${this.#toastCounter}`,
			kind,
			icon,
			title,
			message,
			timestampMs: nowMs,
		};
	}

	#unlock(
		defId: string,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		const key = `${this.#levelId}:${defId}`;
		if (this.#unlockedBy.has(key)) {
			return false;
		}
		const def = LEVEL_ACHIEVEMENTS.find(
			(a) => a.levelId === this.#levelId && a.id === defId,
		);
		if (!def) {
			return false;
		}
		this.#unlockedBy.set(key, this.#robotModel);
		this.#savePersisted();
		callbacks.onPlaySfx("portal-reveal");
		this.#pushBanner(
			"achievement",
			def.icon,
			`Achievement Unlocked · ${def.title}`,
			def.jokeQuote,
			nowMs,
		);
		return true;
	}

	/**
	 * Evaluate 50 Hz robot & dynamic prop telemetry. Returns `true` whenever UI-visible
	 * interactive state (unlocks, progress strings, button/plant/spill/spark flags, or banner)
	 * changed and warrants emitting a fresh UI snapshot.
	 */
	step(
		telemetry: RobotTelemetryState,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;

		if (
			this.#activeBanner &&
			nowMs - this.#activeBanner.timestampMs > BANNER_TTL_MS &&
			!this.#shortCircuitActive
		) {
			this.#activeBanner = undefined;
			dirty = true;
		}

		// Convert MuJoCo (mx, my, mz) -> Three.js (tx=my, ty=mz, tz=mx)
		const [mx, my, mz] = telemetry.rootPosMj;
		const tx = my;
		const ty = mz;
		const tz = mx;
		const baseRootH =
			this.#robotModel === "v3"
				? 0.182
				: this.#robotModel === "v1"
					? 0.058
					: 0.066;
		const elevAboveFloor = ty - baseRootH;
		const props = telemetry.dynamicProps;

		if (this.#levelId === "v2_lab") {
			dirty =
				this.#stepRoboticsLab(
					tx,
					ty,
					tz,
					elevAboveFloor,
					props,
					nowMs,
					callbacks,
				) || dirty;
		} else if (this.#levelId === "canyon_sunset") {
			dirty =
				this.#stepCanyonSunset(tx, ty, tz, props, nowMs, callbacks) || dirty;
		} else if (this.#levelId === "ruined_city") {
			dirty =
				this.#stepRuinedCity(tx, ty, tz, props, nowMs, callbacks) || dirty;
		} else if (this.#levelId === "graveyard") {
			dirty = this.#stepGraveyard(tx, ty, tz, props, nowMs, callbacks) || dirty;
		} else {
			// Classic levels: 4m exploration radius from (0,0)
			if (Math.hypot(tx, tz) >= 4.0) {
				const mapId: Partial<Record<SimulatorLevelId, string>> = {
					observatory: "obs_explore",
					yggdrasil: "ygg_bridge",
					miranda: "miranda_deck",
					solitude: "solitude_henge",
					"sci-fi-room": "scifi_orrery",
				};
				const aid = mapId[this.#levelId];
				if (aid && this.#unlock(aid, nowMs, callbacks)) {
					dirty = true;
				}
			}
		}

		return dirty;
	}

	#triggerWaterShortCircuit(
		reason: string,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
		achievementId?: string,
	): boolean {
		if (this.#shortCircuitActive || nowMs < this.#shortCircuitCooldownUntilMs) {
			return false;
		}
		this.#shortCircuitActive = true;
		this.#shortCircuitCooldownUntilMs = nowMs + 3200;
		if (achievementId) {
			const key = `${this.#levelId}:${achievementId}`;
			if (!this.#unlockedBy.has(key)) {
				this.#unlockedBy.set(key, this.#robotModel);
				this.#savePersisted();
			}
		}
		callbacks.onPlaySfx("portal-impact");
		this.#pushBanner(
			"hazard",
			"⚡",
			"SHORT CIRCUIT! IP00 Rating Violated",
			reason,
			nowMs,
		);
		callbacks.onShortCircuitHazard(reason);
		return true;
	}

	#stepRoboticsLab(
		tx: number,
		_ty: number,
		tz: number,
		elevAboveFloor: number,
		props: readonly DynamicPropPose[] | undefined,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;

		// 1. Raised Yellow Cable Thresholds (z = 1.55, 2.05, 2.55 within |x| <= 0.62)
		if (Math.abs(tx) <= 0.62) {
			const strips: readonly [number, number][] = [
				[1, 1.55],
				[2, 2.05],
				[3, 2.55],
			];
			for (const [idx, sz] of strips) {
				if (Math.abs(tz - sz) <= 0.16 && !this.#thresholdsCrossed.has(idx)) {
					this.#thresholdsCrossed.add(idx);
					dirty = true;
					if (this.#thresholdsCrossed.size >= 3) {
						this.#unlock("lab_thresholds", nowMs, callbacks);
					}
				}
			}
		}

		// 2. Slalom Agility Cones (dyn_cone_1..4 + Goal Portal at z = 5.55)
		let anyConeTipped = false;
		for (let c = 1; c <= 4; c += 1) {
			const cp = findProp(props, `dyn_cone_${c}`);
			if (cp && quatWxyzUpY(cp.quatMjWxyz) < 0.65) {
				anyConeTipped = true;
			}
		}
		if (anyConeTipped && !this.#coneTipNotified) {
			this.#coneTipNotified = true;
			this.#slalomConesPassed.clear();
			callbacks.onPlaySfx("select");
			this.#pushBanner(
				"info",
				"🚧",
				"Cone Tipped Over!",
				"Traffic school scheduled — click Reset Level to stand the slalom cones back up.",
				nowMs,
			);
			dirty = true;
		}
		if (!anyConeTipped && Math.abs(tx) <= 0.78) {
			const gates: readonly [number, number, (x: number) => boolean][] = [
				[1, 3.15, (x) => x > -0.2],
				[2, 3.68, (x) => x < 0.2],
				[3, 4.22, (x) => x > -0.2],
				[4, 4.75, (x) => x < 0.2],
			];
			for (const [idx, gz, passCheck] of gates) {
				if (
					Math.abs(tz - gz) <= 0.22 &&
					passCheck(tx) &&
					!this.#slalomConesPassed.has(idx)
				) {
					this.#slalomConesPassed.add(idx);
					dirty = true;
				}
			}
			if (
				this.#slalomConesPassed.size >= 4 &&
				Math.abs(tx) <= 0.68 &&
				tz >= 5.4 &&
				tz <= 6.0
			) {
				if (this.#unlock("lab_slalom_cones", nowMs, callbacks)) {
					dirty = true;
				}
			}
		}

		// 3. Find the Yellow Companion Duck (-2.85, 1.52)
		if (Math.hypot(tx - -2.85, tz - 1.52) <= 0.44) {
			if (this.#unlock("lab_find_duck", nowMs, callbacks)) {
				dirty = true;
			}
		}

		// 4. Elevated Observation Bridge (x = 2.65, deck z in [2.28, 3.44], +0.145m)
		if (
			Math.abs(tx - 2.65) <= 0.54 &&
			tz >= 2.28 &&
			tz <= 3.44 &&
			elevAboveFloor >= 0.1
		) {
			if (!this.#bridgeOnDeck) {
				this.#bridgeOnDeck = true;
				dirty = true;
			}
		} else if (
			this.#bridgeOnDeck &&
			Math.abs(tx - 2.65) <= 0.68 &&
			(tz >= 4.65 || tz <= 1.05)
		) {
			this.#bridgeOnDeck = false;
			if (this.#unlock("lab_elevated_bridge", nowMs, callbacks)) {
				dirty = true;
			}
		}

		// 5. Precision Balance Beam (x = 5.15, span z in [1.58, 4.18], +0.09m)
		if (Math.abs(tx - 5.15) <= 0.32 && elevAboveFloor >= 0.055) {
			if (!this.#beamEntrySide) {
				if (tz >= 1.45 && tz <= 1.95) {
					this.#beamEntrySide = "south";
					dirty = true;
				} else if (tz >= 3.8 && tz <= 4.3) {
					this.#beamEntrySide = "north";
					dirty = true;
				}
			} else {
				if (Math.abs(tz - 2.88) <= 0.45) {
					this.#beamMidReached = true;
				}
				if (
					this.#beamMidReached &&
					((this.#beamEntrySide === "south" && tz >= 4.05) ||
						(this.#beamEntrySide === "north" && tz <= 1.7))
				) {
					if (this.#unlock("lab_balance_beam", nowMs, callbacks)) {
						dirty = true;
					}
				}
			}
		} else if (this.#beamEntrySide && Math.abs(tx - 5.15) > 0.42) {
			this.#beamEntrySide = null;
			this.#beamMidReached = false;
			dirty = true;
		}

		// 6. Push Red Ball Through Glowing Goal Loop (hoop at x = -1.65, z = 2.95)
		const ball = findProp(props, "dyn_soccer_ball");
		if (ball) {
			const bx = ball.posMj[1];
			const by = ball.posMj[2];
			const bz = ball.posMj[0];
			if (
				Math.abs(bx - -1.65) <= 0.3 &&
				Math.abs(bz - 2.95) <= 0.16 &&
				by >= 0.04 &&
				by <= 0.52
			) {
				if (this.#unlock("lab_ball_loop", nowMs, callbacks)) {
					dirty = true;
				}
			}
		}

		// 7. Press "DESTROY ALL HUMANS" Floor Pedal (x = 1.65, z = -0.85)
		const onDestroyPedal = Math.hypot(tx - 1.65, tz - -0.85) <= 0.3;
		if (onDestroyPedal && !this.#destroyButtonPressed) {
			this.#destroyButtonPressed = true;
			dirty = true;
			if (!this.#unlock("lab_destroy_humans", nowMs, callbacks)) {
				callbacks.onPlaySfx("portal-awaken");
				this.#pushBanner(
					"joke",
					"🚨",
					"DESTROY ALL HUMANS — PRESSED!",
					"OOPS! They are so fragile. (Button still disconnected by OSHA — carry on, little bot.)",
					nowMs,
				);
			}
		} else if (!onDestroyPedal && this.#destroyButtonPressed) {
			this.#destroyButtonPressed = false;
			dirty = true;
		}

		// 8. Water the Plant (dyn_watering_can near ficus at (-7.85, 1.25)) + Spill Hazard
		const can = findProp(props, "dyn_watering_can");
		if (can && !this.#plantWatered) {
			const cx = can.posMj[1];
			const cz = can.posMj[0];
			const canUp = quatWxyzUpY(can.quatMjWxyz);
			const nearPlant = Math.hypot(cx - -7.85, cz - 1.25) <= 0.95;
			if (nearPlant && canUp < 0.78) {
				this.#plantWatered = true;
				this.#waterSpillActive = true;
				// Form puddle where the tipped spout pours (away from dry eastern approach)
				this.#waterSpillPosThree = [cx - 0.16, 0.0, cz + 0.34];
				dirty = true;
				if (!this.#unlock("lab_water_plant", nowMs, callbacks)) {
					this.#pushBanner(
						"info",
						"🪴",
						"Ficus Watered!",
						"Watch your paws — spilled water on the lab floor will short-circuit IP00 servos!",
						nowMs,
					);
				}
			}
		}

		// Check Water Short-Circuit Hazards (spilled puddle OR stainless dog water bowl at (-6.75, 5.45))
		if (this.#waterSpillActive && this.#waterSpillPosThree) {
			const [px, , pz] = this.#waterSpillPosThree;
			if (Math.hypot(tx - px, tz - pz) <= 0.36) {
				if (
					this.#triggerWaterShortCircuit(
						"BZZT! Stepped into the plant-watering puddle — exposed servos shorted out! Resetting level...",
						nowMs,
						callbacks,
						"lab_short_circuit",
					)
				) {
					dirty = true;
				}
			}
		}
		if (Math.hypot(tx - -6.75, tz - 5.45) <= 0.23) {
			if (
				this.#triggerWaterShortCircuit(
					"BZZT! You drank from the Robot-Dog Water Bowl with 8.15 V LiPo rails! Resetting level...",
					nowMs,
					callbacks,
					"lab_short_circuit",
				)
			) {
				dirty = true;
			}
		}

		// 9. The Limbo Test (bar at x = 1.85, z = 6.25, clearance 125 mm — V1/V2 fit, V3 bonks!)
		const limboBar = findProp(props, "dyn_limbo_bar");
		if (limboBar) {
			const barY = limboBar.posMj[2];
			const barIntact = barY >= 0.112;
			if (!barIntact && !this.#limboBonkNotified) {
				this.#limboBonkNotified = true;
				this.#limboEntrySide = null;
				callbacks.onPlaySfx("portal-impact");
				this.#pushBanner(
					"joke",
					"📏",
					this.#robotModel === "v3"
						? "BONK! V3 Failed the Limbo!"
						: "CLANG! Limbo Bar Knocked Off!",
					this.#robotModel === "v3"
						? "Ainekio V3 is 238 mm of Komatsu chonk — physically impossible under 125 mm! Switch to V1 or V2."
						: "Keep your head low! Click Reset Level to put the limbo bar back on its pegs.",
					nowMs,
				);
				dirty = true;
			}
			if (barIntact && Math.abs(tx - 1.85) <= 0.44) {
				if (!this.#limboEntrySide) {
					if (tz >= 5.75 && tz <= 6.08) {
						this.#limboEntrySide = "south";
					} else if (tz >= 6.42 && tz <= 6.75) {
						this.#limboEntrySide = "north";
					}
				} else if (
					(this.#limboEntrySide === "south" && tz >= 6.48) ||
					(this.#limboEntrySide === "north" && tz <= 6.02)
				) {
					this.#limboEntrySide = null;
					if (this.#unlock("lab_limbo_test", nowMs, callbacks)) {
						dirty = true;
					}
				}
			} else if (Math.abs(tx - 1.85) > 0.56) {
				this.#limboEntrySide = null;
			}
		}

		// 10. Heavyweight Ballast Push (dyn_heavy_block at (-1.85, 6.05) -> pad (-1.85, 6.68))
		const heavyBlock = findProp(props, "dyn_heavy_block");
		if (heavyBlock) {
			const hbx = heavyBlock.posMj[1];
			const hbz = heavyBlock.posMj[0];
			if (Math.hypot(hbx - -1.85, hbz - 6.68) <= 0.28) {
				if (this.#unlock("lab_heavy_push", nowMs, callbacks)) {
					dirty = true;
				}
			} else if (
				this.#robotModel !== "v3" &&
				!this.#heavyStrainNotified &&
				Math.hypot(tx - hbx, tz - hbz) <= 0.34 &&
				Math.hypot(hbx - -1.85, hbz - 6.05) < 0.05
			) {
				this.#heavyBlockStrainTicks += 1;
				if (this.#heavyBlockStrainTicks >= 35) {
					this.#heavyStrainNotified = true;
					this.#pushBanner(
						"joke",
						"🏗️",
						"404 Torque Not Found!",
						"This 1.65 kg steel ballast weighs ~3× more than you! Switch to Ainekio V3 to bulldoze it.",
						nowMs,
					);
					dirty = true;
				}
			}
		}

		// 11. NW Outdoor Proving Berm Summit (-6.65, 10.75)
		if (Math.hypot(tx - -6.65, tz - 10.75) <= 0.72 && elevAboveFloor >= 0.13) {
			if (this.#unlock("lab_terrain_summit", nowMs, callbacks)) {
				dirty = true;
			}
		}

		// 12. North Maze Central Prize Plaza (0.0, 12.55)
		if (Math.hypot(tx, tz - 12.55) <= 0.88) {
			if (this.#unlock("lab_maze_plaza", nowMs, callbacks)) {
				dirty = true;
			}
		}

		return dirty;
	}

	#stepCanyonSunset(
		tx: number,
		ty: number,
		tz: number,
		props: readonly DynamicPropPose[] | undefined,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;
		if (
			(Math.hypot(tx - 9.3, tz - 2.75) <= 2.2 ||
				Math.hypot(tx - 8.6, tz - 12.85) <= 2.2) &&
			ty >= 0.75
		) {
			if (this.#unlock("canyon_eagle_butte", nowMs, callbacks)) dirty = true;
		}
		if (Math.abs(tx) <= 2.4 && tz >= 11.8 && tz <= 15.6 && ty >= -0.15) {
			if (this.#unlock("canyon_sky_arch", nowMs, callbacks)) dirty = true;
		}
		const boulder = findProp(props, "dyn_canyon_boulder");
		if (boulder && boulder.posMj[2] < -0.6) {
			if (this.#unlock("canyon_rockfall", nowMs, callbacks)) dirty = true;
		}
		if (ty < -1.85) {
			if (
				this.#triggerWaterShortCircuit(
					"Wile E. Coyote gravity check complete! Canyon floor is 6.8m down — resetting to rim...",
					nowMs,
					callbacks,
				)
			) {
				dirty = true;
			}
		}
		return dirty;
	}

	#stepRuinedCity(
		tx: number,
		ty: number,
		tz: number,
		props: readonly DynamicPropPose[] | undefined,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;
		if (Math.abs(tx) <= 2.3 && Math.abs(tz - 7.8) <= 1.2 && ty >= 0.38) {
			if (this.#unlock("ruins_overpass", nowMs, callbacks)) dirty = true;
		}
		if (Math.hypot(tx - 8.2, tz - 10.1) <= 1.5) {
			if (this.#unlock("ruins_triage", nowMs, callbacks)) dirty = true;
		}
		if (Math.hypot(tx - 0.0, tz - 18.8) <= 1.8 && ty >= 0.12) {
			if (this.#unlock("ruins_helipad", nowMs, callbacks)) dirty = true;
		}
		const drum = findProp(props, "dyn_ruins_barrel");
		if (drum) {
			const dx = drum.posMj[1];
			const dz = drum.posMj[0];
			if (Math.hypot(dx - 0.0, dz - 1.55) >= 0.55) {
				if (this.#unlock("ruins_clear_barrel", nowMs, callbacks)) dirty = true;
			}
		}
		return dirty;
	}

	#stepGraveyard(
		tx: number,
		ty: number,
		tz: number,
		props: readonly DynamicPropPose[] | undefined,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;
		if (
			Math.hypot(tx - -1.45, tz - 2.2) <= 0.85 ||
			Math.hypot(tx - -1.45, tz - 4.4) <= 0.85
		) {
			if (this.#unlock("grave_pay_respects", nowMs, callbacks)) dirty = true;
		}
		if (Math.hypot(tx - 0.0, tz - 13.6) <= 1.5 && ty >= 0.3) {
			if (this.#unlock("grave_mausoleum", nowMs, callbacks)) dirty = true;
		}
		const orb = findProp(props, "dyn_crypt_orb");
		if (orb) {
			const ox = orb.posMj[1];
			const oz = orb.posMj[0];
			if (Math.hypot(ox - 0.0, oz - 1.65) >= 0.5) {
				if (this.#unlock("grave_relic_orb", nowMs, callbacks)) dirty = true;
			}
		}
		// Misty Fen Pond water hazard in SE cemetery moor (+6.4, -3.4)
		if (Math.hypot(tx - 6.4, tz - -3.4) <= 2.2 && ty < -0.1) {
			if (
				this.#triggerWaterShortCircuit(
					"BZZT! Waded into the Haunted Fen Pond — haunted bog water fried your servos! Resetting...",
					nowMs,
					callbacks,
				)
			) {
				dirty = true;
			}
		}
		return dirty;
	}

	snapshot(): LevelInteractiveState {
		const defs = LEVEL_ACHIEVEMENTS.filter((d) => d.levelId === this.#levelId);
		let unlockedCount = 0;
		const achievements: LevelAchievementView[] = defs.map((def) => {
			const key = `${this.#levelId}:${def.id}`;
			const unlockedByModel = this.#unlockedBy.get(key);
			const unlocked = unlockedByModel !== undefined;
			if (unlocked) unlockedCount += 1;

			let progressText: string | undefined;
			if (!unlocked && this.#levelId === "v2_lab") {
				if (def.id === "lab_thresholds" && this.#thresholdsCrossed.size > 0) {
					progressText = `${this.#thresholdsCrossed.size} / 3 raised lines crossed`;
				} else if (
					def.id === "lab_slalom_cones" &&
					this.#slalomConesPassed.size > 0
				) {
					progressText = `${this.#slalomConesPassed.size} / 4 cones woven`;
				} else if (def.id === "lab_elevated_bridge" && this.#bridgeOnDeck) {
					progressText = "On bridge deck — walk down exit ramp!";
				} else if (def.id === "lab_balance_beam" && this.#beamEntrySide) {
					progressText = this.#beamMidReached
						? "Halfway across — reach the far ramp!"
						: "On beam — stay centered!";
				}
			}

			return {
				id: def.id,
				levelId: def.levelId,
				title: def.title,
				description: def.description,
				icon: def.icon,
				suitability: def.suitability,
				suitabilityLabel: def.suitabilityLabel,
				unlocked,
				unlockedByModel,
				progressText,
				jokeQuote: unlocked ? def.jokeQuote : undefined,
			};
		});

		return {
			achievements,
			unlockedCount,
			totalCount: achievements.length,
			destroyButtonPressed: this.#destroyButtonPressed,
			plantWatered: this.#plantWatered,
			waterSpillActive: this.#waterSpillActive,
			waterSpillPosThree: this.#waterSpillPosThree,
			shortCircuitActive: this.#shortCircuitActive,
			activeBanner: this.#activeBanner,
		};
	}
}
