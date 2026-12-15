/**
 * Authoritative level interaction, physical challenge, comedic trigger,
 * water/fall hazard, and achievement tracker for simulator.ainek.io.
 *
 * Consumes 50 Hz `RobotTelemetryState` (`rootPosMj`, `dynamicProps`, `robotModel`)
 * from `mujocoWorker.ts` and produces immutable `LevelInteractiveState` snapshots
 * for both the Cockpit HUD and Three.js `LevelSceneBuilder` visual effects.
 */

import {
	type AchievementSuitability,
	type DynamicPropPose,
	type LevelAchievementView,
	type LevelInteractiveState,
	type LevelPortalSpec,
	ROBOT_MODEL_CATALOG,
	type RobotModelId,
	type RobotTelemetryState,
	type SimulatorBannerToast,
	type SimulatorLevelId,
	getRobotModelDescriptor,
} from "./contracts";

const VALID_PERSISTED_ROBOT_IDS = new Set<string>(
	ROBOT_MODEL_CATALOG.map((m) => m.id),
);

export type InteractionStorageLike = {
	getItem(key: string): string | null;
	setItem(key: string, value: string): void;
};

const ACHIEVEMENTS_STORAGE_KEY = "ainekio.simulator.achievements.v1";
const RESCUED_SURVIVORS_STORAGE_KEY = "ainekio.simulator.rescued_survivors.v1";
const BANNER_TTL_MS = 5600;

type RuinedCitySurvivorDef = {
	readonly id: string;
	readonly label: string;
	readonly x: number;
	readonly z: number;
	readonly minY?: number;
	readonly rescueMessage: string;
};

type RuinedCityBodyDef = {
	readonly id: string;
	readonly x: number;
	readonly z: number;
	readonly darkHumorMessage: string;
};

type CanyonTrailWaypoint = {
	readonly x: number;
	readonly z: number;
	readonly r: number;
	readonly minY?: number;
	readonly maxY?: number;
};

type CanyonTrailDef = {
	readonly achievementId: string;
	readonly trailName: string;
	readonly waypoints: readonly CanyonTrailWaypoint[];
};

const RUINED_CITY_SURVIVORS: readonly RuinedCitySurvivorDef[] = [
	{
		id: "overpass",
		label: "Underpass Survivor",
		x: -1.15,
		z: 5.45,
		rescueMessage:
			"Calling for larger rescue drone — human found alive under the collapsed highway! (You weigh 650g; piggyback denied.)",
	},
	{
		id: "factory",
		label: "Factory Triage Survivor",
		x: 9.05,
		z: 8.85,
		rescueMessage:
			"Calling for larger rescue drone — living human located in Breached Factory Sector B! Transmitting vitals & GPS.",
	},
	{
		id: "catwalk",
		label: "Refinery Catwalk Engineer",
		x: -9.2,
		z: 7.75,
		minY: 0.14,
		rescueMessage:
			"Calling for larger rescue drone — refinery engineer alive on the catwalk! Advising human not to touch glowing pipes.",
	},
	{
		id: "helipad",
		label: "Helipad H-01 Survivor",
		x: -0.95,
		z: 19.35,
		minY: 0.06,
		rescueMessage:
			"Calling for larger rescue drone — survivor reached at Helipad H-01! Landing zone cleared by quadruped.",
	},
	{
		id: "subway",
		label: "Subway Deck Survivor",
		x: 1.05,
		z: -4.85,
		minY: 0.08,
		rescueMessage:
			"Calling for larger rescue drone — survivor found on South Subway Deck! Deploying reassuring visor blinkies.",
	},
];

const RUINED_CITY_BODIES: readonly RuinedCityBodyDef[] = [
	{
		id: "boulevard",
		x: 1.75,
		z: 3.85,
		darkHumorMessage:
			"Nothing to rescue here. On the bright side, their student loans and parking tickets just expired.",
	},
	{
		id: "rubble",
		x: 6.85,
		z: 4.35,
		darkHumorMessage:
			"Nothing to rescue — thermal scan reads ambient concrete. Firmware note: poking humans with a paw does not reboot them.",
	},
	{
		id: "refinery",
		x: -5.75,
		z: 6.55,
		darkHumorMessage:
			"Nothing left to rescue. Ignored the 'HARD HAT AREA' sign — classic meatbag overconfidence.",
	},
	{
		id: "crater",
		x: -1.75,
		z: 12.15,
		darkHumorMessage:
			"Zero pulse — nothing to rescue here. Canceling medevac drone; forwarding coordinates to the Graveyard level.",
	},
	{
		id: "alley",
		x: -2.85,
		z: -2.65,
		darkHumorMessage:
			"Nothing to rescue — bipedal chassis proved incompatible with falling concrete. Keep searching for living humans!",
	},
];

