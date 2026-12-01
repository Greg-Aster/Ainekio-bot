/**
 * Pure-TypeScript Web Gamepad API normalizer & edge-trigger controller for
 * PS4 DualShock 4, PS5 DualSense, Xbox, Switch Pro, and generic USB/Bluetooth
 * controllers on simulator.ainek.io.
 *
 * Handles both W3C `"standard"` browser mappings (Chrome, Edge, Safari, macOS)
 * and raw Sony DualShock 4 / DualSense HID layouts (Firefox on Linux/Windows
 * where `axes[2]`/`axes[5]` are triggers and `axes[3]`/`axes[4]` are Right Stick).
 */

export type GamepadBrand = "ps4" | "ps5" | "xbox" | "switch" | "generic";

export type GamepadProfile = {
	readonly index: number;
	readonly rawId: string;
	readonly brand: GamepadBrand;
	readonly shortLabel: string;
	readonly displayName: string;
	readonly isStandardMapping: boolean;
};

export type GamepadButtonId =
	| "south" // PS Cross (✕) / Xbox A
	| "east" // PS Circle (○) / Xbox B
	| "west" // PS Square (□) / Xbox X
	| "north" // PS Triangle (△) / Xbox Y
	| "l1"
	| "r1"
	| "share"
	| "options"
	| "l3"
	| "r3"
	| "dpadUp"
	| "dpadDown"
	| "dpadLeft"
	| "dpadRight";

export type GamepadLikeButton = {
	readonly pressed: boolean;
	readonly value: number;
};

export type GamepadLike = {
	readonly index: number;
	readonly id: string;
	readonly connected: boolean;
	readonly mapping: string;
	readonly axes: readonly number[];
	readonly buttons: readonly GamepadLikeButton[];
	readonly vibrationActuator?: {
		playEffect?: (
			type: string,
			params: {
				startDelay?: number;
				duration: number;
				weakMagnitude: number;
				strongMagnitude: number;
			},
		) => Promise<unknown>;
	} | null;
};

export type NormalizedGamepadFrame = {
	readonly profile: GamepadProfile;
	/** Left stick X: -1 (left) .. +1 (right), radial deadzone applied */
	readonly leftX: number;
	/** Left stick Y: -1 (up/forward) .. +1 (down/reverse), radial deadzone applied */
	readonly leftY: number;
	/** Right stick X: -1 (left) .. +1 (right), radial deadzone applied */
	readonly rightX: number;
	/** Right stick Y: -1 (up) .. +1 (down), radial deadzone applied */
	readonly rightY: number;
	/** Left analog trigger: 0..1 */
	readonly l2: number;
	/** Right analog trigger: 0..1 */
	readonly r2: number;
	readonly pressed: Readonly<Record<GamepadButtonId, boolean>>;
	/** Buttons newly pressed on this frame (rising edge) */
	readonly justPressed: readonly GamepadButtonId[];
};

const STICK_DEADZONE = 0.14;

export function detectGamepadProfile(pad: {
	readonly index: number;
	readonly id: string;
	readonly mapping: string;
}): GamepadProfile {
	const id = pad.id || "Unknown Controller";
	const lower = id.toLowerCase();
	const isStandardMapping = pad.mapping === "standard";

	if (
		lower.includes("dualsense") ||
		lower.includes("ps5") ||
		(lower.includes("054c") &&
			(lower.includes("0ce6") || lower.includes("0df2")))
	) {
		return {
			index: pad.index,
			rawId: id,
			brand: "ps5",
			shortLabel: "PS5",
			displayName: "PS5 DualSense",
			isStandardMapping,
		};
	}

	if (
		lower.includes("dualshock") ||
		lower.includes("ps4") ||
		lower.includes("054c") ||
		lower.includes("playstation") ||
		lower.includes("sony") ||
		lower.includes("wireless controller")
	) {
		return {
			index: pad.index,
			rawId: id,
			brand: "ps4",
			shortLabel: "PS4",
			displayName: "PS4 DualShock 4",
			isStandardMapping,
		};
	}

	if (
		lower.includes("xbox") ||
		lower.includes("xinput") ||
		lower.includes("045e")
	) {
		return {
			index: pad.index,
			rawId: id,
			brand: "xbox",
			shortLabel: "XBOX",
			displayName: "Xbox Controller",
			isStandardMapping,
		};
	}

	if (
		lower.includes("057e") ||
		lower.includes("pro controller") ||
		lower.includes("joy-con") ||
		lower.includes("nintendo")
	) {
		return {
			index: pad.index,
			rawId: id,
			brand: "switch",
			shortLabel: "SWITCH",
			displayName: "Switch Controller",
			isStandardMapping,
		};
	}

	return {
		index: pad.index,
		rawId: id,
		brand: "generic",
		shortLabel: "PAD",
		displayName: "USB / Bluetooth Gamepad",
		isStandardMapping,
	};
}

