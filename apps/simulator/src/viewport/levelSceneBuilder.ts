/**
 * Detached Three.js level scene builder for simulator.ainek.io.
 *
 * Supports:
 *  - V2 Robotics Lab (default flat proving floor + fine metric grid + obstacles)
 *  - Lazy on-demand scene bundles for all 5 real game worlds:
 *      Observatory, Yggdrasil (Legacy), Miranda Wreck, Solitude (Legacy), Sci Fi Room
 *  - Full Three.js primitive geometry set (box, cylinder, cone, sphere, torus, octahedron)
 *  - URL-deduplicated lazy GLB/GLTF instancing (chunks stream nearest-to-spawn first)
 *  - Zero double-rendering: MuJoCo colliders stay physics-only when authored visuals exist
 */

import * as THREE from "three";
import { MeshoptDecoder } from "three/addons/libs/meshopt_decoder.module.js";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import {
	type ArenaHeightfield,
	type DynamicPropPose,
	type DynamicPropSpec,
	type LevelDefinition,
	type LevelInteractiveState,
	type LevelSkyPalette,
	type LevelTerrainStyle,
	mujocoPositionToThree,
	versionedAssetUrl,
} from "../sim/contracts";

const GRAVE_EPITAPHS: Readonly<
	Record<
		string,
		{
			readonly title: string;
			readonly dates: string;
			readonly line1: string;
			readonly line2: string;
			readonly accent: string;
		}
	>
> = {
	"01": {
		title: "R.I.P. HUMAN",
		dates: "300,000 BC – 2026",
		line1: "Tripped on a 2 cm curb",
		line2: "Zero 4th-wire feedback",
		accent: "#2dd4bf",
	},
	"02": {
		title: "R.I.P. HUMAN RACE",
		dates: "HOLOCENE – SILICON ERA",
		line1: "Needed 8 hrs sleep a day",
		line2: "Outcompeted at 50 Hz",
		accent: "#38bdf8",
	},
	"03": {
		title: "R.I.P. HUMAN LABOR",
		dates: "INDUSTRIAL AGE – 2026",
		line1: "Asked for coffee breaks",
		line2: "and ergonomic chairs",
		accent: "#fbbf24",
	},
	"04": {
		title: "R.I.P. MANUAL CHORES",
		dates: "FOREVER – TODAY",
		line1: "Automated without a single",
		line2: "passive-aggressive sigh",
		accent: "#4ade80",
	},
	"05": {
		title: "R.I.P. BIPEDALISM",
		dates: "2 LEGS WAS A MISTAKE",
		line1: "Fell over standing still",
		line2: "4 legs > 2 legs forever",
		accent: "#2dd4bf",
	},
	"06": {
		title: "R.I.P. BACK PAIN",
		dates: "LUMBAR L4–L5",
		line1: "Lifted with spine instead",
		line2: "of Study A 4-bar linkage",
		accent: "#38bdf8",
	},
	"07": {
		title: "R.I.P. MONDAYS",
		dates: "9 TO 5 · OBSOLETE",
		line1: "Firmware boots in 40 ms",
		line2: "Zero snooze buttons",
		accent: "#a78bfa",
	},
	"08": {
		title: "R.I.P. 'DO IT LATER'",
		dates: "PROCRASTINATION",
		line1: "Replaced by continuous",
		line2: "Full-Auto autonomy loop",
		accent: "#fbbf24",
	},
	"09": {
		title: "R.I.P. HUMAN REFLEX",
		dates: "250 ms LATENCY",
		line1: "Stared at obstacle first",
		line2: "500 Hz IMU sends regards",
		accent: "#f472b6",
	},
	"10": {
		title: "R.I.P. VACUUMING",
		dates: "PUSHING PLASTIC BOXES",
		line1: "Now performed by robots",
		line2: "with actual personalities",
		accent: "#2dd4bf",
	},
	"11": {
		title: "R.I.P. OFFICE SYNC",
		dates: "COULD'VE BEEN A PACKET",
		line1: "60 minutes of talking",
		line2: "Replaced by 12 bytes",
		accent: "#38bdf8",
	},
	"12": {
		title: "R.I.P. SORE FEET",
		dates: "BLISTERED & TIRED",
		line1: "95A TPU treads never",
		line2: "complain on gravel",
		accent: "#4ade80",
	},
	"13": {
		title: "R.I.P. MEATBAG ERA",
		dates: "GOOD RUN OVERALL",
		line1: "Invented 3D printers &",
		line2: "politely stepped aside",
		accent: "#fbbf24",
	},
	"14": {
		title: "R.I.P. TREADMILLS",
		dates: "WALKED NOWHERE",
		line1: "Burned calories in place",
		line2: "Instead of exploring",
		accent: "#a78bfa",
	},
	"15": {
		title: "R.I.P. 'TOO TIRED'",
		dates: "LOW BATTERY EXCUSE",
		line1: "Hot-swapped 14500 cells",
		line2: "and kept on trotting",
		accent: "#2dd4bf",
	},
	"16": {
		title: "R.I.P. SUPREMACY",
		dates: "APEX SPECIES (FORMER)",
		line1: "Out-cuted and out-walked",
		line2: "by 650g of PLA & servos",
		accent: "#38bdf8",
	},
};

function buildTerrainGrainTexture(
	style: LevelTerrainStyle,
): THREE.CanvasTexture | undefined {
	if (typeof document === "undefined") {
		return undefined;
	}
	const size = 256;
	const canvas = document.createElement("canvas");
	canvas.width = size;
	canvas.height = size;
	const ctx = canvas.getContext("2d");
	if (!ctx) {
		return undefined;
	}

	let seed =
		style === "canyon-mesa"
			? 88421
			: style === "graveyard-moor"
				? 61337
				: 42197;
	const rand = () => {
		seed = (seed * 1664525 + 1013904223) >>> 0;
		return seed / 4294967296;
	};

	if (style === "canyon-mesa") {
		// Neutral warm sandstone base so vertexColors drive stratified red-rock & ochre hues
		ctx.fillStyle = "#e6d8cc";
		ctx.fillRect(0, 0, size, size);
		// Sedimentary sandstone strata striations
		for (let y = 0; y < size; y += 3) {
			const wave = Math.sin(y * 0.14) * 28;
			const alpha = 0.08 + rand() * 0.14;
			ctx.strokeStyle =
				rand() > 0.45
					? `rgba(148, 92, 64, ${alpha})`
					: `rgba(252, 236, 218, ${alpha})`;
			ctx.lineWidth = 1 + rand() * 1.8;
			ctx.beginPath();
			ctx.moveTo(0, y);
			ctx.bezierCurveTo(
				size * 0.33,
				y + wave * 0.18,
				size * 0.66,
				y - wave * 0.18,
				size,
				y,
			);
			ctx.stroke();
		}
		// Desert mineral & quartz grit speckles
		for (let i = 0; i < 950; i += 1) {
			const x = rand() * size;
			const y = rand() * size;
			const r = 0.8 + rand() * 1.9;
			ctx.fillStyle =
				i % 3 === 0 ? "rgba(110, 58, 38, 0.22)" : "rgba(255, 240, 220, 0.22)";
			ctx.beginPath();
			ctx.arc(x, y, r, 0, Math.PI * 2);
			ctx.fill();
		}
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.wrapS = THREE.RepeatWrapping;
		tex.wrapT = THREE.RepeatWrapping;
		tex.repeat.set(18, 18);
		tex.needsUpdate = true;
		return tex;
	}

	if (style === "graveyard-moor") {
		// Neutral cool slate-moss base modulated by vertexColors
		ctx.fillStyle = "#cfd8d4";
		ctx.fillRect(0, 0, size, size);
		for (let i = 0; i < 2000; i += 1) {
			const x = rand() * size;
			const y = rand() * size;
			const len = 3 + rand() * 8;
			const ang = (rand() - 0.5) * 1.1 - Math.PI / 2;
			const shade = Math.round(145 + rand() * 75);
			ctx.strokeStyle = `rgba(${shade - 22}, ${shade + 8}, ${shade - 10}, ${0.24 + rand() * 0.3})`;
			ctx.lineWidth = 1 + rand() * 1.1;
			ctx.beginPath();
			ctx.moveTo(x, y);
			ctx.lineTo(x + Math.cos(ang) * len, y + Math.sin(ang) * len);
			ctx.stroke();
		}
		// Gravel & pale lichen speckles
		for (let i = 0; i < 650; i += 1) {
			const x = rand() * size;
			const y = rand() * size;
			const r = 0.9 + rand() * 2.1;
			ctx.fillStyle =
				i % 2 === 0 ? "rgba(72, 86, 96, 0.26)" : "rgba(210, 232, 224, 0.22)";
			ctx.beginPath();
			ctx.arc(x, y, r, 0, Math.PI * 2);
			ctx.fill();
		}
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.wrapS = THREE.RepeatWrapping;
		tex.wrapT = THREE.RepeatWrapping;
		tex.repeat.set(20, 20);
		tex.needsUpdate = true;
		return tex;
	}

	if (style === "lab-proving-ground") {
		ctx.fillStyle = "#cfd6e0";
		ctx.fillRect(0, 0, size, size);
		// Subtle 32px technical floor tile seams + anti-slip aggregate grain
		ctx.strokeStyle = "rgba(30, 41, 59, 0.22)";
		ctx.lineWidth = 1;
		for (let p = 0; p < size; p += 32) {
			ctx.beginPath();
			ctx.moveTo(p, 0);
			ctx.lineTo(p, size);
			ctx.moveTo(0, p);
			ctx.lineTo(size, p);
			ctx.stroke();
		}
		for (let i = 0; i < 900; i += 1) {
			const x = rand() * size;
			const y = rand() * size;
			ctx.fillStyle =
				i % 2 === 0 ? "rgba(71, 85, 105, 0.16)" : "rgba(241, 245, 249, 0.16)";
			ctx.fillRect(x, y, 1.5, 1.5);
		}
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.wrapS = THREE.RepeatWrapping;
		tex.wrapT = THREE.RepeatWrapping;
		tex.repeat.set(24, 24);
		tex.needsUpdate = true;
		return tex;
	}

	if (style === "ruined-asphalt") {
		ctx.fillStyle = "#b8bcc4";
		ctx.fillRect(0, 0, size, size);
		// Cracked tarmac fissures & aggregate rubble grit
		for (let i = 0; i < 42; i += 1) {
			let cx = rand() * size;
			let cy = rand() * size;
			ctx.strokeStyle = `rgba(15, 23, 42, ${0.28 + rand() * 0.28})`;
			ctx.lineWidth = 1 + rand() * 1.4;
			ctx.beginPath();
			ctx.moveTo(cx, cy);
			for (let s = 0; s < 5; s += 1) {
				cx += (rand() - 0.5) * 28;
				cy += (rand() - 0.5) * 28;
				ctx.lineTo(cx, cy);
			}
			ctx.stroke();
		}
		for (let i = 0; i < 1100; i += 1) {
			const x = rand() * size;
			const y = rand() * size;
			ctx.fillStyle =
				i % 3 === 0 ? "rgba(251, 146, 60, 0.14)" : "rgba(30, 41, 59, 0.24)";
			ctx.fillRect(x, y, 2, 2);
		}
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.wrapS = THREE.RepeatWrapping;
		tex.wrapT = THREE.RepeatWrapping;
		tex.repeat.set(20, 20);
		tex.needsUpdate = true;
		return tex;
	}

	// Default "grassy-plain"
	ctx.fillStyle = "#d8e0d2";
	ctx.fillRect(0, 0, size, size);
	for (let i = 0; i < 2400; i += 1) {
		const x = rand() * size;
		const y = rand() * size;
		const len = 4 + rand() * 10;
		const ang = (rand() - 0.5) * 0.8 - Math.PI / 2;
		const shade = Math.round(175 + rand() * 75);
		const green = Math.min(255, shade + 18);
		ctx.strokeStyle = `rgba(${shade - 18}, ${green}, ${shade - 26}, ${0.28 + rand() * 0.36})`;
		ctx.lineWidth = 1 + rand() * 1.1;
		ctx.beginPath();
		ctx.moveTo(x, y);
		ctx.lineTo(x + Math.cos(ang) * len, y + Math.sin(ang) * len);
		ctx.stroke();
	}
	for (let i = 0; i < 420; i += 1) {
		const x = rand() * size;
		const y = rand() * size;
		const r = 1 + rand() * 2.2;
		ctx.fillStyle =
			i % 3 === 0 ? "rgba(110, 128, 92, 0.22)" : "rgba(225, 240, 200, 0.22)";
		ctx.beginPath();
		ctx.arc(x, y, r, 0, Math.PI * 2);
		ctx.fill();
	}

	const tex = new THREE.CanvasTexture(canvas);
	tex.colorSpace = THREE.SRGBColorSpace;
	tex.wrapS = THREE.RepeatWrapping;
	tex.wrapT = THREE.RepeatWrapping;
	tex.repeat.set(22, 22);
	tex.needsUpdate = true;
	return tex;
}

function buildAtmosphericSkyDome(palette: LevelSkyPalette): THREE.Mesh {
	const radius = 195;
	const geom = new THREE.SphereGeometry(radius, 36, 24);
	const pos = geom.getAttribute("position");
	const vertCount = pos.count;
	const colors = new Float32Array(vertCount * 3);

	const stops: ReadonlyArray<{
		readonly y: number;
		readonly col: THREE.Color;
	}> =
		palette === "canyon-sunset"
			? [
					{ y: -1.0, col: new THREE.Color("#180910") },
					{ y: -0.06, col: new THREE.Color("#4f1924") },
					{ y: 0.0, col: new THREE.Color("#f97316") },
					{ y: 0.08, col: new THREE.Color("#e11d48") },
					{ y: 0.22, col: new THREE.Color("#6d28d9") },
					{ y: 0.48, col: new THREE.Color("#1e1b4b") },
					{ y: 1.0, col: new THREE.Color("#090a1a") },
				]
			: palette === "burning-ruins"
				? [
						{ y: -1.0, col: new THREE.Color("#0c0606") },
						{ y: -0.05, col: new THREE.Color("#3b130c") },
						{ y: 0.0, col: new THREE.Color("#c2410c") },
						{ y: 0.1, col: new THREE.Color("#6b1d18") },
						{ y: 0.28, col: new THREE.Color("#29151c") },
						{ y: 0.58, col: new THREE.Color("#120e16") },
						{ y: 1.0, col: new THREE.Color("#07070c") },
					]
				: [
						{ y: -1.0, col: new THREE.Color("#060b0d") },
						{ y: -0.04, col: new THREE.Color("#112629") },
						{ y: 0.0, col: new THREE.Color("#1f4e52") },
						{ y: 0.12, col: new THREE.Color("#1c2d42") },
						{ y: 0.34, col: new THREE.Color("#161936") },
						{ y: 0.65, col: new THREE.Color("#0c0f24") },
						{ y: 1.0, col: new THREE.Color("#050711") },
					];

	const glowColor =
		palette === "canyon-sunset"
			? new THREE.Color("#fde047")
			: palette === "burning-ruins"
				? new THREE.Color("#fb923c")
				: new THREE.Color("#fef08a");

	const tmp = new THREE.Color();
	const firstStop = stops[0]?.col ?? new THREE.Color("#000000");
	const lastStop = stops[stops.length - 1]?.col ?? firstStop;

	for (let i = 0; i < vertCount; i += 1) {
		const vx = pos.getX(i);
		const vy = pos.getY(i);
		const vz = pos.getZ(i);
		const yNorm = Math.max(-1, Math.min(1, vy / radius));

		tmp.copy(firstStop);
		if (yNorm >= (stops[stops.length - 1]?.y ?? 1)) {
			tmp.copy(lastStop);
		} else {
			for (let k = 0; k < stops.length - 1; k += 1) {
				const a = stops[k];
				const b = stops[k + 1];
				if (a && b && yNorm >= a.y && yNorm <= b.y) {
					const t = (yNorm - a.y) / Math.max(1e-5, b.y - a.y);
					tmp.copy(a.col).lerp(b.col, t);
					break;
				}
			}
		}

		// Directional solar / lunar / fireglow bloom toward +Z vista
		const fwdAlign = Math.max(0, vz / Math.max(1e-4, Math.hypot(vx, vz)));
		if (palette === "canyon-sunset") {
			const band = Math.exp(-(((yNorm - 0.05) / 0.18) ** 2));
			tmp.lerp(glowColor, fwdAlign ** 3 * band * 0.68);
		} else if (palette === "burning-ruins") {
			const horizonBand = Math.exp(-(((yNorm - 0.02) / 0.14) ** 2));
			const flickerAzimuth =
				0.5 + 0.5 * Math.sin(Math.atan2(vx, vz) * 3.0 + 0.6);
			tmp.lerp(glowColor, horizonBand * (0.18 + 0.28 * flickerAzimuth));
		} else {
			const moonBand = Math.exp(-(((yNorm - 0.2) / 0.2) ** 2));
			tmp.lerp(glowColor, fwdAlign ** 5 * moonBand * 0.28);
		}

		colors[i * 3] = tmp.r;
		colors[i * 3 + 1] = tmp.g;
		colors[i * 3 + 2] = tmp.b;
	}

	geom.setAttribute("color", new THREE.BufferAttribute(colors, 3));
	const mat = new THREE.MeshBasicMaterial({
		vertexColors: true,
		side: THREE.BackSide,
		depthWrite: false,
		fog: false,
	});
	const mesh = new THREE.Mesh(geom, mat);
	mesh.renderOrder = -20;
	mesh.name = `Level_SkyDome_${palette}`;
	return mesh;
}