const CANYON_TRAILS: readonly CanyonTrailDef[] = [
	{
		achievementId: "trail_serpent_wash",
		trailName: "Serpent Wash Trail",
		waypoints: [
			{ x: -3.4, z: -2.8, r: 2.3 },
			{ x: -8.6, z: -7.2, r: 2.7, maxY: -0.85 },
			{ x: -13.4, z: -0.6, r: 2.4 },
		],
	},
	{
		achievementId: "trail_sinkhole_rim",
		trailName: "Sinkhole Rim Trail",
		waypoints: [
			{ x: -4.8, z: 5.0, r: 2.3 },
			{ x: -8.2, z: 8.6, r: 2.3 },
			{ x: -11.4, z: 12.6, r: 2.4, minY: 0.45 },
		],
	},
	{
		achievementId: "trail_devils_backbone",
		trailName: "Devil's Backbone Trail",
		waypoints: [
			{ x: 0.35, z: 7.0, r: 1.85, minY: -0.15 },
			{ x: -0.2, z: 10.2, r: 1.85, minY: 0.05 },
			{ x: 0.4, z: 16.8, r: 2.5, minY: 0.38 },
		],
	},
	{
		achievementId: "trail_talus_breaker",
		trailName: "Talus Breaker Trail",
		waypoints: [
			{ x: 5.6, z: -3.8, r: 2.3, minY: 0.3 },
			{ x: 8.5, z: -5.6, r: 2.3, minY: 0.58 },
			{ x: 11.8, z: -7.4, r: 2.5, minY: 1.05 },
		],
	},
	{
		achievementId: "trail_scorpion_gap",
		trailName: "Scorpion Gap Trail",
		waypoints: [
			{ x: 6.6, z: 3.7, r: 2.1, minY: 0.42 },
			{ x: 13.2, z: 4.8, r: 2.5, minY: 1.15 },
		],
	},
	{
		achievementId: "trail_sun_spire",
		trailName: "Sun-Spire Summit Trail",
		waypoints: [
			{ x: 8.8, z: 9.2, r: 2.4, minY: 0.78 },
			{ x: 12.4, z: 13.4, r: 2.4, minY: 1.4 },
			{ x: 9.6, z: 17.8, r: 2.5, minY: 2.15 },
		],
	},
];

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

	// ---- Sunset Mesa — Extreme Proving Ground (canyon_sunset) ----
	{
		id: "trail_serpent_wash",
		levelId: "canyon_sunset",
		title: "Serpent Wash Trail",
		description:
			"Descend into the winding -1.48 m Serpent Wash canyon belly past Sarlacc Funnel Pit and climb out to the SW rim.",
		icon: "🐍",
		suitability: "all",
		suitabilityLabel: "Tier I · -1.5m Gorge",
		jokeQuote:
			"Serpent Wash Trail conquered — low-point sand in every servo horn, zero regrets.",
	},
	{
		id: "trail_sinkhole_rim",
		levelId: "canyon_sunset",
		title: "Sinkhole Rim Trail",
		description:
			"Skirt Devil's Kettle Sinkhole, thread the winding red-rock slot canyon, and reach Whispering Hoodoo Point (+0.82 m).",
		icon: "🕳️",
		suitability: "all",
		suitabilityLabel: "Tier II · Sinkholes & Slot",
		jokeQuote:
			"Sinkhole Rim Trail complete — walked past three bottomless holes and resisted jumping in.",
	},
	{
		id: "trail_devils_backbone",
		levelId: "canyon_sunset",
		title: "Devil's Backbone Trail",
		description:
			"Cross the narrow unfenced Devil's Backbone sandstone fin between twin -9.5 m chasms to Sun-Dial Island.",
		icon: "🦴",
		suitability: "all",
		suitabilityLabel: "Tier II · Narrow Chasm Fin",
		jokeQuote:
			"Devil's Backbone Trail survived — don't look down (your chin camera is already looking down).",
	},
	{
		id: "trail_talus_breaker",
		levelId: "canyon_sunset",
		title: "Talus Breaker Trail",
		description:
			"Scale the brutal 55–118 mm stepped sandstone ledges up the SE scree finger to Redwatch Crag (+1.38 m).",
		icon: "🧗",
		suitability: "future-extreme",
		suitabilityLabel: "Extreme · Future High-Clearance Bot",
		jokeQuote:
			"Talus Breaker Trail summited! Mountain-goat firmware officially unlocked.",
	},
	{
		id: "trail_scorpion_gap",
		levelId: "canyon_sunset",
		title: "Scorpion Gap Trail",
		description:
			"Clear the 24 cm open-air chasm leap across Scorpion Crevasse (-8.8 m drop) to Faultline Needle (+1.62 m).",
		icon: "🦂",
		suitability: "future-extreme",
		suitabilityLabel: "Extreme · 24cm Chasm Leap (Future Bot)",
		jokeQuote:
			"Scorpion Gap Trail cleared! Airborne quadruped physics confirmed.",
	},
	{
		id: "trail_sun_spire",
		levelId: "canyon_sunset",
		title: "Sun-Spire Summit Trail",
		description:
			"Ascend the steep corkscrew cliff ridge past Abyssal Eye Sinkhole to the towering +2.55 m Sun-Spire Apex.",
		icon: "☀️",
		suitability: "future-extreme",
		suitabilityLabel: "Extreme · +2.55m Peak (Future Bot)",
		jokeQuote:
			"Sun-Spire Summit Trail conquered — +2.55 m above the canyon rim, king of the badlands!",
	},
	{
		id: "canyon_rockfall",
		levelId: "canyon_sunset",
		title: "Gravity Experiment",
		description:
			"Nudge the balanced sandstone boulder off its perch into Devil's Kettle Sinkhole.",
		icon: "🪨",
		suitability: "all",
		jokeQuote: "TIMBERRR! Cat instinct confirmed inside quadruped weights.",
	},

	// ---- Burning Ruined City (ruined_city) ----
	{
		id: "ruins_first_rescue",
		levelId: "ruined_city",
		title: "Calling Larger Rescue Drone",
		description:
			"Locate a living human survivor in the burning city and summon heavy-lift drone extraction.",
		icon: "🛟",
		suitability: "all",
		jokeQuote:
			"Calling for larger rescue drone! You weigh 650g — moral support & GPS beacon deployed.",
	},
	{
		id: "ruins_all_survivors",
		levelId: "ruined_city",
		title: "No Meatbag Left Behind",
		description:
			"Find and tag all 5 living human survivors across the underpass, factory, catwalk, subway & helipad.",
		icon: "🚑",
		suitability: "all",
		jokeQuote:
			"All 5 living humans rescued! Heavy-lift drone fleet inbound — treats earned.",
	},
	{
		id: "ruins_grim_triage",
		levelId: "ruined_city",
		title: "Nothing Left to Rescue",
		description:
			"Encounter a casualty in the ruins and log dark-humor USAR triage telemetry.",
		icon: "💀",
		suitability: "all",
		jokeQuote:
			"Nothing to rescue here — poking humans with a 3D-printed paw does not reboot them.",
	},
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

	// ---- Mars · Jezero Crater 1:1 NASA HiRISE (mars_jezero) ----
	{
		id: "mars_rock_garden",
		levelId: "mars_jezero",
		title: "Adirondack Basalt Bench",
		description:
			"Climb the stepped Martian basalt proving slabs (-23.4 m, -19.0 m) up to the +0.54 m upper bench.",
		icon: "🪨",
		suitability: "all",
		suitabilityLabel: "Suspension & Gait Trial",
		jokeQuote:
			"Rocker-bogie & 0.38g footing verified — JPL mobility engineers approve.",
	},
	{
		id: "mars_sample_cache",
		levelId: "mars_jezero",
		title: "Three Forks Sample Depot",
		description:
			"Nudge or roll a dynamic Titanium Mars Sample Tube onto the glowing golden recovery pad (+36 m, +28 m).",
		icon: "🧪",
		suitability: "all",
		suitabilityLabel: "0.38g Physics Prop",
		jokeQuote:
			"Titanium sample tube cached! Please wait 7–10 Earth years for Mars Sample Return.",
	},
	{
		id: "mars_wright_airfield",
		levelId: "mars_jezero",
		title: "Wright Brothers Field",
		description:
			"Reach Ingenuity's historic Martian runway strip (+72 m, -18 m) across the Jezero regolith plain.",
		icon: "🚁",
		suitability: "all",
		suitabilityLabel: "Flight Zone JZRO",
		jokeQuote:
			"ICAO Airport Code JZRO reached — first powered flight on another world!",
	},
	{
		id: "mars_skycrane_wreck",
		levelId: "mars_jezero",
		title: "Seven Minutes of Terror",
		description:
			"Trek 152 m NE to inspect the crashed NASA Skycrane Descent Stage wreck (+118 m, -96 m).",
		icon: "🚀",
		suitability: "all",
		suitabilityLabel: "152m Rover Traverse",
		jokeQuote:
			"Skycrane retro-thrusters cold — Kapton foil shiny, warranty definitely voided.",
	},
	{
		id: "mars_belva_crater",
		levelId: "mars_jezero",
		title: "Belva Impact Crater",
		description:
			"Cross the raised ejecta rim and descend into the -10 m Belva Crater bowl (+165 m, +140 m) to inspect the iron meteorite.",
		icon: "☄️",
		suitability: "all",
		suitabilityLabel: "92m Crater Descent",
		jokeQuote:
			"Iron-nickel meteorite logged at crater floor! Now let's see those motors climb back out.",
	},
	{
		id: "mars_delta_terrace",
		levelId: "mars_jezero",
		title: "Ancient River Delta Trail",
		description:
			"Follow the 3-waypoint Neretva Alluvial Fan trail climbing +16 m onto the 3.5-billion-year-old Jezero Western Delta (-310 m, -295 m).",
		icon: "🌊",
		suitability: "all",
		suitabilityLabel: "3-Waypoint Expedition",
		jokeQuote:
			"3.5 billion years ago this was beachfront property. Zero fossilized crabs found... yet.",
	},
	{
		id: "mars_kodiak_summit",
		levelId: "mars_jezero",
		title: "Summit of Kodiak Butte (+77m)",
		description:
			"Conquer the +77.2 m flat-topped plateau of Kodiak Butte (-314 m, +93 m) via the Western Delta back-ridge ramp or Ingenuity flight.",
		icon: "🏔️",
		suitability: "all",
		suitabilityLabel: "Apex · +77.2m Mesa",
		jokeQuote:
			"77.2 meters above Octavia E. Butler Landing — undisputed monarch of Jezero Crater!",
	},
	{
		id: "mars_odyssey_250m",
		levelId: "mars_jezero",
		title: "Red Planet Odyssey (250m)",
		description:
			"Accumulate 250 meters of overland or aerial traverse across the 960×960 m Jezero Crater map.",
		icon: "🧭",
		suitability: "all",
		suitabilityLabel: "Planetary Odometer",
		jokeQuote:
			"250 Martian meters logged — officially faster than Perseverance's daily Sol drive!",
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
		sfx:
			| "portal-activate"
			| "portal-reveal"
			| "portal-impact"
			| "portal-awaken"
			| "select",
	) => void;
	readonly onEnterPortal?: (portal: LevelPortalSpec) => void;
};