function applyRadialDeadzone(
	rawX: number,
	rawY: number,
	deadzone = STICK_DEADZONE,
): readonly [number, number] {
	const x = Number.isFinite(rawX) ? Math.max(-1, Math.min(1, rawX)) : 0;
	const y = Number.isFinite(rawY) ? Math.max(-1, Math.min(1, rawY)) : 0;
	const mag = Math.hypot(x, y);
	if (mag <= deadzone) {
		return [0, 0];
	}
	const scaled = Math.min(1, (mag - deadzone) / (1 - deadzone));
	return [(x / mag) * scaled, (y / mag) * scaled];
}

function btnPressed(
	buttons: readonly GamepadLikeButton[],
	idx: number,
): boolean {
	const b = buttons[idx];
	if (!b) return false;
	return Boolean(b.pressed || b.value > 0.55);
}

function clamp01(v: number): number {
	if (!Number.isFinite(v)) return 0;
	return Math.max(0, Math.min(1, v));
}

export class GamepadPoller {
	readonly #prevPressed = new Set<GamepadButtonId>();
	#activeIndex: number | null = null;

	reset(): void {
		this.#prevPressed.clear();
		this.#activeIndex = null;
	}

	/**
	 * Select the primary connected gamepad and normalize sticks, triggers,
	 * buttons, and rising-edge `justPressed` events.
	 */
	poll(
		pads: readonly (GamepadLike | null | undefined)[] | null | undefined,
	): NormalizedGamepadFrame | null {
		if (!pads || pads.length === 0) {
			if (this.#activeIndex !== null) {
				this.reset();
			}
			return null;
		}

		let activePad: GamepadLike | null = null;
		if (this.#activeIndex !== null) {
			const candidate = pads[this.#activeIndex];
			if (candidate?.connected) {
				activePad = candidate;
			}
		}
		if (!activePad) {
			for (const p of pads) {
				if (p?.connected) {
					activePad = p;
					break;
				}
			}
		}
		if (!activePad) {
			if (this.#activeIndex !== null) {
				this.reset();
			}
			return null;
		}

		if (this.#activeIndex !== activePad.index) {
			this.#prevPressed.clear();
			this.#activeIndex = activePad.index;
		}

		const profile = detectGamepadProfile(activePad);
		const axes = activePad.axes;
		const buttons = activePad.buttons;

		const isRawSonyHid =
			!profile.isStandardMapping &&
			(profile.brand === "ps4" || profile.brand === "ps5") &&
			axes.length >= 6;

		const [leftX, leftY] = applyRadialDeadzone(axes[0] ?? 0, axes[1] ?? 0);
		const [rightX, rightY] = isRawSonyHid
			? applyRadialDeadzone(axes[3] ?? 0, axes[4] ?? 0)
			: applyRadialDeadzone(axes[2] ?? 0, axes[3] ?? 0);

		let l2 = 0;
		let r2 = 0;
		if (isRawSonyHid) {
			// On Linux/Firefox raw DualShock 4, axes[2]/axes[5] rest at -1 once touched
			// (or 0 before first touch); gate with digital trigger buttons[6]/buttons[7]
			l2 = btnPressed(buttons, 6)
				? Math.max(0.35, clamp01(((axes[2] ?? -1) + 1) * 0.5))
				: 0;
			r2 = btnPressed(buttons, 7)
				? Math.max(0.35, clamp01(((axes[5] ?? -1) + 1) * 0.5))
				: 0;
		} else {
			l2 = clamp01(buttons[6]?.value ?? (btnPressed(buttons, 6) ? 1 : 0));
			r2 = clamp01(buttons[7]?.value ?? (btnPressed(buttons, 7) ? 1 : 0));
		}

		// D-pad axes fallback on raw HID (axes[6] = -1 left/+1 right, axes[7] = -1 up/+1 down)
		const hatX = isRawSonyHid ? axes[6] ?? 0 : 0;
		const hatY = isRawSonyHid ? axes[7] ?? 0 : 0;

		const pressed: Record<GamepadButtonId, boolean> = isRawSonyHid
			? {
					south: btnPressed(buttons, 0),
					east: btnPressed(buttons, 1),
					north: btnPressed(buttons, 2),
					west: btnPressed(buttons, 3),
					l1: btnPressed(buttons, 4),
					r1: btnPressed(buttons, 5),
					share: btnPressed(buttons, 8),
					options: btnPressed(buttons, 9),
					l3: btnPressed(buttons, 11),
					r3: btnPressed(buttons, 12),
					dpadUp: hatY < -0.5 || btnPressed(buttons, 13),
					dpadDown: hatY > 0.5 || btnPressed(buttons, 14),
					dpadLeft: hatX < -0.5 || btnPressed(buttons, 15),
					dpadRight: hatX > 0.5 || btnPressed(buttons, 16),
				}
			: {
					south: btnPressed(buttons, 0),
					east: btnPressed(buttons, 1),
					west: btnPressed(buttons, 2),
					north: btnPressed(buttons, 3),
					l1: btnPressed(buttons, 4),
					r1: btnPressed(buttons, 5),
					share: btnPressed(buttons, 8),
					options: btnPressed(buttons, 9),
					l3: btnPressed(buttons, 10),
					r3: btnPressed(buttons, 11),
					dpadUp: btnPressed(buttons, 12),
					dpadDown: btnPressed(buttons, 13),
					dpadLeft: btnPressed(buttons, 14),
					dpadRight: btnPressed(buttons, 15),
				};

		const justPressed: GamepadButtonId[] = [];
		for (const key of Object.keys(pressed) as GamepadButtonId[]) {
			if (pressed[key]) {
				if (!this.#prevPressed.has(key)) {
					justPressed.push(key);
					this.#prevPressed.add(key);
				}
			} else {
				this.#prevPressed.delete(key);
			}
		}

		return {
			profile,
			leftX,
			leftY,
			rightX,
			rightY,
			l2,
			r2,
			pressed,
			justPressed,
		};
	}
}

/**
 * Compute modulated walk speed % from base UI speed slider and analog L2/R2 triggers:
 * - L2 (precision brake) eases speed down toward 45% for balance beams & narrow ledges
 * - R2 (sprint throttle) boosts speed smoothly up toward 175% (or 100% in crab mode)
 */
export function computeGamepadWalkSpeed(
	baseSpeed: number,
	l2: number,
	r2: number,
	isCrab: boolean,
): number {
	const maxAllowed = isCrab ? 100 : 180;
	let speed = baseSpeed;
	if (r2 > 0.05) {
		speed = speed + (maxAllowed - speed) * r2;
	}
	if (l2 > 0.05) {
		const minPrecision = 42;
		speed = speed - (speed - minPrecision) * l2 * 0.85;
	}
	return Math.max(25, Math.min(maxAllowed, Math.round(speed)));
}

/**
 * Best-effort DualShock 4 / DualSense / Xbox rumble pulse.
 */
export function pulseGamepadRumble(
	pads: readonly (GamepadLike | null | undefined)[] | null | undefined,
	durationMs = 90,
	weakMagnitude = 0.25,
	strongMagnitude = 0.15,
): void {
	if (!pads) return;
	for (const pad of pads) {
		if (!pad?.connected) continue;
		const act = pad.vibrationActuator;
		if (act && typeof act.playEffect === "function") {
			try {
				void act
					.playEffect("dual-rumble", {
						startDelay: 0,
						duration: durationMs,
						weakMagnitude: clamp01(weakMagnitude),
						strongMagnitude: clamp01(strongMagnitude),
					})
					.catch(() => {});
			} catch {
				// Ignore unsupported vibration actuators
			}
			break;
		}
	}
}