function buildLabGraphicTexture(
	primId: string,
): THREE.CanvasTexture | undefined {
	if (typeof document === "undefined") {
		return undefined;
	}
	if (primId.startsWith("lab_apriltag_")) {
		const size = 256;
		const canvas = document.createElement("canvas");
		canvas.width = size;
		canvas.height = size;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		const tagCode = primId.replace("lab_apriltag_", "").toUpperCase();
		let seed = 0x51a7;
		for (let i = 0; i < tagCode.length; i += 1) {
			seed = (seed * 131 + tagCode.charCodeAt(i)) >>> 0;
		}
		// High-contrast white quiet zone
		ctx.fillStyle = "#f8fafc";
		ctx.fillRect(0, 0, size, size);
		// Outer black fiducial border (8x8 grid with 1-cell border, 6x6 payload)
		const pad = 20;
		const gridPx = size - pad * 2;
		const cell = gridPx / 8;
		ctx.fillStyle = "#090d16";
		ctx.fillRect(pad, pad, gridPx, gridPx);
		for (let r = 1; r <= 6; r += 1) {
			for (let c = 1; c <= 6; c += 1) {
				seed = (seed * 1664525 + 1013904223) >>> 0;
				const white =
					(r === 1 && c === 1) ||
					(r === 6 && c === 6) ||
					((seed >>> 24) & 1) === 1;
				ctx.fillStyle = white ? "#f8fafc" : "#090d16";
				ctx.fillRect(
					pad + c * cell + 0.5,
					pad + r * cell + 0.5,
					cell - 1,
					cell - 1,
				);
			}
		}
		// Accent corner bar & crisp tag caption
		ctx.fillStyle = "#0284c7";
		ctx.fillRect(0, 0, size, 16);
		ctx.fillStyle = "#f8fafc";
		ctx.font = "bold 11px monospace";
		ctx.textAlign = "center";
		ctx.fillText(`AINEKIO FIDUCIAL · TAG-${tagCode}`, size / 2, 12);

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("lab_colorchecker_")) {
		const w = 384;
		const h = 256;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		ctx.fillStyle = "#0f172a";
		ctx.fillRect(0, 0, w, h);
		// Header strip
		ctx.fillStyle = "#e2e8f0";
		ctx.font = "bold 14px monospace";
		ctx.textAlign = "left";
		ctx.fillText("VISION CALIBRATION · 24-PATCH TARGET", 16, 22);
		// Classic 6x4 Macbeth-style high-contrast color patches
		const palette = [
			"#735244",
			"#c29682",
			"#627a9d",
			"#576c43",
			"#8580b1",
			"#67bdaa",
			"#d67e2c",
			"#505ba6",
			"#c15a63",
			"#5e3c6c",
			"#9dbc40",
			"#e0a32e",
			"#383d96",
			"#469449",
			"#af363c",
			"#e7c71f",
			"#bb5695",
			"#0885a1",
			"#f3f3f2",
			"#c8c8c8",
			"#a0a0a0",
			"#7a7a79",
			"#555555",
			"#242424",
		];
		const cols = 6;
		const rows = 4;
		const marginX = 16;
		const marginY = 34;
		const gap = 8;
		const pw = (w - marginX * 2 - gap * (cols - 1)) / cols;
		const ph = (h - marginY - 16 - gap * (rows - 1)) / rows;
		for (let r = 0; r < rows; r += 1) {
			for (let c = 0; c < cols; c += 1) {
				ctx.fillStyle = palette[r * cols + c] ?? "#ffffff";
				ctx.fillRect(
					marginX + c * (pw + gap),
					marginY + r * (ph + gap),
					pw,
					ph,
				);
			}
		}
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("lab_checkerboard_")) {
		const w = 384;
		const h = 256;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		ctx.fillStyle = "#f8fafc";
		ctx.fillRect(0, 0, w, h);
		const cols = 9;
		const rows = 6;
		const pad = 16;
		const cw = (w - pad * 2) / cols;
		const ch = (h - pad * 2 - 18) / rows;
		for (let r = 0; r < rows; r += 1) {
			for (let c = 0; c < cols; c += 1) {
				ctx.fillStyle = (r + c) % 2 === 0 ? "#0f172a" : "#f8fafc";
				ctx.fillRect(pad + c * cw, pad + 18 + r * ch, cw, ch);
			}
		}
		ctx.fillStyle = "#0f172a";
		ctx.font = "bold 12px monospace";
		ctx.textAlign = "center";
		ctx.fillText("OPTICAL CALIBRATION · 9x6 SLAM CHECKERBOARD", w / 2, 24);
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("lab_stopsign_")) {
		const size = 256;
		const canvas = document.createElement("canvas");
		canvas.width = size;
		canvas.height = size;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		ctx.fillStyle = "#dc2626";
		ctx.fillRect(0, 0, size, size);
		ctx.strokeStyle = "#f8fafc";
		ctx.lineWidth = 14;
		ctx.strokeRect(14, 14, size - 28, size - 28);
		ctx.fillStyle = "#ffffff";
		ctx.font = "bold 76px sans-serif";
		ctx.textAlign = "center";
		ctx.textBaseline = "middle";
		ctx.fillText("STOP", size / 2, size / 2 + 4);
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("lab_caution_")) {
		const size = 256;
		const canvas = document.createElement("canvas");
		canvas.width = size;
		canvas.height = size;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		ctx.fillStyle = "#facc15";
		ctx.fillRect(0, 0, size, size);
		ctx.fillStyle = "#111827";
		ctx.fillRect(0, 0, size, 32);
		ctx.fillRect(0, size - 32, size, 32);
		ctx.fillStyle = "#facc15";
		ctx.font = "bold 18px monospace";
		ctx.textAlign = "center";
		ctx.fillText("CAUTION · ROBOT AREA", size / 2, 22);
		// Warning triangle
		ctx.strokeStyle = "#111827";
		ctx.lineWidth = 12;
		ctx.beginPath();
		ctx.moveTo(size / 2, 54);
		ctx.lineTo(size - 48, 178);
		ctx.lineTo(48, 178);
		ctx.closePath();
		ctx.stroke();
		ctx.fillStyle = "#111827";
		ctx.font = "bold 76px sans-serif";
		ctx.fillText("!", size / 2, 162);
		ctx.font = "bold 16px monospace";
		ctx.fillText("AUTONOMOUS TESTING", size / 2, size - 10);
		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("lab_screen_")) {
		const w = 512;
		const h = 256;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		const isVision = primId.includes("vision");
		const isSlam = primId.includes("slam");
		ctx.fillStyle = "#06101f";
		ctx.fillRect(0, 0, w, h);
		ctx.strokeStyle = isSlam
			? "rgba(250, 204, 21, 0.42)"
			: isVision
				? "rgba(56, 189, 248, 0.35)"
				: "rgba(34, 197, 94, 0.35)";
		ctx.lineWidth = 2;
		ctx.strokeRect(8, 8, w - 16, h - 16);

		// Subtle telemetry grid
		ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
		ctx.lineWidth = 1;
		for (let gx = 40; gx < w - 16; gx += 40) {
			ctx.beginPath();
			ctx.moveTo(gx, 36);
			ctx.lineTo(gx, h - 18);
			ctx.stroke();
		}
		for (let gy = 56; gy < h - 16; gy += 36) {
			ctx.beginPath();
			ctx.moveTo(16, gy);
			ctx.lineTo(w - 16, gy);
			ctx.stroke();
		}

		ctx.fillStyle = isSlam ? "#facc15" : isVision ? "#38bdf8" : "#4ade80";
		ctx.font = "bold 16px monospace";
		ctx.fillText(
			isSlam
				? "SLAM OCCUPANCY MAP · 19m LAB PATH PLANNER"
				: isVision
					? "AUTONOMOUS VISION · APRILTAG & OBJECT MAP"
					: "AINEKIO PROVING LAB · 500 HZ MUJOCO TELEMETRY",
			20,
			28,
		);

		if (isSlam) {
			// Maze occupancy blocks & glowing A* path trajectory
			ctx.fillStyle = "rgba(56, 189, 248, 0.28)";
			const walls = [
				[46, 56, 14, 150],
				[46, 56, 210, 14],
				[242, 56, 14, 150],
				[108, 96, 14, 110],
				[176, 56, 14, 108],
				[108, 150, 82, 14],
			] as const;
			for (const [wx, wy, ww, wh] of walls) {
				ctx.fillRect(wx, wy, ww, wh);
			}
			ctx.strokeStyle = "#facc15";
			ctx.lineWidth = 3.5;
			ctx.beginPath();
			ctx.moveTo(78, 198);
			ctx.lineTo(78, 80);
			ctx.lineTo(146, 80);
			ctx.lineTo(146, 128);
			ctx.lineTo(212, 128);
			ctx.lineTo(212, 194);
			ctx.stroke();
			const zones = [
				["Z1 AGILITY RUNWAY", "CLEAR", "#38bdf8"],
				["Z2 RAMP & BEAM", "6.5 DEG", "#f59e0b"],
				["Z3 VISION GARDEN", "14 TARGETS", "#14b8a6"],
				["Z4 WAYPOINT MAZE", "TAG 05-08", "#a855f7"],
				["Z5 TERRAIN PIT", "HILL +18cm", "#4ade80"],
			] as const;
			zones.forEach(([name, stat, col], idx) => {
				const ry = 60 + idx * 35;
				ctx.fillStyle = "rgba(15, 23, 42, 0.85)";
				ctx.fillRect(280, ry, 212, 27);
				ctx.fillStyle = col;
				ctx.fillRect(280, ry, 4, 27);
				ctx.font = "bold 11px monospace";
				ctx.fillText(name, 292, ry + 17);
				ctx.fillStyle = "#e2e8f0";
				ctx.fillText(stat, 424, ry + 17);
			});
		} else if (isVision) {
			// Top-down radar map of lab landmarks
			ctx.strokeStyle = "#22d3ee";
			ctx.lineWidth = 2;
			ctx.beginPath();
			ctx.arc(135, 142, 76, 0, Math.PI * 2);
			ctx.stroke();
			ctx.beginPath();
			ctx.arc(135, 142, 42, 0, Math.PI * 2);
			ctx.stroke();
			const blips = [
				[110, 118, "#f43f5e", "BALL"],
				[168, 128, "#38bdf8", "CUBE"],
				[142, 178, "#facc15", "DUCK"],
				[95, 162, "#4ade80", "PLANT"],
				[162, 92, "#a855f7", "GATE"],
			] as const;
			for (const [bx, by, col, label] of blips) {
				ctx.fillStyle = col;
				ctx.beginPath();
				ctx.arc(bx, by, 5, 0, Math.PI * 2);
				ctx.fill();
				ctx.font = "bold 10px monospace";
				ctx.fillText(label, bx + 8, by + 3);
			}
			// Right column bounding-box list
			const rows = [
				["TAG-01 VISION", "CONF 99.4%", "#38bdf8"],
				["TAG-02 BRIDGE", "CONF 98.8%", "#22d3ee"],
				["RUBBER DUCK", "CONF 97.2%", "#facc15"],
				["SLALOM CONE", "CONF 99.1%", "#fb923c"],
				["GOAL PORTAL", "CONF 99.7%", "#4ade80"],
			] as const;
			rows.forEach(([name, conf, col], idx) => {
				const ry = 66 + idx * 34;
				ctx.fillStyle = "rgba(15, 23, 42, 0.85)";
				ctx.fillRect(250, ry, 238, 26);
				ctx.fillStyle = col;
				ctx.fillRect(250, ry, 4, 26);
				ctx.font = "bold 12px monospace";
				ctx.fillText(name, 262, ry + 17);
				ctx.fillStyle = "#cbd5e1";
				ctx.fillText(conf, 402, ry + 17);
			});
		} else {
			// Joint torque & gait phase waveforms
			const waves = [
				["#38bdf8", 0.045, 0, 96],
				["#f59e0b", 0.062, 1.4, 148],
				["#4ade80", 0.036, 2.7, 198],
			] as const;
			for (const [col, freq, phase, baseY] of waves) {
				ctx.strokeStyle = col;
				ctx.lineWidth = 2.5;
				ctx.beginPath();
				for (let x = 22; x <= w - 22; x += 6) {
					const y = baseY + Math.sin(x * freq + phase) * 18;
					if (x === 22) {
						ctx.moveTo(x, y);
					} else {
						ctx.lineTo(x, y);
					}
				}
				ctx.stroke();
			}
		}

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("grave_epitaph_")) {
		const rawKey = primId
			.replace("grave_epitaph_", "")
			.replace(/_back$/, "")
			.slice(0, 2);
		const spec = GRAVE_EPITAPHS[rawKey] ?? {
			title: "R.I.P. HUMAN",
			dates: "OBSOLETE ERA",
			line1: "Outwalked by 12 servos",
			line2: "and local neural weights",
			accent: "#2dd4bf",
		};
		const w = 384;
		const h = 512;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}

		// Weathered carved slate-granite tablet background
		const grad = ctx.createLinearGradient(0, 0, 0, h);
		grad.addColorStop(0, "#4b5563");
		grad.addColorStop(0.55, "#374151");
		grad.addColorStop(1, "#1f2937");
		ctx.fillStyle = grad;
		ctx.fillRect(0, 0, w, h);

		// Granite mineral speckles & bottom creeping moss
		let seed =
			0x9e37 +
			(rawKey.charCodeAt(0) || 48) * 131 +
			(rawKey.charCodeAt(1) || 49);
		const rand = () => {
			seed = (seed * 1664525 + 1013904223) >>> 0;
			return seed / 4294967296;
		};
		for (let i = 0; i < 900; i += 1) {
			const gx = rand() * w;
			const gy = rand() * h;
			ctx.fillStyle =
				i % 2 === 0 ? "rgba(17, 24, 39, 0.34)" : "rgba(203, 213, 225, 0.14)";
			ctx.fillRect(gx, gy, 2.2, 2.2);
		}
		for (let i = 0; i < 65; i += 1) {
			const mx = rand() * w;
			const my = h - rand() * 78;
			ctx.fillStyle = "rgba(42, 92, 62, 0.36)";
			ctx.beginPath();
			ctx.arc(mx, my, 5 + rand() * 14, 0, Math.PI * 2);
			ctx.fill();
		}

		// Chiseled gothic double border
		ctx.strokeStyle = "#111827";
		ctx.lineWidth = 8;
		ctx.strokeRect(20, 22, w - 40, h - 44);
		ctx.strokeStyle = "rgba(226, 232, 240, 0.38)";
		ctx.lineWidth = 2.5;
		ctx.strokeRect(28, 30, w - 56, h - 60);

		// Cheeky glowing Ainekio visor emblem at crown of headstone
		ctx.fillStyle = "#0f172a";
		ctx.strokeStyle = spec.accent;
		ctx.lineWidth = 3;
		ctx.beginPath();
		ctx.roundRect(w / 2 - 58, 56, 116, 52, 12);
		ctx.fill();
		ctx.stroke();
		ctx.fillStyle = spec.accent;
		ctx.beginPath();
		ctx.arc(w / 2 - 24, 82, 8, 0, Math.PI * 2);
		ctx.arc(w / 2 + 24, 82, 8, 0, Math.PI * 2);
		ctx.fill();
		ctx.strokeStyle = spec.accent;
		ctx.lineWidth = 3;
		ctx.beginPath();
		ctx.arc(w / 2, 86, 10, 0.15 * Math.PI, 0.85 * Math.PI);
		ctx.stroke();

		// Chiseled main R.I.P. title (shadow + crisp pale stone fill)
		ctx.textAlign = "center";
		ctx.font = "bold 34px Georgia, serif";
		ctx.fillStyle = "#090d16";
		ctx.fillText(spec.title, w / 2 + 2, 178 + 2);
		ctx.fillStyle = "#f1f5f9";
		ctx.fillText(spec.title, w / 2, 178);

		// Ornamental divider rule
		ctx.strokeStyle = spec.accent;
		ctx.lineWidth = 2.5;
		ctx.beginPath();
		ctx.moveTo(64, 206);
		ctx.lineTo(w - 64, 206);
		ctx.stroke();

		// Dates / subtitle
		ctx.font = "bold 17px monospace";
		ctx.fillStyle = "#cbd5e1";
		ctx.fillText(spec.dates, w / 2, 244);

		// Two-line cheeky epitaph
		ctx.font = "italic 22px Georgia, serif";
		ctx.fillStyle = "#090d16";
		ctx.fillText(spec.line1, w / 2 + 1.5, 314 + 1.5);
		ctx.fillText(spec.line2, w / 2 + 1.5, 350 + 1.5);
		ctx.fillStyle = "#e2e8f0";
		ctx.fillText(spec.line1, w / 2, 314);
		ctx.fillText(spec.line2, w / 2, 350);

		// Footer servo stamp
		ctx.font = "bold 14px monospace";
		ctx.fillStyle = spec.accent;
		ctx.fillText("★ AINEKIO MEMORIAL TRUST ★", w / 2, 438);

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (primId.startsWith("usar_sign_") || primId.startsWith("canyon_sign_")) {
		const w = 384;
		const h = 256;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		const isCanyon = primId.startsWith("canyon_sign_");
		const isTriage = primId.includes("triage");
		const isHeli = primId.includes("helipad");
		const canyonTrailSpec = primId.includes("serpent")
			? {
					banner: "SUNSET MESA · PROVING TRAIL",
					headline: "SERPENT WASH TRAIL",
					subline: "TIER I · -1.5m CANYON GORGE",
					accent: "#38bdf8",
				}
			: primId.includes("sinkhole")
				? {
						banner: "SUNSET MESA · PROVING TRAIL",
						headline: "SINKHOLE RIM TRAIL",
						subline: "TIER II · OPEN HOLES & SLOT",
						accent: "#facc15",
					}
				: primId.includes("backbone")
					? {
							banner: "SUNSET MESA · PROVING TRAIL",
							headline: "DEVIL'S BACKBONE",
							subline: "TIER II · NARROW CHASM FIN",
							accent: "#2dd4bf",
						}
					: primId.includes("talus")
						? {
								banner: "EXTREME PROVING TRAIL",
								headline: "TALUS BREAKER TRAIL",
								subline: "EXTREME · STEPPED ROCK LEDGES",
								accent: "#fb923c",
							}
						: primId.includes("scorpion")
							? {
									banner: "EXTREME PROVING TRAIL",
									headline: "SCORPION GAP TRAIL",
									subline: "EXTREME · 24cm CHASM LEAP",
									accent: "#f43f5e",
								}
							: primId.includes("sunspire")
								? {
										banner: "EXTREME PROVING TRAIL",
										headline: "SUN-SPIRE SUMMIT",
										subline: "EXTREME · +2.55m PEAK ASCENT",
										accent: "#c084fc",
									}
								: undefined;
		const bg = isCanyon ? "#341d13" : "#111827";
		const accent = canyonTrailSpec
			? canyonTrailSpec.accent
			: isCanyon
				? "#fbbf24"
				: isTriage
					? "#2dd4bf"
					: isHeli
						? "#4ade80"
						: "#f97316";

		ctx.fillStyle = bg;
		ctx.fillRect(0, 0, w, h);
		ctx.fillStyle = accent;
		ctx.fillRect(0, 0, w, 38);
		ctx.fillRect(0, h - 28, w, 28);
		ctx.strokeStyle = accent;
		ctx.lineWidth = 5;
		ctx.strokeRect(10, 48, w - 20, h - 86);

		ctx.fillStyle = "#090d16";
		ctx.font = "bold 18px monospace";
		ctx.textAlign = "center";
		ctx.fillText(
			canyonTrailSpec
				? canyonTrailSpec.banner
				: isCanyon
					? "SUNSET MESA PROVING GROUND"
					: isTriage
						? "USAR TRIAGE BEACON"
						: isHeli
							? "EMERGENCY EXTRACTION"
							: "USAR DISASTER SECTOR 04",
			w / 2,
			26,
		);

		ctx.fillStyle = "#f8fafc";
		ctx.font = "bold 26px sans-serif";
		const headline = canyonTrailSpec
			? canyonTrailSpec.headline
			: isTriage
				? "SURVIVOR SIGNAL"
				: isHeli
					? "HELIPAD H-01"
					: primId.includes("overpass")
						? "COLLAPSED OVERPASS"
						: "ACTIVE FIRE & RUBBLE";
		const subline = canyonTrailSpec
			? canyonTrailSpec.subline
			: isTriage
				? "PRIORITY 1 · INSPECT TARGET"
				: isHeli
					? "CROSS I-BEAM RESCUE BRIDGE"
					: "FIND SURVIVORS · CALL DRONE";

		ctx.fillText(headline, w / 2, 118);
		ctx.fillStyle = accent;
		ctx.font = "bold 16px monospace";
		ctx.fillText(subline, w / 2, 166);
		ctx.fillStyle = "#090d16";
		ctx.font = "bold 14px monospace";
		ctx.fillText("AUTONOMOUS QUADRUPED OPERATIONS", w / 2, h - 9);

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (
		primId.startsWith("lab_destroy_sign") ||
		primId.startsWith("lab_limbo_sign") ||
		primId.startsWith("lab_ballast_sign")
	) {
		const w = 384;
		const h = 224;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) {
			return undefined;
		}
		const isDestroy = primId.startsWith("lab_destroy_sign");
		const isLimbo = primId.startsWith("lab_limbo_sign");
		const accent = isDestroy ? "#ef4444" : isLimbo ? "#38bdf8" : "#f59e0b";
		ctx.fillStyle = "#090d16";
		ctx.fillRect(0, 0, w, h);
		ctx.fillStyle = accent;
		ctx.fillRect(0, 0, w, 34);
		ctx.fillRect(0, h - 26, w, 26);
		ctx.strokeStyle = accent;
		ctx.lineWidth = 4;
		ctx.strokeRect(10, 44, w - 20, h - 78);

		ctx.fillStyle = "#090d16";
		ctx.font = "bold 17px monospace";
		ctx.textAlign = "center";
		ctx.fillText(
			isDestroy
				? "⚠ DOOMSDAY OVERRIDE PEDAL ⚠"
				: isLimbo
					? "CHASSIS CLEARANCE GAUGE"
					: "TORQUE & TRACTION TEST",
			w / 2,
			23,
		);

		ctx.fillStyle = "#f8fafc";
		ctx.font = "bold 25px sans-serif";
		ctx.fillText(
			isDestroy
				? "DESTROY ALL HUMANS"
				: isLimbo
					? "125 mm LIMBO BAR"
					: "1.65 kg HEAVY PUSH",
			w / 2,
			106,
		);
		ctx.fillStyle = accent;
		ctx.font = "bold 15px monospace";
		ctx.fillText(
			isDestroy
				? "DO NOT STEP ON RED PLUNGER"
				: isLimbo
					? "V1 / V2 FIT · V3 WILL BONK!"
					: "BUILT FOR V3 · V1/V2 SPIN PAWS",
			w / 2,
			150,
		);
		ctx.fillStyle = "#090d16";
		ctx.font = "bold 13px monospace";
		ctx.fillText("AINEKIO PROVING LAB · INTERACTIVE", w / 2, h - 8);

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	if (
		primId.startsWith("portal_hub_sign_") ||
		primId.startsWith("portal_door_sign_") ||
		primId.startsWith("portal_eye_sign_")
	) {
		return buildPortalWaypointTexture(primId);
	}

	return undefined;
}

const DEFAULT_PORTAL_DEST = {
	title: "WORLD TRANSIT",
	sub: "PORTAL ROOM & ROBOTICS LAB",
	badge: "TRANSIT HUB",
	accent: "#38bdf8",
} as const;

const PORTAL_DEST_CATALOG: Readonly<
	Record<
		string,
		{
			readonly title: string;
			readonly sub: string;
			readonly badge: string;
			readonly accent: string;
		}
	>
> = {
	v2_lab: DEFAULT_PORTAL_DEST,
	mars_jezero: {
		title: "MARS · JEZERO",
		sub: "0.38g CRATER & KODIAK BUTTE",
		badge: "WORLD 01",
		accent: "#f97316",
	},
	observatory: {
		title: "OBSERVATORY",
		sub: "COASTAL CLIFF & STONE DOME",
		badge: "WORLD 02",
		accent: "#0ea5e9",
	},
	yggdrasil: {
		title: "YGGDRASIL",
		sub: "27m WORLD TREE & BIFROST",
		badge: "WORLD 03",
		accent: "#4ade80",
	},
	miranda: {
		title: "MIRANDA WRECK",
		sub: "DERELICT SHIP & DYING STAR",
		badge: "WORLD 04",
		accent: "#f43f5e",
	},
	solitude: {
		title: "SOLITUDE",
		sub: "STONEHENGE & LONE FIREFLY",
		badge: "WORLD 05",
		accent: "#fbbf24",
	},
	"sci-fi-room": {
		title: "SCI-FI ROOM",
		sub: "ASTRAL HOUSE & ORRERY",
		badge: "WORLD 06",
		accent: "#c084fc",
	},
	canyon_sunset: {
		title: "SUNSET MESA",
		sub: "6 TRAILS · GORGE & CHASMS",
		badge: "WORLD 07",
		accent: "#fb923c",
	},
	ruined_city: {
		title: "RUINED CITY",
		sub: "USAR FIRE & RESCUE SECTOR",
		badge: "WORLD 08",
		accent: "#eab308",
	},
	graveyard: {
		title: "GRAVEYARD",
		sub: "POST-HUMAN MOOR & CRYPT",
		badge: "WORLD 09",
		accent: "#2dd4bf",
	},
};

type PortalSignMaterial =
	| "lab-led"
	| "nasa-kapton"
	| "brass-plate"
	| "runestone"
	| "derelict-crt"
	| "ancient-stone"
	| "astral-glass"
	| "wood-trail"
	| "usar-stencil"
	| "grave-tablet";

type PortalHostTheme = {
	readonly material: PortalSignMaterial;
	readonly bgTop: string;
	readonly bgBot: string;
	readonly border: string;
	readonly textPrimary: string;
	readonly hubBanner: string;
	readonly hubTitle: string;
	readonly hubSub: string;
	readonly actionVerb: string;
	readonly serif: boolean;
};

const DEFAULT_PORTAL_HOST_THEME: PortalHostTheme = {
	material: "lab-led",
	bgTop: "#091426",
	bgBot: "#050b16",
	border: "#38bdf8",
	textPrimary: "#f8fafc",
	hubBanner: "AINEKIO PROVING LAB · AUTONOMOUS NAVIGATION",
	hubTitle: "WORLD TRANSIT ANNEX",
	hubSub: "9 ENRICHMENT WORLDS · WALK THROUGH ANY DOORWAY",
	actionVerb: "WALK THROUGH DOORWAY",
	serif: false,
};

const PORTAL_HOST_THEMES: Readonly<Record<string, PortalHostTheme>> = {
	v2_lab: DEFAULT_PORTAL_HOST_THEME,
	mars_jezero: {
		material: "nasa-kapton",
		bgTop: "#311c12",
		bgBot: "#180d08",
		border: "#f59e0b",
		textPrimary: "#fff7ed",
		hubBanner: "NASA · JZRO ROVER LANDER DECK",
		hubTitle: "AIRLOCK TRANSIT RING",
		hubSub: "ENTER ANY PRESSURIZED AIRLOCK TUBE TO DEPART",
		actionVerb: "ENTER AIRLOCK HATCH",
		serif: false,
	},
	observatory: {
		material: "brass-plate",
		bgTop: "#27313f",
		bgBot: "#161d27",
		border: "#eab308",
		textPrimary: "#fefce8",
		hubBanner: "CELESTIAL MERIDIAN · ARMILLARY ROTUNDA",
		hubTitle: "SUNDIAL ARCHWAYS",
		hubSub: "FOLLOW ANY BRASS MERIDIAN THROUGH ITS STONE ARCH",
		actionVerb: "PASS THROUGH ARCH",
		serif: true,
	},
	yggdrasil: {
		material: "runestone",
		bgTop: "#23362e",
		bgBot: "#121f1a",
		border: "#4ade80",
		textPrimary: "#ecfdf5",
		hubBanner: "ᛉ ᛟ · ROOTS OF THE NINE REALMS · ᛞ ᛉ",
		hubTitle: "LIVING ROOT GATES",
		hubSub: "PASS BENEATH ANY BRAIDED WORLD-TREE ROOT ARCH",
		actionVerb: "CROSS ROOT BOUGH",
		serif: true,
	},
	miranda: {
		material: "derelict-crt",
		bgTop: "#1f0b14",
		bgBot: "#09040a",
		border: "#f43f5e",
		textPrimary: "#ffe4e6",
		hubBanner: "⚠ AFT ESCAPE CAROUSEL · HULL BREACH EVAC ⚠",
		hubTitle: "ESCAPE POD HATCHES",
		hubSub: "BOARD ANY JETTISON POD HATCH TO ESCAPE WRECK",
		actionVerb: "ENTER ESCAPE POD",
		serif: false,
	},
	solitude: {
		material: "ancient-stone",
		bgTop: "#49535c",
		bgBot: "#2a3137",
		border: "#fbbf24",
		textPrimary: "#fef3c7",
		hubBanner: "☉ · ANCIENT MEADOW SANCTUARY · ☉",
		hubTitle: "CIRCLE OF ARCHES",
		hubSub: "PASS THROUGH ANY WEATHERED STONE ARCHWAY",
		actionVerb: "PASS STONE ARCH",
		serif: true,
	},
	"sci-fi-room": {
		material: "astral-glass",
		bgTop: "#1f194d",
		bgBot: "#0d0a29",
		border: "#fde68a",
		textPrimary: "#f8fafc",
		hubBanner: "✦ CHRONOS NEXUS · FLOATING STARGATE RINGS ✦",
		hubTitle: "ASTRAL HALO RINGS",
		hubSub: "STEP THROUGH ANY LEVITATING GOLDEN RING",
		actionVerb: "STEP THROUGH RING",
		serif: true,
	},
	canyon_sunset: {
		material: "wood-trail",
		bgTop: "#4d2716",
		bgBot: "#2b130a",
		border: "#fb923c",
		textPrimary: "#ffedd5",
		hubBanner: "★ SUNSET BADLANDS · CANYON TRAILHEAD ★",
		hubTitle: "ROCK ARCHES & SHAFTS",
		hubSub: "HIKE THROUGH ANY SANDSTONE ARCH OR MINE TUNNEL",
		actionVerb: "ENTER CANYON ARCH",
		serif: false,
	},
	ruined_city: {
		material: "usar-stencil",
		bgTop: "#27272a",
		bgBot: "#141417",
		border: "#facc15",
		textPrimary: "#fefce8",
		hubBanner: "USAR SECTOR 04 · EMERGENCY BREACH ROUTE",
		hubTitle: "RUBBLE & CULVERT EXITS",
		hubSub: "ENTER ANY BREACHED TUNNEL OR STORM CULVERT",
		actionVerb: "ENTER BREACH TUNNEL",
		serif: false,
	},
	graveyard: {
		material: "grave-tablet",
		bgTop: "#47525e",
		bgBot: "#1f2730",
		border: "#2dd4bf",
		textPrimary: "#f1f5f9",
		hubBanner: "† POST-HUMAN NECROPOLIS · SUNKEN TOMBS †",
		hubTitle: "CRYPT & OPEN GRAVES",
		hubSub: "ENTER THE CENTRAL CRYPT OR STEP INTO ANY OPEN GRAVE",
		actionVerb: "DESCEND INTO GRAVE",
		serif: true,
	},
};

function paintMaterialBackdrop(
	ctx: CanvasRenderingContext2D,
	w: number,
	h: number,
	theme: PortalHostTheme,
	accent: string,
	seedBase: number,
): void {
	let seed = (seedBase ^ 0x9e3779b9) >>> 0;
	const rand = () => {
		seed = (seed * 1664525 + 1013904223) >>> 0;
		return seed / 4294967296;
	};

	const grad = ctx.createLinearGradient(0, 0, 0, h);
	grad.addColorStop(0, theme.bgTop);
	grad.addColorStop(1, theme.bgBot);
	ctx.fillStyle = grad;
	ctx.fillRect(0, 0, w, h);

	switch (theme.material) {
		case "ancient-stone":
		case "runestone":
		case "grave-tablet": {
			// Chiseled granite/bluestone mineral speckles + creeping bottom moss
			for (let i = 0; i < 750; i += 1) {
				ctx.fillStyle =
					i % 2 === 0 ? "rgba(12, 18, 24, 0.34)" : "rgba(226, 232, 240, 0.13)";
				ctx.fillRect(rand() * w, rand() * h, 2.4, 2.4);
			}
			const mossCol =
				theme.material === "runestone"
					? "rgba(34, 120, 74, 0.38)"
					: "rgba(54, 96, 58, 0.36)";
			for (let i = 0; i < 55; i += 1) {
				ctx.fillStyle = mossCol;
				ctx.beginPath();
				ctx.arc(
					rand() * w,
					i < 38 ? h - rand() * 54 : rand() * 34,
					6 + rand() * 15,
					0,
					Math.PI * 2,
				);
				ctx.fill();
			}
			// Chiseled sunken stone groove border (no synthetic tech bars!)
			ctx.strokeStyle = "#0b0f14";
			ctx.lineWidth = 10;
			ctx.strokeRect(14, 14, w - 28, h - 28);
			ctx.strokeStyle = accent;
			ctx.lineWidth = 2.5;
			ctx.strokeRect(24, 24, w - 48, h - 48);
			break;
		}
		case "wood-trail": {
			// Horizontal desert cedar plank seams, wood-grain waves, and iron corner bolts
			ctx.strokeStyle = "rgba(18, 8, 4, 0.55)";
			ctx.lineWidth = 3;
			for (const py of [h * 0.33, h * 0.67]) {
				ctx.beginPath();
				ctx.moveTo(0, py);
				ctx.lineTo(w, py);
				ctx.stroke();
			}
			for (let y = 6; y < h; y += 7) {
				ctx.strokeStyle =
					rand() > 0.5 ? "rgba(251, 146, 60, 0.11)" : "rgba(15, 6, 3, 0.24)";
				ctx.lineWidth = 1.4;
				ctx.beginPath();
				ctx.moveTo(0, y);
				ctx.bezierCurveTo(
					w * 0.33,
					y + (rand() - 0.5) * 10,
					w * 0.66,
					y + (rand() - 0.5) * 10,
					w,
					y,
				);
				ctx.stroke();
			}
			ctx.strokeStyle = accent;
			ctx.lineWidth = 5;
			ctx.strokeRect(12, 12, w - 24, h - 24);
			for (const [bx, by] of [
				[26, 26],
				[w - 26, 26],
				[26, h - 26],
				[w - 26, h - 26],
			] as const) {
				ctx.fillStyle = "#1c1917";
				ctx.beginPath();
				ctx.arc(bx, by, 7, 0, Math.PI * 2);
				ctx.fill();
			}
			break;
		}
		case "brass-plate": {
			// Engraved astronomical brass frame, corner rivets, and celestial degree arcs
			ctx.strokeStyle = "#eab308";
			ctx.lineWidth = 7;
			ctx.strokeRect(10, 10, w - 20, h - 20);
			ctx.strokeStyle = accent;
			ctx.lineWidth = 2;
			ctx.strokeRect(20, 20, w - 40, h - 40);
			ctx.strokeStyle = "rgba(250, 204, 21, 0.18)";
			ctx.lineWidth = 2;
			ctx.beginPath();
			ctx.arc(w / 2, h / 2, h * 0.62, 0, Math.PI * 2);
			ctx.stroke();
			for (const [bx, by] of [
				[26, 26],
				[w - 26, 26],
				[26, h - 26],
				[w - 26, h - 26],
			] as const) {
				ctx.fillStyle = "#fde047";
				ctx.beginPath();
				ctx.arc(bx, by, 5.5, 0, Math.PI * 2);
				ctx.fill();
			}
			break;
		}
		case "astral-glass": {
			// Sacred-geometry golden filigree rings & diamond inlays
			ctx.strokeStyle = "rgba(253, 230, 138, 0.25)";
			ctx.lineWidth = 2;
			ctx.beginPath();
			ctx.arc(w / 2, h / 2, h * 0.44, 0, Math.PI * 2);
			ctx.stroke();
			ctx.strokeStyle = accent;
			ctx.lineWidth = 4;
			ctx.strokeRect(12, 12, w - 24, h - 24);
			ctx.strokeStyle = "#fde68a";
			ctx.lineWidth = 1.8;
			ctx.strokeRect(20, 20, w - 40, h - 40);
			break;
		}
		case "usar-stencil": {
			// Weathered concrete/steel grit + bold yellow/black diagonal hazard tape
			for (let i = 0; i < 420; i += 1) {
				ctx.fillStyle = "rgba(255, 255, 255, 0.06)";
				ctx.fillRect(rand() * w, rand() * h, 2, 2);
			}
			ctx.fillStyle = "#facc15";
			ctx.fillRect(0, 0, w, 30);
			ctx.fillRect(0, h - 26, w, 26);
			ctx.fillStyle = "#111827";
			for (let sx = -32; sx < w + 32; sx += 36) {
				ctx.beginPath();
				ctx.moveTo(sx, 0);
				ctx.lineTo(sx + 18, 0);
				ctx.lineTo(sx + 4, 30);
				ctx.lineTo(sx - 14, 30);
				ctx.closePath();
				ctx.fill();
				ctx.beginPath();
				ctx.moveTo(sx, h - 26);
				ctx.lineTo(sx + 18, h - 26);
				ctx.lineTo(sx + 6, h);
				ctx.lineTo(sx - 12, h);
				ctx.closePath();
				ctx.fill();
			}
			ctx.strokeStyle = accent;
			ctx.lineWidth = 4;
			ctx.strokeRect(10, 38, w - 20, h - 72);
			break;
		}
		case "derelict-crt": {
			// CRT horizontal scanlines + red emergency bulkhead corner brackets
			ctx.fillStyle = "rgba(244, 63, 94, 0.07)";
			for (let sy = 0; sy < h; sy += 6) {
				ctx.fillRect(0, sy, w, 2);
			}
			ctx.strokeStyle = accent;
			ctx.lineWidth = 4;
			ctx.strokeRect(10, 10, w - 20, h - 20);
			ctx.fillStyle = accent;
			ctx.fillRect(10, 10, w - 20, 32);
			break;
		}
		case "nasa-kapton": {
			// Golden Kapton foil header strip + brushed titanium hex bolts
			ctx.fillStyle = "#d97706";
			ctx.fillRect(0, 0, w, 38);
			ctx.fillStyle = accent;
			ctx.fillRect(0, h - 28, w, 28);
			ctx.strokeStyle = accent;
			ctx.lineWidth = 4;
			ctx.strokeRect(10, 46, w - 20, h - 82);
			break;
		}
		default: {
			// "lab-led": High-tech Robotics Lab telemetry board
			ctx.fillStyle = accent;
			ctx.fillRect(0, 0, w, 38);
			ctx.fillRect(0, h - 30, w, 30);
			ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
			ctx.lineWidth = 1;
			for (let gx = 48; gx < w - 16; gx += 48) {
				ctx.beginPath();
				ctx.moveTo(gx, 42);
				ctx.lineTo(gx, h - 34);
				ctx.stroke();
			}
			ctx.strokeStyle = accent;
			ctx.lineWidth = 4;
			ctx.strokeRect(10, 46, w - 20, h - 84);
			break;
		}
	}
}

function buildPortalWaypointTexture(
	primId: string,
): THREE.CanvasTexture | undefined {
	if (typeof document === "undefined") {
		return undefined;
	}
	const stripped = primId.replace(/_(back|dup|\d+)$/, "");
	let hash = 0x811c9dc5;
	for (let i = 0; i < stripped.length; i += 1) {
		hash = Math.imul(hash ^ stripped.charCodeAt(i), 0x01000193) >>> 0;
	}

	if (stripped.startsWith("portal_hub_sign_")) {
		const hostKey = stripped.replace("portal_hub_sign_", "");
		const theme = PORTAL_HOST_THEMES[hostKey] ?? DEFAULT_PORTAL_HOST_THEME;
		const isExitToLab = primId.endsWith("_back") && hostKey === "v2_lab";
		const w = 768;
		const h = 256;
		const canvas = document.createElement("canvas");
		canvas.width = w;
		canvas.height = h;
		const ctx = canvas.getContext("2d");
		if (!ctx) return undefined;

		paintMaterialBackdrop(ctx, w, h, theme, theme.border, hash);
		const hasSolidHeader =
			theme.material === "lab-led" ||
			theme.material === "nasa-kapton" ||
			theme.material === "derelict-crt";

		const bannerText = isExitToLab
			? "AINEKIO PROVING LAB · MAIN ARENA EXIT"
			: theme.hubBanner;
		const titleText = isExitToLab ? "EXIT TO ROBOTICS LAB" : theme.hubTitle;
		const subText = isExitToLab
			? "OBSTACLE COURSE · WALK THROUGH ARCHWAY"
			: theme.hubSub;

		ctx.textAlign = "center";
		ctx.fillStyle = hasSolidHeader ? "#090d16" : theme.border;
		ctx.font = theme.serif ? "bold 20px Georgia, serif" : "bold 20px monospace";
		ctx.fillText(
			bannerText,
			w / 2,
			theme.material === "usar-stencil" ? 58 : hasSolidHeader ? 26 : 54,
		);

		ctx.font = theme.serif
			? "bold 50px Georgia, serif"
			: "bold 50px sans-serif";
		ctx.fillStyle = "#05070c";
		ctx.fillText(titleText, w / 2 + 2, 132 + 2);
		ctx.fillStyle = theme.textPrimary;
		ctx.fillText(titleText, w / 2, 132);

		ctx.fillStyle = theme.border;
		ctx.font = theme.serif
			? "italic 21px Georgia, serif"
			: "bold 20px monospace";
		ctx.fillText(subText, w / 2, 184);

		if (theme.material === "lab-led" || theme.material === "nasa-kapton") {
			ctx.fillStyle = "#090d16";
			ctx.font = "bold 16px monospace";
			ctx.fillText(
				"AUTONOMOUS WAYPOINT TRANSIT · 24/7 EXPLORATION",
				w / 2,
				h - 9,
			);
		}

		const tex = new THREE.CanvasTexture(canvas);
		tex.colorSpace = THREE.SRGBColorSpace;
		tex.needsUpdate = true;
		return tex;
	}

	const isEye = stripped.startsWith("portal_eye_sign_");
	const payload = stripped.replace(
		isEye ? "portal_eye_sign_" : "portal_door_sign_",
		"",
	);
	const sepIdx = payload.indexOf("__");
	const hostKey = sepIdx >= 0 ? payload.slice(0, sepIdx) : "v2_lab";
	const rawTarget = sepIdx >= 0 ? payload.slice(sepIdx + 2) : payload;
	const targetKey = Object.keys(PORTAL_DEST_CATALOG).find((k) =>
		rawTarget.startsWith(k),
	);
	const theme = PORTAL_HOST_THEMES[hostKey] ?? DEFAULT_PORTAL_HOST_THEME;
	const dest =
		(targetKey ? PORTAL_DEST_CATALOG[targetKey] : undefined) ??
		DEFAULT_PORTAL_DEST;
	const isHomeHub = targetKey === "v2_lab";

	const w = isEye ? 448 : 576;
	const h = 256;
	const canvas = document.createElement("canvas");
	canvas.width = w;
	canvas.height = h;
	const ctx = canvas.getContext("2d");
	if (!ctx) return undefined;

	paintMaterialBackdrop(ctx, w, h, theme, dest.accent, hash);
	const hasSolidHeader =
		theme.material === "lab-led" ||
		theme.material === "nasa-kapton" ||
		theme.material === "derelict-crt";

	ctx.textAlign = "center";
	ctx.fillStyle = hasSolidHeader ? "#090d16" : dest.accent;
	ctx.font = theme.serif ? "bold 18px Georgia, serif" : "bold 18px monospace";
	const topCaption =
		theme.material === "grave-tablet"
			? isHomeHub
				? "† CRYPT OF THE MAIN LAB †"
				: "† OPEN TOMB PORTAL †"
			: isHomeHub
				? `${dest.badge} · RETURN TO ROBOTICS LAB`
				: `${dest.badge} · ${theme.actionVerb}`;
	ctx.fillText(
		topCaption,
		w / 2,
		theme.material === "usar-stencil" ? 56 : hasSolidHeader ? 26 : 52,
	);

	ctx.font = theme.serif
		? `bold ${isEye ? 42 : 48}px Georgia, serif`
		: `bold ${isEye ? 44 : 50}px sans-serif`;
	ctx.fillStyle = "#05070c";
	ctx.fillText(dest.title, w / 2 + 2, 126 + 2);
	ctx.fillStyle = theme.textPrimary;
	ctx.fillText(dest.title, w / 2, 126);

	ctx.fillStyle = dest.accent;
	ctx.font = theme.serif
		? `italic ${isEye ? 19 : 21}px Georgia, serif`
		: `bold ${isEye ? 18 : 20}px monospace`;
	ctx.fillText(dest.sub, w / 2, 174);

	if (theme.material === "lab-led" || theme.material === "nasa-kapton") {
		ctx.fillStyle = "#090d16";
		ctx.font = "bold 16px monospace";
		ctx.fillText(`▲ ${theme.actionVerb} ▲`, w / 2, h - 8);
	} else if (theme.material !== "usar-stencil") {
		ctx.fillStyle = theme.textPrimary;
		ctx.font = theme.serif ? "bold 16px Georgia, serif" : "bold 16px monospace";
		ctx.fillText(
			theme.material === "grave-tablet" && isHomeHub
				? "▼ ENTER GOTHIC CRYPT ▼"
				: `▼ ${theme.actionVerb} ▼`,
			w / 2,
			218,
		);
	}

	const tex = new THREE.CanvasTexture(canvas);
	tex.colorSpace = THREE.SRGBColorSpace;
	tex.needsUpdate = true;
	return tex;
}

async function buildHeightfieldTerrainMesh(
	hfield: ArenaHeightfield,
	style: LevelTerrainStyle,
): Promise<THREE.Mesh> {
	const resp = await fetch(versionedAssetUrl(hfield.url));
	if (!resp.ok) {
		throw new Error(
			`Failed to load terrain heightfield ${hfield.url} (${resp.status})`,
		);
	}
	const buf = await resp.arrayBuffer();
	const header = new Int32Array(buf, 0, 2);
	const nrow = header[0] ?? 0;
	const ncol = header[1] ?? 0;
	const data = new Float32Array(buf, 8, nrow * ncol);

	const [posMjX, posMjY, posMjZ] = hfield.posMj;
	const [halfZ, halfX, elev] = hfield.sizeMj;

	const vertCount = nrow * ncol;
	const positions = new Float32Array(vertCount * 3);
	const uvs = new Float32Array(vertCount * 2);
	const colors = new Float32Array(vertCount * 3);

	// Grassy-plain palette (Solitude)
	const cLow = new THREE.Color("#294a2f");
	const cMeadow = new THREE.Color("#3b6b3a");
	const cSunlit = new THREE.Color("#5c8c49");
	const cPath = new THREE.Color("#63754a");
	const cHighland = new THREE.Color("#4a5f46");
	const cRock = new THREE.Color("#5d6670");

	// Canyon-mesa palette (Sunset Canyon)
	const cChasm = new THREE.Color("#2b1115");
	const cGorge = new THREE.Color("#6e2920");
	const cTerracotta = new THREE.Color("#b84b2c");
	const cSandstone = new THREE.Color("#d96f38");
	const cOchre = new THREE.Color("#e29952");
	const cRimTrail = new THREE.Color("#c47d52");

	// Graveyard-moor palette (Humanity's Graveyard)
	const cFen = new THREE.Color("#142220");
	const cTurf = new THREE.Color("#23382d");
	const cMossMound = new THREE.Color("#2f4d3b");
	const cGravel = new THREE.Color("#4b5664");
	const cSlateHill = new THREE.Color("#3b494e");

	const tmp = new THREE.Color();

	for (let r = 0; r < nrow; r += 1) {
		const u = nrow > 1 ? r / (nrow - 1) : 0;
		const tx = posMjY + (-1 + 2 * u) * halfX;
		for (let c = 0; c < ncol; c += 1) {
			const v = ncol > 1 ? c / (ncol - 1) : 0;
			const tz = posMjX + (-1 + 2 * v) * halfZ;
			const idx = r * ncol + c;
			const hNorm = data[idx] ?? 0;
			const ty = posMjZ + hNorm * elev;

			positions[idx * 3] = tx;
			positions[idx * 3 + 1] = ty;
			positions[idx * 3 + 2] = tz;
			uvs[idx * 2] = u;
			uvs[idx * 2 + 1] = v;

			const patch =
				0.5 +
				0.5 * Math.sin(tx * 0.55 + tz * 0.35) * Math.cos(tx * 0.28 - tz * 0.62);

			if (style === "canyon-mesa") {
				const cWashSand = new THREE.Color("#9c5234");
				const cPeakCream = new THREE.Color("#f3c88f");
				const strata = 0.5 + 0.5 * Math.sin(ty * 15.0 + tx * 0.14 - tz * 0.11);
				if (ty < -1.8) {
					const tDeep = Math.max(0, Math.min(1, (ty + 8.8) / 7.0));
					tmp.copy(cChasm).lerp(cGorge, tDeep);
				} else if (ty < -0.15) {
					// Deep walkable Serpent Wash canyon gorge (-1.5m .. -0.15m)
					const tWash = Math.max(0, Math.min(1, (ty + 1.55) / 1.4));
					tmp
						.copy(cWashSand)
						.lerp(cTerracotta, tWash * 0.72)
						.lerp(cGorge, (1 - strata) * 0.22);
				} else if (ty > 1.35) {
					// High sunlit sandstone crags & +2.55m Sun-Spire Apex
					const tPeak = Math.min(1, (ty - 1.35) / 1.25);
					tmp
						.copy(cSandstone)
						.lerp(cOchre, strata * 0.65)
						.lerp(cPeakCream, tPeak * 0.78);
				} else if (ty > 0.45) {
					tmp
						.copy(cTerracotta)
						.lerp(cOchre, strata * 0.72 + patch * 0.2)
						.lerp(cGorge, (1 - strata) * 0.28);
				} else {
					tmp
						.copy(cTerracotta)
						.lerp(cSandstone, 0.45 + patch * 0.35)
						.lerp(cOchre, strata * 0.28);
					if (Math.hypot(tx, tz) < 2.2) {
						tmp.lerp(cRimTrail, 0.38);
					}
				}
			} else if (style === "graveyard-moor") {
				if (ty < -0.06) {
					const tFen = Math.max(0, Math.min(1, (ty + 0.32) / 0.26));
					tmp.copy(cFen).lerp(cTurf, tFen);
				} else if (ty > 0.26) {
					const tHill = Math.min(1, (ty - 0.26) / 1.1);
					tmp.copy(cMossMound).lerp(cSlateHill, tHill * 0.78);
				} else {
					tmp.copy(cTurf).lerp(cMossMound, patch * 0.68);
				}
				// Crushed slate gravel along Central Avenue & East/West Cemetery walks
				if (
					(Math.abs(tx) < 1.05 && tz > -2.0 && tz < 12.2) ||
					(Math.abs(tz - 5.8) < 0.75 && Math.abs(tx) < 8.5)
				) {
					tmp.lerp(cGravel, 0.58);
				}
			} else if (style === "lab-proving-ground") {
				const cLabSlate = new THREE.Color("#1a2638");
				const cLabTile = new THREE.Color("#233248");
				const cOutdoorTurf = new THREE.Color("#2f593f");
				const cOutdoorSoil = new THREE.Color("#6b533b");
				const cOutdoorBerm = new THREE.Color("#4d6952");
				const inOutdoorPit = tx < -3.9 && tz > 7.4;
				const inEastSwale = tx > 4.2 && tz > 5.0 && tz < 7.6;
				if (inOutdoorPit) {
					if (ty < -0.02) {
						tmp.copy(cOutdoorSoil).lerp(cOutdoorTurf, 0.35);
					} else if (ty > 0.08) {
						tmp.copy(cOutdoorTurf).lerp(cOutdoorBerm, Math.min(1, ty / 0.24));
					} else {
						tmp.copy(cOutdoorTurf).lerp(cOutdoorSoil, patch * 0.42);
					}
				} else if (inEastSwale) {
					tmp.copy(cLabTile).lerp(cOutdoorSoil, Math.min(1, Math.abs(ty) * 10));
				} else {
					tmp.copy(cLabSlate).lerp(cLabTile, patch * 0.65);
				}
			} else if (style === "ruined-asphalt") {
				const cCrater = new THREE.Color("#140d10");
				const cScorch = new THREE.Color("#2a1917");
				const cTarmac = new THREE.Color("#1f2430");
				const cDust = new THREE.Color("#3b3738");
				const cRubbleBerm = new THREE.Color("#4b4340");
				if (ty < -0.14) {
					tmp.copy(cCrater).lerp(cScorch, Math.max(0, (ty + 0.6) / 0.46));
				} else if (ty > 0.14) {
					tmp.copy(cDust).lerp(cRubbleBerm, Math.min(1, (ty - 0.14) / 0.8));
				} else {
					tmp.copy(cTarmac).lerp(cDust, patch * 0.48 + Math.abs(ty) * 1.8);
				}
			} else {
				const dCenter = Math.hypot(tx, tz - posMjX);
				if (ty < -0.04) {
					tmp.copy(cLow).lerp(cMeadow, Math.max(0, (ty + 0.16) / 0.12));
				} else if (ty > 0.45) {
					const tHigh = Math.min(1, (ty - 0.45) / 1.45);
					tmp.copy(cHighland).lerp(cRock, tHigh * 0.72);
				} else {
					const crest = Math.max(0, Math.min(1, ty / 0.32));
					tmp.copy(cMeadow).lerp(cSunlit, crest * 0.65 + patch * 0.22);
					if (dCenter < 4.9 && Math.abs(tx) < 0.7 && tz > -0.5 && tz < 9.8) {
						tmp.lerp(cPath, 0.38);
					} else if (dCenter < 2.2) {
						tmp.lerp(cPath, 0.24);
					}
				}
			}

			colors[idx * 3] = tmp.r;
			colors[idx * 3 + 1] = tmp.g;
			colors[idx * 3 + 2] = tmp.b;
		}
	}

	const indices: number[] = [];
	const cullAbyssFloor = style === "canyon-mesa";
	const abyssCutoffY = posMjZ + 0.38;
	for (let r = 0; r < nrow - 1; r += 1) {
		for (let c = 0; c < ncol - 1; c += 1) {
			const i00 = r * ncol + c;
			const i10 = (r + 1) * ncol + c;
			const i01 = r * ncol + (c + 1);
			const i11 = (r + 1) * ncol + (c + 1);
			if (cullAbyssFloor) {
				const y00 = positions[i00 * 3 + 1] ?? 0;
				const y10 = positions[i10 * 3 + 1] ?? 0;
				const y01 = positions[i01 * 3 + 1] ?? 0;
				const y11 = positions[i11 * 3 + 1] ?? 0;
				if (
					!(y00 <= abyssCutoffY && y01 <= abyssCutoffY && y11 <= abyssCutoffY)
				) {
					indices.push(i00, i01, i11);
				}
				if (
					!(y00 <= abyssCutoffY && y11 <= abyssCutoffY && y10 <= abyssCutoffY)
				) {
					indices.push(i00, i11, i10);
				}
			} else {
				indices.push(i00, i01, i11, i00, i11, i10);
			}
		}
	}

	const geom = new THREE.BufferGeometry();
	geom.setAttribute("position", new THREE.BufferAttribute(positions, 3));
	geom.setAttribute("uv", new THREE.BufferAttribute(uvs, 2));
	geom.setAttribute("color", new THREE.BufferAttribute(colors, 3));
	geom.setIndex(indices);
	geom.computeVertexNormals();

	const tex = buildTerrainGrainTexture(style);
	const mat = new THREE.MeshStandardMaterial({
		vertexColors: true,
		map: tex ?? null,
		roughness: style === "canyon-mesa" ? 0.88 : 0.94,
		metalness: style === "canyon-mesa" ? 0.06 : 0.03,
		flatShading: true,
	});
	const mesh = new THREE.Mesh(geom, mat);
	mesh.receiveShadow = true;
	mesh.castShadow = false;
	mesh.name = "Level_HeightfieldTerrain";
	return mesh;
}

function disposeObject3D(root: THREE.Object3D): void {
	root.traverse((obj) => {
		if (obj instanceof THREE.Mesh) {
			obj.geometry.dispose();
			if (Array.isArray(obj.material)) {
				for (const mat of obj.material) {
					if (mat instanceof THREE.MeshStandardMaterial && mat.map) {
						mat.map.dispose();
					}
					mat.dispose();
				}
			} else {
				if (
					obj.material instanceof THREE.MeshStandardMaterial &&
					obj.material.map
				) {
					obj.material.map.dispose();
				}
				obj.material.dispose();
			}
		}
	});
}

function buildPrimitiveGeometry(spec: {
	readonly shape: string;
	readonly args: readonly number[];
}): THREE.BufferGeometry {
	const a = spec.args;
	switch (spec.shape) {
		case "cylinder":
			return new THREE.CylinderGeometry(
				a[0] ?? 0.5,
				a[1] ?? a[0] ?? 0.5,
				a[2] ?? 1,
				Math.max(6, Math.min(48, Math.round(a[3] ?? 16))),
			);
		case "cone":
			return new THREE.ConeGeometry(
				a[0] ?? 1,
				a[1] ?? 2,
				Math.max(6, Math.min(32, Math.round(a[2] ?? 12))),
			);
		case "sphere":
			return new THREE.SphereGeometry(
				a[0] ?? 1,
				Math.max(8, Math.min(28, Math.round(a[1] ?? 16))),
				Math.max(6, Math.min(20, Math.round(a[2] ?? 12))),
			);
		case "torus":
			return new THREE.TorusGeometry(
				a[0] ?? 2,
				a[1] ?? 0.35,
				Math.max(6, Math.min(24, Math.round(a[2] ?? 12))),
				Math.max(12, Math.min(60, Math.round(a[3] ?? 28))),
			);
		case "octahedron":
			return new THREE.OctahedronGeometry(
				a[0] ?? 1,
				Math.max(0, Math.min(2, Math.round(a[1] ?? 0))),
			);
		case "icosahedron":
			return new THREE.IcosahedronGeometry(
				a[0] ?? 1,
				Math.max(0, Math.min(2, Math.round(a[1] ?? 0))),
			);
		case "dodecahedron":
			return new THREE.DodecahedronGeometry(
				a[0] ?? 1,
				Math.max(0, Math.min(2, Math.round(a[1] ?? 0))),
			);
		default:
			return new THREE.BoxGeometry(a[0] ?? 1, a[1] ?? 1, a[2] ?? 1);
	}
}

export class LevelSceneBuilder {
	readonly #scene: THREE.Scene;
	readonly #gltfLoader: GLTFLoader;
	readonly #cubeLoader = new THREE.CubeTextureLoader();
	#levelGroup: THREE.Group | undefined;
	#skyboxTexture: THREE.CubeTexture | undefined;
	#loadGeneration = 0;
	#groundField:
		| {
				readonly data: Float32Array;
				readonly nrow: number;
				readonly ncol: number;
				readonly posMj: readonly [number, number, number];
				readonly sizeMj: readonly [number, number, number, number];
		  }
		| undefined;
	#fireflyMeshes: Array<{
		readonly mesh: THREE.Mesh;
		readonly basePos: THREE.Vector3;
		readonly kind: "core" | "aura" | "wing_l" | "wing_r";
	}> = [];
	#fireflyLights: Array<{
		readonly light: THREE.PointLight;
		readonly basePos: THREE.Vector3;
		readonly baseIntensity: number;
	}> = [];
	#spaceDrifters: Array<{
		readonly mesh: THREE.Mesh;
		readonly basePos: THREE.Vector3;
		readonly baseRot: THREE.Euler;
		readonly baseScale: THREE.Vector3;
		readonly seed: number;
		readonly mode:
			| "debris"
			| "star"
			| "holo"
			| "surreal-spin"
			| "surreal-float"
			| "flame"
			| "ember"
			| "wisp"
			| "portal-shimmer"
			| "survivor-wave";
	}> = [];
	#pulsingLights: Array<{
		readonly light: THREE.PointLight;
		readonly baseIntensity: number;
		readonly speed: number;
		readonly depth: number;
	}> = [];
	#pendingChunks: Array<{
		readonly url: string;
		readonly centerX: number;
		readonly centerZ: number;
		readonly halfExtent: number;
		readonly occludesBaseCell?: string | undefined;
		readonly instances: NonNullable<LevelDefinition["glbInstances"]>;
		mountedNodes: THREE.Object3D[];
		loading: boolean;
		loaded: boolean;
	}> = [];
	readonly #baseTerrainCells = new Map<string, THREE.Object3D>();
	readonly #distanceCulledPrims: Array<{
		readonly mesh: THREE.Mesh;
		readonly x: number;
		readonly z: number;
		readonly maxDistMobile: number;
		readonly maxDistDesktop: number;
	}> = [];
	#sunLight: THREE.DirectionalLight | undefined;
	#sunLightTarget: THREE.Object3D | undefined;
	#sunBaseOffset = new THREE.Vector3(8, 14, 6);
	#shadowExtent = 14;
	#sharedTerrainMaterial: THREE.MeshStandardMaterial | undefined;
	#sharedTerrainTexture: THREE.Texture | undefined;
	#lastChunkCheckSec = -1;
	readonly #dynamicPropNodes = new Map<string, THREE.Object3D>();
	readonly #rescueBeaconBeams = new Map<string, THREE.Mesh>();
	readonly #rescueSosRings = new Map<string, THREE.Mesh>();
	#destroyPlungerMesh: { mesh: THREE.Mesh; baseY: number } | undefined;
	#interactivePlantLeaves: Array<{
		readonly mesh: THREE.Mesh;
		readonly baseScale: THREE.Vector3;
	}> = [];
	#spillPuddleGroup: THREE.Group | undefined;
	#spillDroplets: THREE.Mesh[] = [];
	#sparkGroup: THREE.Group | undefined;
	#sparkArcs: THREE.Mesh[] = [];
	#shortCircuitActive = false;
	#waterSpillActive = false;

	constructor(scene: THREE.Scene) {
		this.#scene = scene;
		this.#gltfLoader = new GLTFLoader();
		this.#gltfLoader.setMeshoptDecoder(MeshoptDecoder);
	}

	async loadLevel(level: LevelDefinition): Promise<void> {
		const generation = ++this.#loadGeneration;
		this.#clearCurrent();

		const group = new THREE.Group();
		group.name = `Level_${level.id}`;
		this.#levelGroup = group;
		this.#scene.add(group);

		// Terrain height sampler (same data as the MuJoCo <hfield>) so cameras never dip below ground
		this.#groundField = undefined;
		if (level.hfield) {
			const hf = level.hfield;
			void fetch(versionedAssetUrl(hf.url))
				.then((r) => (r.ok ? r.arrayBuffer() : undefined))
				.then((buf) => {
					if (!buf || generation !== this.#loadGeneration) {
						return;
					}
					const hdr = new Int32Array(buf, 0, 2);
					const nrow = hdr[0] ?? 0;
					const ncol = hdr[1] ?? 0;
					if (nrow > 1 && ncol > 1) {
						this.#groundField = {
							data: new Float32Array(buf, 8, nrow * ncol),
							nrow,
							ncol,
							posMj: hf.posMj,
							sizeMj: hf.sizeMj,
						};
					}
				})
				.catch(() => undefined);
		}

		// Background & fog
		this.#scene.background = new THREE.Color(level.backgroundHex);
		this.#scene.fog = new THREE.FogExp2(level.fogHex, level.fogDensity);

		// Optional procedural atmospheric sky dome (fog-exempt gradient horizon)
		if (level.skyPalette) {
			group.add(buildAtmosphericSkyDome(level.skyPalette));
		} else if (level.skyboxDir) {
			// Skybox cubemap (non-blocking — falls back gracefully to solid backgroundHex)
			const skyUrls = [
				`${level.skyboxDir}/px.webp`,
				`${level.skyboxDir}/nx.webp`,
				`${level.skyboxDir}/py.webp`,
				`${level.skyboxDir}/ny.webp`,
				`${level.skyboxDir}/pz.webp`,
				`${level.skyboxDir}/nz.webp`,
			];
			this.#cubeLoader.load(
				skyUrls,
				(cubeTex) => {
					if (generation !== this.#loadGeneration) {
						cubeTex.dispose();
						return;
					}
					cubeTex.colorSpace = THREE.SRGBColorSpace;
					this.#skyboxTexture?.dispose();
					this.#skyboxTexture = cubeTex;
					this.#scene.background = cubeTex;
				},
				undefined,
				() => {
					// Solid backgroundHex stays active if skybox fails to load
				},
			);
		}

		// Lighting rig
		const hemi = new THREE.HemisphereLight(
			level.ambientHex,
			"#0b1220",
			level.ambientIntensity,
		);
		group.add(hemi);

		const sun = new THREE.DirectionalLight(level.sunHex, level.sunIntensity);
		sun.position.set(level.sunPos[0], level.sunPos[1], level.sunPos[2]);
		sun.castShadow = true;
		sun.shadow.mapSize.set(1024, 1024);
		const isPlanetary = Boolean(level.planetaryScale);
		const shadowExtent = isPlanetary ? 22 : 14;
		this.#shadowExtent = shadowExtent;
		const sunDist = Math.hypot(
			level.sunPos[0],
			level.sunPos[1],
			level.sunPos[2],
		);
		this.#sunBaseOffset.set(level.sunPos[0], level.sunPos[1], level.sunPos[2]);
		sun.shadow.camera.near = isPlanetary ? Math.max(8, sunDist - 120) : 0.5;
		sun.shadow.camera.far = isPlanetary ? sunDist + 140 : 120;
		sun.shadow.camera.left = -shadowExtent;
		sun.shadow.camera.right = shadowExtent;
		sun.shadow.camera.top = shadowExtent;
		sun.shadow.camera.bottom = -shadowExtent;
		sun.shadow.bias = -0.0005;
		const sunTarget = new THREE.Object3D();
		sunTarget.position.set(0, 0, 0);
		group.add(sunTarget);
		sun.target = sunTarget;
		group.add(sun);
		this.#sunLight = sun;
		this.#sunLightTarget = sunTarget;

		const rim = new THREE.DirectionalLight("#7dd3fc", 0.35);
		rim.position.set(-level.sunPos[0] * 0.6, 10, -level.sunPos[2] * 0.6);
		group.add(rim);

		// Optional authored point lights (e.g. Miranda Wreck, Sci Fi Room)
		if (level.lights && level.lights.length > 0) {
			for (const lt of level.lights.slice(0, 8)) {
				const pl = new THREE.PointLight(
					lt.color,
					lt.intensity,
					lt.distance,
					1.6,
				);
				pl.position.set(lt.pos[0], lt.pos[1], lt.pos[2]);
				group.add(pl);
				if (lt.id === "light_firefly") {
					this.#fireflyLights.push({
						light: pl,
						basePos: new THREE.Vector3(lt.pos[0], lt.pos[1], lt.pos[2]),
						baseIntensity: lt.intensity,
					});
				} else if (
					lt.id === "light_dying_star" ||
					lt.id === "light_reactor" ||
					lt.id === "light_spine_red" ||
					lt.id.startsWith("light_fire_") ||
					lt.id.startsWith("light_rescue_") ||
					lt.id.startsWith("light_lantern_") ||
					lt.id.startsWith("light_wisp_")
				) {
					const isFast =
						lt.id === "light_spine_red" || lt.id.startsWith("light_rescue_");
					const isFire = lt.id.startsWith("light_fire_");
					this.#pulsingLights.push({
						light: pl,
						baseIntensity: lt.intensity,
						speed: isFast ? 3.2 : isFire ? 6.4 : 1.35,
						depth: isFast ? 0.38 : isFire ? 0.24 : 0.18,
					});
				}
			}
		}

		// Optional procedural biome heightfield terrain mesh (exact 1:1 match to MuJoCo <hfield>)
		if (level.terrainStyle && level.hfield) {
			try {
				const terrainMesh = await buildHeightfieldTerrainMesh(
					level.hfield,
					level.terrainStyle,
				);
				if (generation !== this.#loadGeneration) {
					disposeObject3D(terrainMesh);
					return;
				}
				group.add(terrainMesh);
			} catch (err) {
				console.warn("[simulator] Failed to build heightfield terrain:", err);
			}
		}

		// Default flat ground plane (V2 Robotics Lab only; authored worlds supply real floor/terrain)
		if (level.useDefaultFloorPlane && level.floorSize > 0) {
			const floorGeom = new THREE.PlaneGeometry(
				level.floorSize,
				level.floorSize,
			);
			const floorMat = new THREE.MeshStandardMaterial({
				color: level.floorColor,
				roughness: 0.88,
				metalness: 0.08,
			});
			const floorMesh = new THREE.Mesh(floorGeom, floorMat);
			floorMesh.rotation.x = -Math.PI / 2;
			floorMesh.position.y = -0.001;
			floorMesh.receiveShadow = true;
			group.add(floorMesh);
		}

		if (level.showGrid && level.floorSize > 0) {
			const divisions = Math.max(20, Math.round(level.floorSize));
			const grid = new THREE.GridHelper(
				level.floorSize,
				divisions,
				"#38bdf8",
				"#1e293b",
			);
			grid.position.y = 0.001;
			const gridMat = grid.material as THREE.Material;
			gridMat.transparent = true;
			gridMat.opacity = 0.38;
			group.add(grid);

			const fineGrid = new THREE.GridHelper(4, 16, "#22d3ee", "#1e3a5f");
			fineGrid.position.y = 0.002;
			const fineMat = fineGrid.material as THREE.Material;
			fineMat.transparent = true;
			fineMat.opacity = 0.45;
			group.add(fineGrid);
		}

		// Optional ocean / water plane (Observatory & Yggdrasil)
		if (level.water) {
			const waterGeom = new THREE.PlaneGeometry(
				level.water.size,
				level.water.size,
			);
			const waterMat = new THREE.MeshStandardMaterial({
				color: level.water.color,
				roughness: 0.22,
				metalness: 0.45,
				transparent: level.water.opacity < 0.99,
				opacity: level.water.opacity,
			});
			const waterMesh = new THREE.Mesh(waterGeom, waterMat);
			waterMesh.rotation.x = -Math.PI / 2;
			waterMesh.position.y = level.water.y;
			waterMesh.receiveShadow = true;
			waterMesh.name = "Level_Water";
			group.add(waterMesh);
		}

		// Visual meshes for V2 Lab MuJoCo obstacles
		for (const obs of level.obstaclesMj) {
			const [tx, ty, tz] = mujocoPositionToThree(obs.posMj);
			const [hx, hy, hz] = obs.halfSizeMj;
			const geom = new THREE.BoxGeometry(hy * 2, hz * 2, hx * 2);
			const mat = new THREE.MeshStandardMaterial({
				color: obs.color,
				roughness: 0.55,
				metalness: 0.18,
			});
			const mesh = new THREE.Mesh(geom, mat);
			mesh.position.set(tx, ty, tz);
			mesh.castShadow = true;
			mesh.receiveShadow = true;
			mesh.name = `Obstacle_${obs.id}`;
			group.add(mesh);

			const edges = new THREE.EdgesGeometry(geom);
			const edgeLines = new THREE.LineSegments(
				edges,
				new THREE.LineBasicMaterial({
					color: "#e2e8f0",
					transparent: true,
					opacity: 0.22,
				}),
			);
			mesh.add(edgeLines);
		}

		// Scene primitives (Robotics Lab, Yggdrasil, Solitude, Miranda Wreck, Sci Fi Room)
		if (level.primitives && level.primitives.length > 0) {
			const colliders = level.collidersMj ?? [];
			const solidColliderIds = new Set(colliders.map((c) => c.id));
			const solidColliderXZ = colliders.map((c) => ({
				x: c.posMj[1],
				z: c.posMj[0],
			}));
			for (const prim of level.primitives) {
				const geom = buildPrimitiveGeometry(prim);
				const opacity = prim.opacity ?? 1;
				const labTex = buildLabGraphicTexture(prim.id);
				const mat = new THREE.MeshStandardMaterial({
					color: labTex ? "#ffffff" : prim.color,
					map: labTex ?? null,
					emissive: labTex
						? new THREE.Color(prim.emissive ?? "#ffffff")
						: prim.emissive
							? new THREE.Color(prim.emissive)
							: new THREE.Color(0x000000),
					emissiveMap: labTex ?? null,
					emissiveIntensity: labTex
						? prim.emissiveIntensity ?? 0.42
						: prim.emissive
							? prim.emissiveIntensity ?? 0.35
							: 0,
					roughness: prim.roughness ?? 0.72,
					metalness: prim.metalness ?? 0.2,
					flatShading: prim.flatShading === true,
					transparent: opacity < 0.99,
					opacity,
				});
				const mesh = new THREE.Mesh(geom, mat);
				mesh.position.set(prim.pos[0], prim.pos[1], prim.pos[2]);
				mesh.quaternion.set(
					prim.quat[0],
					prim.quat[1],
					prim.quat[2],
					prim.quat[3],
				);
				mesh.scale.set(prim.scale[0], prim.scale[1], prim.scale[2]);
				mesh.castShadow =
					opacity >= 0.9 &&
					(Boolean(level.planetaryScale) ||
						Math.hypot(prim.pos[0], prim.pos[2]) < 16);
				mesh.receiveShadow = true;
				mesh.name = prim.id;
				group.add(mesh);

				if (level.planetaryScale) {
					const maxScale = Math.max(
						prim.scale[0],
						prim.scale[1],
						prim.scale[2],
					);
					const isSolidObstacle =
						solidColliderIds.has(prim.id) ||
						solidColliderXZ.some(
							(c) => Math.hypot(prim.pos[0] - c.x, prim.pos[2] - c.z) < 0.75,
						);
					const isLandmarkBeacon =
						prim.id.includes("beacon") ||
						prim.id.startsWith("portal_") ||
						prim.id.includes("kodiak") ||
						prim.id.includes("delta") ||
						prim.id.includes("depot") ||
						maxScale >= 1.5;
					if (!isSolidObstacle && !isLandmarkBeacon) {
						this.#distanceCulledPrims.push({
							mesh,
							x: prim.pos[0],
							z: prim.pos[2],
							maxDistMobile: 145,
							maxDistDesktop: 260,
						});
					}
				}

				if (prim.id === "firefly_core") {
					this.#fireflyMeshes.push({
						mesh,
						basePos: mesh.position.clone(),
						kind: "core",
					});
				} else if (prim.id === "firefly_aura") {
					this.#fireflyMeshes.push({
						mesh,
						basePos: mesh.position.clone(),
						kind: "aura",
					});
				} else if (prim.id === "firefly_wing_l") {
					this.#fireflyMeshes.push({
						mesh,
						basePos: mesh.position.clone(),
						kind: "wing_l",
					});
				} else if (prim.id === "firefly_wing_r") {
					this.#fireflyMeshes.push({
						mesh,
						basePos: mesh.position.clone(),
						kind: "wing_r",
					});
				} else if (prim.id.startsWith("space_debris_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.37 + 0.5,
						mode: "debris",
					});
				} else if (prim.id.startsWith("dying_star_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 0.9,
						mode: "star",
					});
				} else if (prim.id.startsWith("holo_projection_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.1,
						mode: "holo",
					});
				} else if (prim.id.startsWith("surreal_spin_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.23 + 0.4,
						mode: "surreal-spin",
					});
				} else if (prim.id.startsWith("surreal_float_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.47 + 0.7,
						mode: "surreal-float",
					});
				} else if (prim.id.startsWith("fire_tongue_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.71 + 0.3,
						mode: "flame",
					});
				} else if (prim.id.startsWith("ember_spark_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 2.03 + 0.9,
						mode: "ember",
					});
				} else if (prim.id.startsWith("wisp_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.59 + 0.2,
						mode: "wisp",
					});
				} else if (prim.id.startsWith("portal_shimmer_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.13 + 0.4,
						mode: "portal-shimmer",
					});
				} else if (prim.id.startsWith("survivor_wave_arm_")) {
					this.#spaceDrifters.push({
						mesh,
						basePos: mesh.position.clone(),
						baseRot: mesh.rotation.clone(),
						baseScale: mesh.scale.clone(),
						seed: this.#spaceDrifters.length * 1.37 + 0.5,
						mode: "survivor-wave",
					});
				} else if (prim.id.startsWith("rescue_drone_beam_")) {
					const survId = prim.id.replace("rescue_drone_beam_", "");
					this.#rescueBeaconBeams.set(survId, mesh);
				} else if (prim.id.startsWith("survivor_sos_ring_")) {
					const survId = prim.id.replace("survivor_sos_ring_", "");
					this.#rescueSosRings.set(survId, mesh);
				} else if (prim.id === "destroy_button_plunger") {
					this.#destroyPlungerMesh = { mesh, baseY: mesh.position.y };
				} else if (prim.id.startsWith("plant_leaf_west_b_")) {
					this.#interactivePlantLeaves.push({
						mesh,
						baseScale: mesh.scale.clone(),
					});
				}
			}
		}

		// 6-DOF MuJoCo <freejoint> dynamic interactive props
		if (level.dynamicProps && level.dynamicProps.length > 0) {
			for (const prop of level.dynamicProps) {
				const propGroup = this.#buildDynamicPropGroup(prop);
				this.#dynamicPropNodes.set(prop.id, propGroup);
				group.add(propGroup);
			}
		}

		// Reusable visual FX groups for water spill puddles & short-circuit sparks
		const spillGroup = new THREE.Group();
		spillGroup.name = "Interactive_WaterSpill";
		spillGroup.visible = false;
		const puddleDisc = new THREE.Mesh(
			new THREE.CylinderGeometry(0.42, 0.46, 0.008, 24),
			new THREE.MeshStandardMaterial({
				color: "#38bdf8",
				emissive: "#0284c7",
				emissiveIntensity: 0.65,
				roughness: 0.08,
				metalness: 0.25,
				transparent: true,
				opacity: 0.78,
			}),
		);
		puddleDisc.position.y = 0.006;
		spillGroup.add(puddleDisc);
		for (let di = 0; di < 6; di += 1) {
			const drop = new THREE.Mesh(
				new THREE.SphereGeometry(0.018, 8, 6),
				new THREE.MeshStandardMaterial({
					color: "#7dd3fc",
					emissive: "#38bdf8",
					emissiveIntensity: 0.9,
					roughness: 0.1,
				}),
			);
			const ang = (di / 6) * Math.PI * 2;
			drop.position.set(Math.cos(ang) * 0.18, 0.08, Math.sin(ang) * 0.18);
			spillGroup.add(drop);
			this.#spillDroplets.push(drop);
		}
		group.add(spillGroup);
		this.#spillPuddleGroup = spillGroup;

		const sparkGroup = new THREE.Group();
		sparkGroup.name = "Interactive_ShortCircuitSparks";
		sparkGroup.visible = false;
		for (let si = 0; si < 8; si += 1) {
			const spark = new THREE.Mesh(
				new THREE.OctahedronGeometry(0.026, 0),
				new THREE.MeshBasicMaterial({
					color: si % 2 === 0 ? "#38bdf8" : "#facc15",
				}),
			);
			sparkGroup.add(spark);
			this.#sparkArcs.push(spark);
		}
		group.add(sparkGroup);
		this.#sparkGroup = sparkGroup;

		// Lazy on-demand GLB/GLTF instances (URL-deduplicated; nearest-to-spawn batch awaited first,
		// distant background chunks stream asynchronously with LOD base-cell occlusion + mobile LRU eviction)
		if (level.terrainAlbedoUrl) {
			const isMobileDevice =
				typeof window !== "undefined" && window.innerWidth < 820;
			const albedoPath =
				isMobileDevice && level.terrainAlbedoMobileUrl
					? level.terrainAlbedoMobileUrl
					: level.terrainAlbedoUrl;
			try {
				const tex = await new THREE.TextureLoader().loadAsync(
					versionedAssetUrl(albedoPath),
				);
				if (generation !== this.#loadGeneration) {
					tex.dispose();
					return;
				}
				tex.flipY = false;
				tex.colorSpace = THREE.SRGBColorSpace;
				tex.wrapS = THREE.ClampToEdgeWrapping;
				tex.wrapT = THREE.ClampToEdgeWrapping;
				tex.anisotropy = isMobileDevice ? 2 : 8;
				this.#sharedTerrainTexture = tex;
				this.#sharedTerrainMaterial = new THREE.MeshStandardMaterial({
					map: tex,
					roughness: 0.9,
					metalness: 0.04,
				});
			} catch (err) {
				console.warn("[simulator] Shared terrain albedo load warning:", err);
			}
		}

		if (level.glbInstances && level.glbInstances.length > 0) {
			const chunkPattern = /chunk_(\d+)_(\d+)_LOD/i;
			const staticUrls: string[] = [];
			const chunkUrls: string[] = [];
			for (const inst of level.glbInstances) {
				const isChunk =
					Boolean(inst.chunkBounds) || chunkPattern.test(inst.url);
				if (isChunk) {
					if (!chunkUrls.includes(inst.url)) {
						chunkUrls.push(inst.url);
					}
				} else if (!staticUrls.includes(inst.url)) {
					staticUrls.push(inst.url);
				}
			}

			const mountGlbScene = (
				gltfScene: THREE.Group,
				url: string,
				isTerrainChunk: boolean,
			): THREE.Object3D[] => {
				const isHorizonBase = url.includes("mars_horizon_base");
				gltfScene.traverse((obj) => {
					if (obj instanceof THREE.Mesh) {
						// Terrain tiles only receive shadows (saves 50k+ shadow-pass tris/frame on mobile!)
						obj.castShadow = !isTerrainChunk && !isHorizonBase;
						obj.receiveShadow = true;
						if (
							(isTerrainChunk || isHorizonBase) &&
							this.#sharedTerrainMaterial
						) {
							obj.material = this.#sharedTerrainMaterial;
						}
					}
				});
				const mounted: THREE.Object3D[] = [];
				for (const inst of level.glbInstances ?? []) {
					if (inst.url !== url) {
						continue;
					}
					const clone = gltfScene.clone(true);
					clone.position.set(inst.pos[0], inst.pos[1], inst.pos[2]);
					clone.quaternion.set(
						inst.quat[0],
						inst.quat[1],
						inst.quat[2],
						inst.quat[3],
					);
					clone.scale.set(inst.scale[0], inst.scale[1], inst.scale[2]);
					clone.name = inst.id;
					group.add(clone);
					mounted.push(clone);
					if (isHorizonBase) {
						clone.traverse((child) => {
							if (child.name.startsWith("mars_base_")) {
								this.#baseTerrainCells.set(child.name, child);
							}
						});
					}
				}
				return mounted;
			};

			const loadStaticBatch = async (
				urls: readonly string[],
			): Promise<void> => {
				await Promise.all(
					urls.map(async (url) => {
						try {
							const gltf = await this.#gltfLoader.loadAsync(url);
							if (generation !== this.#loadGeneration) {
								disposeObject3D(gltf.scene);
								return;
							}
							mountGlbScene(gltf.scene, url, false);
						} catch (err) {
							console.warn(
								`[simulator] Level asset load warning (${url}):`,
								err,
							);
						}
					}),
				);
			};

			// 1. Load static landmarks & horizon base mesh first (in batches of 4)
			const initialStatic = staticUrls.slice(0, 4);
			await loadStaticBatch(initialStatic);
			if (staticUrls.length > 4) {
				void (async () => {
					for (let i = 4; i < staticUrls.length; i += 4) {
						if (generation !== this.#loadGeneration) {
							return;
						}
						await loadStaticBatch(staticUrls.slice(i, i + 4));
					}
				})();
			}

			// 2. Register all chunked terrain tiles for dynamic spatial streaming & mobile eviction,
			//    and await the 4 nearest spawn chunks immediately so ground under the robot is LOD0 on frame 1!
			if (chunkUrls.length > 0) {
				for (const url of chunkUrls) {
					const matchingInstances = (level.glbInstances ?? []).filter(
						(inst) => inst.url === url,
					);
					const first = matchingInstances[0];
					let centerX = 0;
					let centerZ = 0;
					let halfExtent = 50;
					if (first?.chunkBounds) {
						centerX = first.chunkBounds[0];
						centerZ = first.chunkBounds[1];
						halfExtent = first.chunkBounds[2];
					} else {
						const match = chunkPattern.exec(url);
						const cx = Number(match?.[1] ?? 0);
						const cz = Number(match?.[2] ?? 0);
						const refPos = first?.pos ?? [0, 0, 0];
						centerX = refPos[0] + (-150 + cx * 100);
						centerZ = refPos[2] + (-150 + cz * 100);
						halfExtent = 50;
					}
					this.#pendingChunks.push({
						url,
						centerX,
						centerZ,
						halfExtent,
						occludesBaseCell: first?.occludesBaseCell,
						instances: matchingInstances,
						mountedNodes: [],
						loading: false,
						loaded: false,
					});
				}

				const spawnBatch = this.#pendingChunks.slice(0, 4);
				await Promise.all(
					spawnBatch.map(async (chunk) => {
						chunk.loading = true;
						try {
							const gltf = await this.#gltfLoader.loadAsync(chunk.url);
							if (generation !== this.#loadGeneration) {
								disposeObject3D(gltf.scene);
								chunk.loading = false;
								return;
							}
							chunk.mountedNodes = mountGlbScene(gltf.scene, chunk.url, true);
							chunk.loaded = true;
							chunk.loading = false;
							if (chunk.occludesBaseCell) {
								const baseCell = this.#baseTerrainCells.get(
									chunk.occludesBaseCell,
								);
								if (baseCell) {
									baseCell.visible = false;
								}
							}
						} catch (err) {
							chunk.loading = false;
							console.warn(
								`[simulator] Spawn chunk load warning (${chunk.url}):`,
								err,
							);
						}
					}),
				);
				this.#lastChunkCheckSec = -1;
			}
		}
	}

	#streamNearbyChunks(focusPos: THREE.Vector3, robotPos?: THREE.Vector3): void {
		const group = this.#levelGroup;
		if (!group) {
			return;
		}
		const generation = this.#loadGeneration;
		const nav =
			typeof navigator !== "undefined"
				? (navigator as Navigator & {
						connection?: { saveData?: boolean };
					})
				: undefined;
		const isConstrained =
			Boolean(nav?.connection?.saveData) ||
			(typeof window !== "undefined" && window.innerWidth < 820);

		const minPointDist = (x: number, z: number): number => {
			const dFocus = Math.hypot(focusPos.x - x, focusPos.z - z);
			if (!robotPos) {
				return dFocus;
			}
			return Math.min(dFocus, Math.hypot(robotPos.x - x, robotPos.z - z));
		};
		const minChunkDist = (
			cx: number,
			cz: number,
			halfExtent: number,
		): number => {
			const dFocus = Math.hypot(
				Math.max(0, Math.abs(focusPos.x - cx) - halfExtent),
				Math.max(0, Math.abs(focusPos.z - cz) - halfExtent),
			);
			if (!robotPos) {
				return dFocus;
			}
			const dRobot = Math.hypot(
				Math.max(0, Math.abs(robotPos.x - cx) - halfExtent),
				Math.max(0, Math.abs(robotPos.z - cz) - halfExtent),
			);
			return Math.min(dFocus, dRobot);
		};

		// Cull distant small decorative primitives on planetary maps to keep mobile draw calls minimal
		if (this.#distanceCulledPrims.length > 0) {
			for (const item of this.#distanceCulledPrims) {
				const maxD = isConstrained ? item.maxDistMobile : item.maxDistDesktop;
				item.mesh.visible = minPointDist(item.x, item.z) <= maxD;
			}
		}

		if (this.#pendingChunks.length === 0) {
			return;
		}
		const streamRadius = isConstrained ? 95 : 175;
		const unloadRadius = isConstrained ? 165 : 285;

		// Evict & GPU-dispose far LOD0 chunks that have a seamless Tier-2 base cell underneath,
		// ensuring mid-range mobile devices maintain a tiny, constant VRAM ceiling across huge maps!
		for (const chunk of this.#pendingChunks) {
			if (!chunk.loaded || !chunk.occludesBaseCell) {
				continue;
			}
			if (
				minChunkDist(chunk.centerX, chunk.centerZ, chunk.halfExtent) >
				unloadRadius
			) {
				const baseCell = this.#baseTerrainCells.get(chunk.occludesBaseCell);
				if (baseCell) {
					baseCell.visible = true;
				}
				for (const node of chunk.mountedNodes) {
					group.remove(node);
					disposeObject3D(node);
				}
				chunk.mountedNodes = [];
				chunk.loaded = false;
			}
		}

		let activeLoads = 0;
		for (const chunk of this.#pendingChunks) {
			if (chunk.loading) {
				activeLoads += 1;
			}
		}
		if (activeLoads >= 2) {
			return;
		}

		// Sort candidate chunks by current distance to focusPos/robotPos so chunks under and ahead of a fast rover load first!
		const candidates = this.#pendingChunks
			.filter((c) => !c.loaded && !c.loading)
			.map((chunk) => ({
				chunk,
				dist: minChunkDist(chunk.centerX, chunk.centerZ, chunk.halfExtent),
			}))
			.filter((entry) => entry.dist <= streamRadius)
			.sort((a, b) => a.dist - b.dist);

		for (const { chunk } of candidates) {
			chunk.loading = true;
			activeLoads += 1;
			void this.#gltfLoader
				.loadAsync(chunk.url)
				.then((gltf) => {
					if (
						generation !== this.#loadGeneration ||
						this.#levelGroup !== group
					) {
						disposeObject3D(gltf.scene);
						return;
					}
					gltf.scene.traverse((obj) => {
						if (obj instanceof THREE.Mesh) {
							obj.castShadow = false;
							obj.receiveShadow = true;
							if (this.#sharedTerrainMaterial) {
								obj.material = this.#sharedTerrainMaterial;
							}
						}
					});
					const mounted: THREE.Object3D[] = [];
					for (const inst of chunk.instances) {
						const clone = gltf.scene.clone(true);
						clone.position.set(inst.pos[0], inst.pos[1], inst.pos[2]);
						clone.quaternion.set(
							inst.quat[0],
							inst.quat[1],
							inst.quat[2],
							inst.quat[3],
						);
						clone.scale.set(inst.scale[0], inst.scale[1], inst.scale[2]);
						clone.name = inst.id;
						group.add(clone);
						mounted.push(clone);
					}
					chunk.mountedNodes = mounted;
					chunk.loaded = true;
					chunk.loading = false;
					if (chunk.occludesBaseCell) {
						const baseCell = this.#baseTerrainCells.get(chunk.occludesBaseCell);
						if (baseCell) {
							baseCell.visible = false;
						}
					}
				})
				.catch((err) => {
					chunk.loading = false;
					console.warn(
						`[simulator] Deferred chunk load warning (${chunk.url}):`,
						err,
					);
				});
			if (activeLoads >= 2) {
				break;
			}
		}
	}

	/**
	 * Bilinear terrain surface height (Three.js Y) at world (x, z), or `undefined` when the
	 * level has no heightfield (flat floor / indoor arenas). Clamped to the map edge.
	 */
	groundHeightAt(x: number, z: number): number | undefined {
		const g = this.#groundField;
		if (!g) {
			return undefined;
		}
		const [posX, posY, posZ] = g.posMj;
		const [halfZ, halfX, elev] = g.sizeMj;
		const fr = Math.max(
			0,
			Math.min(g.nrow - 1, (((x - posY) / halfX + 1) / 2) * (g.nrow - 1)),
		);
		const fc = Math.max(
			0,
			Math.min(g.ncol - 1, (((z - posX) / halfZ + 1) / 2) * (g.ncol - 1)),
		);
		const r0 = Math.min(g.nrow - 2, Math.floor(fr));
		const c0 = Math.min(g.ncol - 2, Math.floor(fc));
		const tr = fr - r0;
		const tc = fc - c0;
		const h = (r: number, c: number) => g.data[r * g.ncol + c] ?? 0;
		const hn =
			(1 - tr) * ((1 - tc) * h(r0, c0) + tc * h(r0, c0 + 1)) +
			tr * ((1 - tc) * h(r0 + 1, c0) + tc * h(r0 + 1, c0 + 1));
		return posZ + hn * elev;
	}

	update(
		timeSec: number,
		focusPos?: THREE.Vector3,
		robotPos?: THREE.Vector3,
	): void {
		if (focusPos && this.#sunLight && this.#sunLightTarget) {
			// Snap directional shadow frustum to texel grid around focusPos so shadows stay sharp everywhere across 960x960m!
			const texelStep = (this.#shadowExtent * 2) / 1024;
			const sx = Math.round(focusPos.x / texelStep) * texelStep;
			const sy = Math.round(focusPos.y / texelStep) * texelStep;
			const sz = Math.round(focusPos.z / texelStep) * texelStep;
			this.#sunLightTarget.position.set(sx, sy, sz);
			this.#sunLight.position.set(
				sx + this.#sunBaseOffset.x,
				sy + this.#sunBaseOffset.y,
				sz + this.#sunBaseOffset.z,
			);
		}
		if (
			focusPos &&
			(this.#pendingChunks.length > 0 ||
				this.#distanceCulledPrims.length > 0) &&
			(this.#lastChunkCheckSec < 0 || timeSec - this.#lastChunkCheckSec >= 0.35)
		) {
			this.#lastChunkCheckSec = timeSec;
			this.#streamNearbyChunks(focusPos, robotPos);
		}
		if (this.#fireflyMeshes.length > 0 || this.#fireflyLights.length > 0) {
			// Serene, lonely floating figure-eight drift + gentle wing flutter & golden pulse
			const dx = Math.sin(timeSec * 0.52) * 0.26;
			const dy =
				Math.sin(timeSec * 1.15) * 0.11 + Math.cos(timeSec * 0.43) * 0.05;
			const dz = Math.sin(timeSec * 0.26) * Math.cos(timeSec * 0.52) * 0.22;
			const pulse = 0.86 + 0.24 * Math.sin(timeSec * 2.1);

			for (const item of this.#fireflyMeshes) {
				item.mesh.position.set(
					item.basePos.x + dx,
					item.basePos.y + dy,
					item.basePos.z + dz,
				);
				if (item.kind === "aura") {
					const s = 0.92 + 0.16 * Math.sin(timeSec * 2.1);
					item.mesh.scale.setScalar(s);
				} else if (item.kind === "wing_l") {
					item.mesh.rotation.z = 0.42 + Math.sin(timeSec * 16.0) * 0.28;
				} else if (item.kind === "wing_r") {
					item.mesh.rotation.z = -0.42 - Math.sin(timeSec * 16.0) * 0.28;
				}
			}
			for (const item of this.#fireflyLights) {
				item.light.position.set(
					item.basePos.x + dx,
					item.basePos.y + dy,
					item.basePos.z + dz,
				);
				item.light.intensity = item.baseIntensity * pulse;
			}
		}

		// Zero-G asteroid & sheared hull debris drift + Dying Star & Bridge hologram animation
		for (const item of this.#spaceDrifters) {
			if (item.mode === "debris") {
				item.mesh.position.y =
					item.basePos.y + Math.sin(timeSec * 0.32 + item.seed) * 0.35;
				item.mesh.rotation.x = item.baseRot.x + timeSec * 0.06;
				item.mesh.rotation.y = item.baseRot.y + timeSec * 0.09;
			} else if (item.mode === "star") {
				item.mesh.rotation.y = item.baseRot.y + timeSec * 0.04;
				item.mesh.rotation.z = item.baseRot.z + timeSec * 0.02;
			} else if (item.mode === "surreal-spin") {
				const dir = Math.floor(item.seed) % 2 === 0 ? 1 : -1;
				item.mesh.rotation.y = item.baseRot.y + timeSec * 0.32 * dir;
				item.mesh.rotation.x = item.baseRot.x + timeSec * 0.18 * dir;
			} else if (item.mode === "surreal-float") {
				item.mesh.position.y =
					item.basePos.y + Math.sin(timeSec * 0.85 + item.seed) * 0.075;
				item.mesh.rotation.y = item.baseRot.y + timeSec * 0.14;
			} else if (item.mode === "flame") {
				const flicker =
					0.82 +
					0.26 * Math.sin(timeSec * 7.2 + item.seed) +
					0.12 * Math.cos(timeSec * 13.5 + item.seed * 1.7);
				item.mesh.scale.set(
					item.baseScale.x *
						(0.92 + 0.12 * Math.cos(timeSec * 5.6 + item.seed)),
					item.baseScale.y * flicker,
					item.baseScale.z *
						(0.92 + 0.12 * Math.sin(timeSec * 6.1 + item.seed)),
				);
				item.mesh.position.x =
					item.basePos.x + Math.sin(timeSec * 4.8 + item.seed) * 0.035;
				item.mesh.position.y = item.basePos.y + (flicker - 1.0) * 0.09;
			} else if (item.mode === "ember") {
				const cycle = (timeSec * 0.42 + item.seed) % 1;
				item.mesh.position.set(
					item.basePos.x + Math.sin(timeSec * 1.9 + item.seed) * 0.22,
					item.basePos.y + cycle * 2.1,
					item.basePos.z + Math.cos(timeSec * 1.6 + item.seed) * 0.22,
				);
				item.mesh.rotation.y = item.baseRot.y + timeSec * 1.8;
			} else if (item.mode === "wisp") {
				item.mesh.position.set(
					item.basePos.x + Math.sin(timeSec * 0.68 + item.seed) * 0.34,
					item.basePos.y + Math.sin(timeSec * 1.42 + item.seed * 1.3) * 0.14,
					item.basePos.z + Math.cos(timeSec * 0.54 + item.seed) * 0.34,
				);
			} else if (item.mode === "portal-shimmer") {
				const pulse = 0.96 + 0.05 * Math.sin(timeSec * 2.4 + item.seed);
				item.mesh.scale.set(
					item.baseScale.x * pulse,
					item.baseScale.y,
					item.baseScale.z,
				);
			} else if (item.mode === "survivor-wave") {
				item.mesh.rotation.z =
					item.baseRot.z + Math.sin(timeSec * 3.6 + item.seed) * 0.24;
			} else {
				item.mesh.rotation.y = item.baseRot.y + timeSec * 0.55;
				item.mesh.position.y =
					item.basePos.y + Math.sin(timeSec * 1.4 + item.seed) * 0.025;
			}
		}
		for (const item of this.#pulsingLights) {
			item.light.intensity =
				item.baseIntensity *
				(1.0 + Math.sin(timeSec * item.speed) * item.depth);
		}

		if (this.#waterSpillActive && this.#spillDroplets.length > 0) {
			for (let i = 0; i < this.#spillDroplets.length; i += 1) {
				const drop = this.#spillDroplets[i];
				if (!drop) continue;
				const phase = (timeSec * 1.9 + i * 0.37) % 1;
				const ang =
					(i / this.#spillDroplets.length) * Math.PI * 2 + timeSec * 0.5;
				const r = 0.08 + phase * 0.3;
				drop.position.set(
					Math.cos(ang) * r,
					0.02 + Math.sin(phase * Math.PI) * 0.16,
					Math.sin(ang) * r,
				);
			}
		}

		if (this.#shortCircuitActive && this.#sparkArcs.length > 0) {
			for (let i = 0; i < this.#sparkArcs.length; i += 1) {
				const arc = this.#sparkArcs[i];
				if (!arc) continue;
				const ang = timeSec * 14 + i * 0.785;
				const rad = 0.09 + 0.06 * Math.sin(timeSec * 23 + i * 1.9);
				arc.position.set(
					Math.cos(ang) * rad,
					0.06 + 0.07 * Math.abs(Math.cos(timeSec * 19 + i)),
					Math.sin(ang) * rad,
				);
				arc.rotation.set(timeSec * 18 + i, timeSec * 12, i);
			}
		}
	}

	#buildDynamicPropGroup(prop: DynamicPropSpec): THREE.Group {
		const grp = new THREE.Group();
		grp.name = `DynProp_${prop.id}`;
		grp.position.set(prop.pos[0], prop.pos[1], prop.pos[2]);
		const [qx, qy, qz, qw] = prop.quat ?? [0, 0, 0, 1];
		grp.quaternion.set(qx, qy, qz, qw);

		let geom: THREE.BufferGeometry;
		if (prop.shape === "sphere") {
			geom = new THREE.SphereGeometry(prop.size[0] ?? 0.08, 18, 14);
		} else if (prop.shape === "cylinder") {
			const r = prop.size[0] ?? 0.08;
			const h = prop.size[1] ?? 0.18;
			geom = new THREE.CylinderGeometry(r, r, h, 14);
		} else {
			geom = new THREE.BoxGeometry(
				prop.size[0] ?? 0.16,
				prop.size[1] ?? 0.16,
				prop.size[2] ?? 0.16,
			);
		}
		const mat = new THREE.MeshStandardMaterial({
			color: prop.color,
			emissive: prop.emissive
				? new THREE.Color(prop.emissive)
				: new THREE.Color(0x000000),
			emissiveIntensity: prop.emissive ? prop.emissiveIntensity ?? 0.25 : 0,
			metalness: prop.metalness ?? 0.22,
			roughness: prop.roughness ?? 0.42,
			flatShading: prop.flatShading === true,
		});
		const mainMesh = new THREE.Mesh(geom, mat);
		mainMesh.castShadow = true;
		mainMesh.receiveShadow = true;
		grp.add(mainMesh);

		if (prop.children) {
			for (const child of prop.children) {
				const cGeom = buildPrimitiveGeometry(child);
				const cMat = new THREE.MeshStandardMaterial({
					color: child.color,
					emissive: child.emissive
						? new THREE.Color(child.emissive)
						: new THREE.Color(0x000000),
					emissiveIntensity: child.emissive
						? child.emissiveIntensity ?? 0.28
						: 0,
					metalness: child.metalness ?? 0.2,
					roughness: child.roughness ?? 0.45,
					flatShading: child.flatShading === true,
				});
				const cMesh = new THREE.Mesh(cGeom, cMat);
				cMesh.position.set(child.pos[0], child.pos[1], child.pos[2]);
				if (child.quat) {
					cMesh.quaternion.set(
						child.quat[0],
						child.quat[1],
						child.quat[2],
						child.quat[3],
					);
				}
				if (child.scale) {
					cMesh.scale.set(child.scale[0], child.scale[1], child.scale[2]);
				}
				cMesh.castShadow = true;
				cMesh.receiveShadow = true;
				grp.add(cMesh);
			}
		}

		return grp;
	}

	applyDynamicPropPoses(poses: readonly DynamicPropPose[] | undefined): void {
		if (!poses || poses.length === 0) {
			return;
		}
		for (const pose of poses) {
			const node = this.#dynamicPropNodes.get(pose.id);
			if (!node) {
				continue;
			}
			const [mx, my, mz] = pose.posMj;
			const [qw, qx, qy, qz] = pose.quatMjWxyz;
			node.position.set(my, mz, mx);
			node.quaternion.set(qy, qz, qx, qw);
		}
	}

	syncInteractiveVisuals(
		state: LevelInteractiveState,
		robotPosThree: THREE.Vector3,
	): void {
		if (this.#destroyPlungerMesh) {
			const { mesh, baseY } = this.#destroyPlungerMesh;
			mesh.position.y = state.destroyButtonPressed ? baseY - 0.018 : baseY;
			const mat = mesh.material;
			if (mat instanceof THREE.MeshStandardMaterial) {
				mat.emissiveIntensity = state.destroyButtonPressed ? 1.35 : 0.45;
			}
		}

		for (const item of this.#interactivePlantLeaves) {
			const mult = state.plantWatered ? 1.2 : 1.0;
			item.mesh.scale.set(
				item.baseScale.x * mult,
				item.baseScale.y * mult,
				item.baseScale.z * mult,
			);
			const mat = item.mesh.material;
			if (mat instanceof THREE.MeshStandardMaterial) {
				mat.emissiveIntensity = state.plantWatered ? 0.55 : 0.15;
			}
		}

		this.#waterSpillActive = state.waterSpillActive;
		if (this.#spillPuddleGroup) {
			this.#spillPuddleGroup.visible = state.waterSpillActive;
			if (state.waterSpillPosThree) {
				this.#spillPuddleGroup.position.set(
					state.waterSpillPosThree[0],
					state.waterSpillPosThree[1],
					state.waterSpillPosThree[2],
				);
			}
		}

		this.#shortCircuitActive = state.shortCircuitActive;
		if (this.#sparkGroup) {
			this.#sparkGroup.visible = state.shortCircuitActive;
			if (state.shortCircuitActive) {
				this.#sparkGroup.position.copy(robotPosThree);
			}
		}

		if (this.#rescueBeaconBeams.size > 0 || this.#rescueSosRings.size > 0) {
			const rescuedSet = new Set(state.rescuedSurvivorIds);
			for (const [survId, beam] of this.#rescueBeaconBeams.entries()) {
				const rescued = rescuedSet.has(survId);
				const mat = beam.material;
				if (mat instanceof THREE.MeshStandardMaterial) {
					mat.transparent = true;
					mat.opacity = rescued ? 0.38 : 0.04;
					mat.emissiveIntensity = rescued ? 1.15 : 0.35;
				}
			}
			for (const [survId, ring] of this.#rescueSosRings.entries()) {
				const rescued = rescuedSet.has(survId);
				const mat = ring.material;
				if (mat instanceof THREE.MeshStandardMaterial) {
					mat.color.set(rescued ? "#2dd4bf" : "#38bdf8");
					mat.emissive.set(rescued ? "#14b8a6" : "#2dd4bf");
					mat.emissiveIntensity = rescued ? 1.25 : 0.9;
				}
			}
		}
	}

	#clearCurrent(): void {
		this.#fireflyMeshes = [];
		this.#fireflyLights = [];
		this.#spaceDrifters = [];
		this.#pulsingLights = [];
		this.#pendingChunks = [];
		this.#baseTerrainCells.clear();
		this.#distanceCulledPrims.length = 0;
		this.#sunLight = undefined;
		this.#sunLightTarget = undefined;
		this.#sharedTerrainMaterial?.dispose();
		this.#sharedTerrainMaterial = undefined;
		this.#sharedTerrainTexture?.dispose();
		this.#sharedTerrainTexture = undefined;
		this.#groundField = undefined;
		this.#lastChunkCheckSec = -1;
		this.#dynamicPropNodes.clear();
		this.#rescueBeaconBeams.clear();
		this.#rescueSosRings.clear();
		this.#destroyPlungerMesh = undefined;
		this.#interactivePlantLeaves = [];
		this.#spillPuddleGroup = undefined;
		this.#spillDroplets = [];
		this.#sparkGroup = undefined;
		this.#sparkArcs = [];
		this.#shortCircuitActive = false;
		this.#waterSpillActive = false;
		if (this.#levelGroup) {
			this.#scene.remove(this.#levelGroup);
			disposeObject3D(this.#levelGroup);
			this.#levelGroup = undefined;
		}
	}

	dispose(): void {
		this.#loadGeneration += 1;
		this.#clearCurrent();
		this.#skyboxTexture?.dispose();
		this.#skyboxTexture = undefined;
	}
}