export function findTriggeredLevelPortal(
	tx: number,
	ty: number,
	tz: number,
	portals: readonly LevelPortalSpec[] | undefined,
): LevelPortalSpec | undefined {
	if (!portals || portals.length === 0) {
		return undefined;
	}
	for (const portal of portals) {
		const dx = tx - portal.posThree[0];
		const dy = ty - portal.posThree[1];
		const dz = tz - portal.posThree[2];
		const cy = Math.cos(portal.yawRad);
		const sy = Math.sin(portal.yawRad);
		const localX = dx * cy - dz * sy;
		const localZ = dx * sy + dz * cy;
		if (
			Math.abs(localX) <= portal.triggerHalfSizeThree[0] &&
			Math.abs(dy) <= portal.triggerHalfSizeThree[1] &&
			Math.abs(localZ) <= portal.triggerHalfSizeThree[2]
		) {
			return portal;
		}
	}
	return undefined;
}

const PORTAL_TRANSIT_COOLDOWN_MS = 2400;

export class LevelInteractionTracker {
	readonly #storage: InteractionStorageLike | null;
	readonly #unlockedBy = new Map<string, RobotModelId>();
	readonly #rescuedSurvivors = new Set<string>();

	#levelId: SimulatorLevelId = "v2_lab";
	#robotModel: RobotModelId = "v2";
	#portals: readonly LevelPortalSpec[] = [];
	#insidePortalId: string | null = null;
	#portalCooldownUntilMs = 0;

	// Per-run resettable state
	readonly #thresholdsCrossed = new Set<number>();
	readonly #slalomConesPassed = new Set<number>();
	readonly #canyonTrailStage = new Map<string, number>();
	readonly #notifiedSurvivorsThisRun = new Set<string>();
	readonly #insideBodyIds = new Set<string>();
	#marsDeltaStage = 0;
	#marsOdometerM = 0;
	#marsLastPosXZ: readonly [number, number] | null = null;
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
			if (raw) {
				const parsed = JSON.parse(raw) as Record<string, string>;
				for (const [k, v] of Object.entries(parsed)) {
					if (VALID_PERSISTED_ROBOT_IDS.has(v)) {
						this.#unlockedBy.set(k, v as RobotModelId);
					}
				}
			}
			const rawSurv = this.#storage.getItem(RESCUED_SURVIVORS_STORAGE_KEY);
			if (rawSurv) {
				const survIds = JSON.parse(rawSurv) as unknown;
				if (Array.isArray(survIds)) {
					const validIds = new Set(RUINED_CITY_SURVIVORS.map((s) => s.id));
					for (const item of survIds) {
						if (typeof item === "string" && validIds.has(item)) {
							this.#rescuedSurvivors.add(item);
						}
					}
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
			this.#storage.setItem(
				RESCUED_SURVIVORS_STORAGE_KEY,
				JSON.stringify([...this.#rescuedSurvivors]),
			);
		} catch {
			// Ignore storage quota restrictions
		}
	}

	setContext(
		levelId: SimulatorLevelId,
		robotModel: RobotModelId,
		portals?: readonly LevelPortalSpec[],
	): void {
		const levelChanged = levelId !== this.#levelId;
		this.#levelId = levelId;
		this.#robotModel = robotModel;
		if (portals !== undefined) {
			this.#portals = portals;
		} else if (levelChanged) {
			this.#portals = [];
		}
		if (levelChanged) {
			this.#insidePortalId = null;
			this.resetRunState();
		}
	}

	setPortals(portals: readonly LevelPortalSpec[] | undefined): void {
		this.#portals = portals ?? [];
		this.#insidePortalId = null;
	}

	resetRunState(): void {
		this.#thresholdsCrossed.clear();
		this.#slalomConesPassed.clear();
		this.#canyonTrailStage.clear();
		this.#notifiedSurvivorsThisRun.clear();
		this.#insideBodyIds.clear();
		this.#marsDeltaStage = 0;
		this.#marsOdometerM = 0;
		this.#marsLastPosXZ = null;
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
		this.#insidePortalId = null;
	}

	clearSavedAchievements(): void {
		this.#unlockedBy.clear();
		this.#rescuedSurvivors.clear();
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
		const baseRootH = getRobotModelDescriptor(this.#robotModel).spawnZ;
		const elevAboveFloor = ty - baseRootH;
		const props = telemetry.dynamicProps;

		// In-world level doorway / waypoint transit portals (accessible directly to autonomous robots)
		if (this.#portals.length > 0 && !this.#shortCircuitActive) {
			const hitPortal = findTriggeredLevelPortal(tx, ty, tz, this.#portals);
			if (!hitPortal) {
				this.#insidePortalId = null;
			} else if (
				hitPortal.id !== this.#insidePortalId &&
				nowMs >= this.#portalCooldownUntilMs
			) {
				this.#insidePortalId = hitPortal.id;
				this.#portalCooldownUntilMs = nowMs + PORTAL_TRANSIT_COOLDOWN_MS;
				callbacks.onPlaySfx("portal-activate");
				this.#pushBanner(
					"info",
					"🌀",
					`Waypoint Transit · ${hitPortal.label}`,
					`Transporting robot to ${hitPortal.label} (${hitPortal.subtitle})...`,
					nowMs,
				);
				callbacks.onEnterPortal?.(hitPortal);
				return true;
			}
		}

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
		} else if (this.#levelId === "mars_jezero") {
			dirty =
				this.#stepMarsJezero(
					tx,
					ty,
					tz,
					elevAboveFloor,
					props,
					nowMs,
					callbacks,
				) || dirty;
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
				getRobotModelDescriptor(this.#robotModel).massKg < 1.5 &&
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

	#triggerFallHazard(
		icon: string,
		title: string,
		reason: string,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		if (this.#shortCircuitActive || nowMs < this.#shortCircuitCooldownUntilMs) {
			return false;
		}
		this.#shortCircuitActive = true;
		this.#shortCircuitCooldownUntilMs = nowMs + 3200;
		callbacks.onPlaySfx("portal-impact");
		this.#pushBanner("hazard", icon, title, reason, nowMs);
		callbacks.onShortCircuitHazard(reason);
		return true;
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

		// Track progression across all 6 Named Proving Ground Trails
		for (const trail of CANYON_TRAILS) {
			const stage = this.#canyonTrailStage.get(trail.achievementId) ?? 0;
			if (stage >= trail.waypoints.length) {
				continue;
			}
			const wp = trail.waypoints[stage];
			if (!wp) continue;
			const inHorizontal = Math.hypot(tx - wp.x, tz - wp.z) <= wp.r;
			const minOk = wp.minY === undefined || ty >= wp.minY;
			const maxOk = wp.maxY === undefined || ty <= wp.maxY;
			if (inHorizontal && minOk && maxOk) {
				const nextStage = stage + 1;
				this.#canyonTrailStage.set(trail.achievementId, nextStage);
				dirty = true;
				if (nextStage >= trail.waypoints.length) {
					this.#unlock(trail.achievementId, nowMs, callbacks);
				} else {
					callbacks.onPlaySfx("select");
					this.#pushBanner(
						"info",
						"🧭",
						`${trail.trailName} · Waypoint ${nextStage}/${trail.waypoints.length}`,
						"Trail marker logged — keep pushing toward the trail finish cairn!",
						nowMs,
					);
				}
			}
		}

		// Balanced Sandstone Boulder near Devil's Kettle Sinkhole
		const boulder = findProp(props, "dyn_canyon_boulder");
		if (boulder && boulder.posMj[2] < -0.6) {
			if (this.#unlock("canyon_rockfall", nowMs, callbacks)) dirty = true;
		}

		// Sinkholes, Scorpion Crevasse & Canyon Abyss Fall Hazards (safe down to -1.5m Serpent Wash!)
		if (ty < -2.35) {
			let title = "CANYON ABYSS FALL!";
			let reason =
				"Wile E. Coyote gravity check complete! Canyon floor is 9.5 m down — resetting to crossroads...";
			if (Math.hypot(tx - -3.05, tz - 3.85) <= 2.2) {
				title = "PLUNGED INTO DEVIL'S KETTLE!";
				reason =
					"Swallowed by Devil's Kettle Sinkhole (-8.3 m)! Resetting robot to trailhead crossroads...";
			} else if (Math.hypot(tx - -6.75, tz - -1.55) <= 2.5) {
				title = "SLID INTO SARLACC FUNNEL PIT!";
				reason =
					"Caught by the sloped sandstone lip of Sarlacc Funnel Pit! Resetting to trailhead...";
			} else if (Math.hypot(tx - 7.9, tz - 3.88) <= 2.4) {
				title = "FELL INTO SCORPION CREVASSE!";
				reason =
					"Missed the 24 cm Scorpion Gap leap! Future spring-leg firmware recommended — resetting...";
			} else if (Math.hypot(tx - 5.55, tz - 10.65) <= 2.3) {
				title = "DROPPED INTO ABYSSAL EYE SINKHOLE!";
				reason =
					"Abyssal Eye Sinkhole claimed another test chassis! Resetting to trailhead...";
			} else if (Math.hypot(tx - -9.45, tz - 13.45) <= 2.1) {
				title = "PLUNGED INTO WINDOW RIM SINKHOLE!";
				reason =
					"So close to Whispering Hoodoo Point — watch that sinkhole rim! Resetting...";
			}
			if (this.#triggerFallHazard("🕳️", title, reason, nowMs, callbacks)) {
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

		// 1. Structural USAR Challenges (evaluated first so survivor/casualty banners take visual priority)
		if (Math.abs(tx) <= 2.3 && Math.abs(tz - 7.8) <= 1.2 && ty >= 0.38) {
			if (this.#unlock("ruins_overpass", nowMs, callbacks)) dirty = true;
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

		// 2. Casualty Bodies -> Dark-humor "nothing to rescue" triage messages!
		for (const body of RUINED_CITY_BODIES) {
			const dist = Math.hypot(tx - body.x, tz - body.z);
			if (dist <= 1.08) {
				if (!this.#insideBodyIds.has(body.id)) {
					this.#insideBodyIds.add(body.id);
					const unlockedFirst = this.#unlock(
						"ruins_grim_triage",
						nowMs,
						callbacks,
					);
					if (!unlockedFirst) {
						callbacks.onPlaySfx("select");
					}
					this.#pushBanner(
						"joke",
						"💀",
						"Casualty Triage · Nothing to Rescue",
						body.darkHumorMessage,
						nowMs,
					);
					dirty = true;
				}
			} else if (dist > 1.55 && this.#insideBodyIds.has(body.id)) {
				this.#insideBodyIds.delete(body.id);
			}
		}

		// 3. Living Human Survivors -> increment Humans Rescued counter & summon larger rescue drone!
		for (const surv of RUINED_CITY_SURVIVORS) {
			const dist = Math.hypot(tx - surv.x, tz - surv.z);
			const heightOk = surv.minY === undefined || ty >= surv.minY;
			if (dist <= 1.15 && heightOk) {
				if (!this.#rescuedSurvivors.has(surv.id)) {
					this.#rescuedSurvivors.add(surv.id);
					this.#notifiedSurvivorsThisRun.add(surv.id);
					this.#savePersisted();
					dirty = true;

					const rescuedCount = this.#rescuedSurvivors.size;
					const total = RUINED_CITY_SURVIVORS.length;
					if (rescuedCount === 1) {
						this.#unlock("ruins_first_rescue", nowMs, callbacks);
					}
					if (rescuedCount >= total) {
						this.#unlock("ruins_all_survivors", nowMs, callbacks);
					} else {
						callbacks.onPlaySfx("portal-reveal");
					}
					this.#pushBanner(
						"achievement",
						"🛟",
						`Human Rescued (${rescuedCount}/${total}) · Calling Larger Rescue Drone`,
						surv.rescueMessage,
						nowMs,
					);
				} else if (!this.#notifiedSurvivorsThisRun.has(surv.id)) {
					this.#notifiedSurvivorsThisRun.add(surv.id);
					callbacks.onPlaySfx("select");
					this.#pushBanner(
						"info",
						"🛟",
						`Survivor Beacon Active (${this.#rescuedSurvivors.size}/${RUINED_CITY_SURVIVORS.length})`,
						surv.rescueMessage,
						nowMs,
					);
					dirty = true;
				}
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

	#stepMarsJezero(
		tx: number,
		ty: number,
		tz: number,
		elevAboveFloor: number,
		props: readonly DynamicPropPose[] | undefined,
		nowMs: number,
		callbacks: InteractionStepCallbacks,
	): boolean {
		let dirty = false;

		// 1. Planetary Odometer (250m cumulative traverse across 960x960m Jezero Crater)
		if (this.#marsLastPosXZ === null) {
			this.#marsLastPosXZ = [tx, tz];
		} else {
			const stepDist = Math.hypot(
				tx - this.#marsLastPosXZ[0],
				tz - this.#marsLastPosXZ[1],
			);
			// Ignore instantaneous reset teleports (> 8m in a single 20ms frame)
			if (stepDist >= 0.08 && stepDist < 8.0) {
				const prevMetersInt = Math.floor(this.#marsOdometerM);
				this.#marsOdometerM += stepDist;
				this.#marsLastPosXZ = [tx, tz];
				if (Math.floor(this.#marsOdometerM) !== prevMetersInt) {
					dirty = true;
				}
				if (this.#marsOdometerM >= 250.0) {
					if (this.#unlock("mars_odyssey_250m", nowMs, callbacks)) {
						dirty = true;
					}
				}
			} else if (stepDist >= 8.0) {
				this.#marsLastPosXZ = [tx, tz];
			}
		}

		// 2. Adirondack Basalt Proving Bench (-23.4, -19.0, top +0.54m)
		if (Math.hypot(tx - -23.4, tz - -19.0) <= 3.6 && elevAboveFloor >= 0.34) {
			if (this.#unlock("mars_rock_garden", nowMs, callbacks)) dirty = true;
		}

		// 3. Three Forks Sample Depot (+36, +28, pad radius 2.6m) — roll/nudge either Titanium Sample Tube onto pad!
		for (const tubeId of ["dyn_mars_tube_alpha", "dyn_mars_tube_beta"]) {
			const tube = findProp(props, tubeId);
			if (tube) {
				const px = tube.posMj[1];
				const pz = tube.posMj[0];
				if (Math.hypot(px - 36.0, pz - 28.0) <= 2.65) {
					if (this.#unlock("mars_sample_cache", nowMs, callbacks)) dirty = true;
				}
			}
		}

		// 4. Wright Brothers Airfield (+72, -18, 22m x 13m runway strip)
		if (Math.abs(tx - 72.0) <= 11.5 && Math.abs(tz - -18.0) <= 7.0) {
			if (this.#unlock("mars_wright_airfield", nowMs, callbacks)) dirty = true;
		}

		// 5. Skycrane Descent Stage Wreck (+118, -96)
		if (Math.hypot(tx - 118.0, tz - -96.0) <= 7.5) {
			if (this.#unlock("mars_skycrane_wreck", nowMs, callbacks)) dirty = true;
		}

		// 6. Belva Impact Crater Floor & Iron Meteorite (+165, +140, bowl floor ~ -10.3m)
		if (Math.hypot(tx - 165.0, tz - 140.0) <= 14.0 && ty <= -6.5) {
			if (this.#unlock("mars_belva_crater", nowMs, callbacks)) dirty = true;
		}

		// 7. 3-Waypoint Neretva Ancient River-Delta Trail
		const deltaWaypoints: readonly [number, number, number][] = [
			[-115.0, -150.0, 12.0],
			[-210.0, -230.0, 13.0],
			[-310.0, -295.0, 15.0],
		];
		if (this.#marsDeltaStage < deltaWaypoints.length) {
			const wp = deltaWaypoints[this.#marsDeltaStage];
			if (wp && Math.hypot(tx - wp[0], tz - wp[1]) <= wp[2]) {
				this.#marsDeltaStage += 1;
				dirty = true;
				if (this.#marsDeltaStage >= deltaWaypoints.length) {
					this.#unlock("mars_delta_terrace", nowMs, callbacks);
				} else {
					callbacks.onPlaySfx("select");
					this.#pushBanner(
						"info",
						"🌊",
						`Ancient River Delta Trail · Waypoint ${this.#marsDeltaStage}/3`,
						"Alluvial fan marker logged — keep climbing NW toward the Delta Terrace Overlook!",
						nowMs,
					);
				}
			}
		}

		// 8. Summit of Kodiak Butte (-314, +93, plateau Y ~ +77.2m)
		if (Math.hypot(tx - -314.0, tz - 93.0) <= 22.0 && ty >= 72.0) {
			if (this.#unlock("mars_kodiak_summit", nowMs, callbacks)) dirty = true;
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
			} else if (!unlocked && this.#levelId === "ruined_city") {
				if (def.id === "ruins_all_survivors") {
					progressText = `${this.#rescuedSurvivors.size} / ${RUINED_CITY_SURVIVORS.length} living humans rescued`;
				}
			} else if (!unlocked && this.#levelId === "canyon_sunset") {
				const trail = CANYON_TRAILS.find((t) => t.achievementId === def.id);
				const stage = this.#canyonTrailStage.get(def.id) ?? 0;
				if (trail && stage > 0) {
					progressText = `On trail · Waypoint ${stage} / ${trail.waypoints.length} reached`;
				}
			} else if (!unlocked && this.#levelId === "mars_jezero") {
				if (def.id === "mars_odyssey_250m" && this.#marsOdometerM >= 1) {
					progressText = `${Math.min(250, Math.floor(this.#marsOdometerM))} / 250 m traversed`;
				} else if (
					def.id === "mars_delta_terrace" &&
					this.#marsDeltaStage > 0
				) {
					progressText = `On delta fan · Waypoint ${this.#marsDeltaStage} / 3 reached`;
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

		const isRuins = this.#levelId === "ruined_city";
		return {
			achievements,
			unlockedCount,
			totalCount: achievements.length,
			humansRescuedCount: isRuins ? this.#rescuedSurvivors.size : 0,
			humansTotalCount: isRuins ? RUINED_CITY_SURVIVORS.length : 0,
			rescuedSurvivorIds: isRuins ? [...this.#rescuedSurvivors] : [],
			destroyButtonPressed: this.#destroyButtonPressed,
			plantWatered: this.#plantWatered,
			waterSpillActive: this.#waterSpillActive,
			waterSpillPosThree: this.#waterSpillPosThree,
			shortCircuitActive: this.#shortCircuitActive,
			activeBanner: this.#activeBanner,
		};
	}
}
