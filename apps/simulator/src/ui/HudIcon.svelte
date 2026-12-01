<script lang="ts">
import type { HudIconName } from "../sim/hudLayout";

const {
	name,
	size = 16,
}: {
	name: HudIconName;
	size?: number;
} = $props();
</script>

<svg
	class="hud-svg-icon"
	width={size}
	height={size}
	viewBox="0 0 24 24"
	fill="none"
	stroke="currentColor"
	stroke-width="1.9"
	stroke-linecap="round"
	stroke-linejoin="round"
	aria-hidden="true"
>
	{#if name === "menu"}
		<line x1="4" y1="6.5" x2="20" y2="6.5" />
		<line x1="4" y1="12" x2="20" y2="12" />
		<line x1="4" y1="17.5" x2="20" y2="17.5" />
	{:else if name === "close"}
		<line x1="6" y1="6" x2="18" y2="18" />
		<line x1="18" y1="6" x2="6" y2="18" />
	{:else if name === "labels"}
		<path d="M4 7V5h10v2" />
		<line x1="9" y1="5" x2="9" y2="17" />
		<line x1="6.5" y1="17" x2="11.5" y2="17" />
		<line x1="15" y1="11" x2="20" y2="11" />
		<line x1="15" y1="15" x2="19" y2="15" />
	{:else if name === "eye"}
		<path d="M2.5 12s3.5-6.5 9.5-6.5 9.5 6.5 9.5 6.5-3.5 6.5-9.5 6.5S2.5 12 2.5 12z" />
		<circle cx="12" cy="12" r="2.8" />
	{:else if name === "eye-off"}
		<path d="M17.9 17.9A10.4 10.4 0 0 1 12 18.5C6 18.5 2.5 12 2.5 12a18.2 18.2 0 0 1 4.6-5.3" />
		<path d="M9.9 5.7A9.7 9.7 0 0 1 12 5.5c6 0 9.5 6.5 9.5 6.5a18.4 18.4 0 0 1-2 2.9" />
		<line x1="3" y1="3" x2="21" y2="21" />
	{:else if name === "layout"}
		<rect x="3.5" y="4" width="17" height="16" rx="2.5" />
		<line x1="9.5" y1="4" x2="9.5" y2="20" />
		<line x1="9.5" y1="10.5" x2="20.5" y2="10.5" />
	{:else if name === "reset"}
		<path d="M3.5 12a8.5 8.5 0 1 0 2.4-6" />
		<polyline points="3.5 4 3.5 8.5 8 8.5" />
	{:else if name === "book"}
		<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16.5H6.5A2.5 2.5 0 0 0 4 22V5.5z" />
		<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" />
	{:else if name === "github"}
		<path
			fill="currentColor"
			stroke="none"
			d="M12 2C6.48 2 2 6.58 2 12.23c0 4.52 2.87 8.35 6.84 9.71.5.09.68-.22.68-.49 0-.24-.01-.88-.01-1.72-2.78.62-3.37-1.37-3.37-1.37-.45-1.18-1.11-1.49-1.11-1.49-.91-.64.07-.63.07-.63 1 .07 1.53 1.05 1.53 1.05.89 1.56 2.34 1.11 2.91.85.09-.66.35-1.11.63-1.37-2.22-.26-4.56-1.14-4.56-5.06 0-1.12.39-2.03 1.03-2.75-.1-.26-.45-1.3.1-2.71 0 0 .84-.27 2.75 1.05A9.36 9.36 0 0 1 12 6.84c.85 0 1.71.12 2.51.35 1.91-1.32 2.75-1.05 2.75-1.05.55 1.41.2 2.45.1 2.71.64.72 1.03 1.63 1.03 2.75 0 3.93-2.34 4.8-4.57 5.05.36.32.68.94.68 1.9 0 1.37-.01 2.48-.01 2.82 0 .27.18.59.69.49A10.25 10.25 0 0 0 22 12.23C22 6.58 17.52 2 12 2z"
		/>
	{:else if name === "star"}
		<polygon
			fill="currentColor"
			points="12 3 14.8 8.7 21 9.6 16.5 14 17.6 20.2 12 17.3 6.4 20.2 7.5 14 3 9.6 9.2 8.7 12 3"
		/>
	{:else if name === "external"}
		<path d="M14 4h6v6" />
		<line x1="10" y1="14" x2="20" y2="4" />
		<path d="M18 13v6a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h6" />
	{:else if name === "chevron-down"}
		<polyline points="6 9 12 15 18 9" />
	{:else if name === "clear"}
		<polyline points="4 7 20 7" />
		<path d="M9 7V4.5h6V7" />
		<path d="M6.5 7l1 12.5a1.5 1.5 0 0 0 1.5 1.4h6a1.5 1.5 0 0 0 1.5-1.4L17.5 7" />
	{:else if name === "send"}
		<polygon points="21 3 10 14 21 3 14.5 21 10 14 3 9.5 21 3" />
	{:else if name === "gamepad"}
		<rect x="2.5" y="6.5" width="19" height="11" rx="4.5" />
		<line x1="7.5" y1="10" x2="7.5" y2="14" />
		<line x1="5.5" y1="12" x2="9.5" y2="12" />
		<circle cx="15.5" cy="11" r="0.9" fill="currentColor" />
		<circle cx="17.8" cy="13" r="0.9" fill="currentColor" />
	{:else if name === "sparkles"}
		<path d="M12 3l1.9 4.8L18.7 9.7l-4.8 1.9L12 16.4l-1.9-4.8-4.8-1.9 4.8-1.9L12 3z" />
		<path d="M18.5 15.5l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8.8-2z" />
	{:else if name === "vision"}
		<rect x="3" y="4.5" width="18" height="15" rx="3" />
		<circle cx="8.5" cy="11.5" r="1.4" fill="currentColor" />
		<circle cx="15.5" cy="11.5" r="1.4" fill="currentColor" />
		<path d="M9.5 15.5c1.5 1 3.5 1 5 0" />
	{:else if name === "camera"}
		<path d="M4 7.5h3l1.6-2h6.8l1.6 2h3a1.5 1.5 0 0 1 1.5 1.5v9a1.5 1.5 0 0 1-1.5 1.5H4A1.5 1.5 0 0 1 2.5 18V9A1.5 1.5 0 0 1 4 7.5z" />
		<circle cx="12" cy="13" r="3.3" />
	{:else if name === "sliders"}
		<line x1="4" y1="6.5" x2="20" y2="6.5" />
		<circle cx="9" cy="6.5" r="2" fill="currentColor" />
		<line x1="4" y1="12" x2="20" y2="12" />
		<circle cx="15" cy="12" r="2" fill="currentColor" />
		<line x1="4" y1="17.5" x2="20" y2="17.5" />
		<circle cx="10.5" cy="17.5" r="2" fill="currentColor" />
	{:else if name === "flask"}
		<path d="M9.5 3.5h5" />
		<path d="M10.5 3.5v5.2L5.2 18a2 2 0 0 0 1.7 3h10.2a2 2 0 0 0 1.7-3l-5.3-9.3V3.5" />
		<line x1="7.5" y1="15" x2="16.5" y2="15" />
	{:else if name === "chat"}
		<path d="M4 5.5h16a1.5 1.5 0 0 1 1.5 1.5v9a1.5 1.5 0 0 1-1.5 1.5H9l-4.5 3.5V17.5H4A1.5 1.5 0 0 1 2.5 16V7A1.5 1.5 0 0 1 4 5.5z" />
		<line x1="7.5" y1="10" x2="16.5" y2="10" />
		<line x1="7.5" y1="13.5" x2="13.5" y2="13.5" />
	{:else if name === "users"}
		<circle cx="9" cy="8.5" r="3.2" />
		<path d="M3.2 19a5.8 5.8 0 0 1 11.6 0" />
		<circle cx="16.8" cy="9.5" r="2.5" />
		<path d="M15.8 19c.4-2.2 2-3.8 4.4-4" />
	{:else if name === "mic"}
		<rect x="9" y="3" width="6" height="10.5" rx="3" />
		<path d="M5.5 11a6.5 6.5 0 0 0 13 0" />
		<line x1="12" y1="17.5" x2="12" y2="21" />
		<line x1="8.5" y1="21" x2="15.5" y2="21" />
	{:else if name === "mic-active"}
		<rect x="9" y="3" width="6" height="10.5" rx="3" fill="currentColor" />
		<path d="M5.5 11a6.5 6.5 0 0 0 13 0" />
		<line x1="12" y1="17.5" x2="12" y2="21" />
	{:else if name === "volume"}
		<polygon points="11 5 6 9 3 9 3 15 6 15 11 19 11 5" />
		<path d="M15.5 8.5a5 5 0 0 1 0 7" />
		<path d="M18.5 5.8a8.8 8.8 0 0 1 0 12.4" />
	{:else if name === "volume-mute"}
		<polygon points="11 5 6 9 3 9 3 15 6 15 11 19 11 5" />
		<line x1="21" y1="9" x2="15" y2="15" />
		<line x1="15" y1="9" x2="21" y2="15" />
	{:else if name === "music"}
		<path d="M9 18V5l11-2v13" />
		<circle cx="6.5" cy="18" r="2.5" />
		<circle cx="17.5" cy="16" r="2.5" />
	{:else if name === "trophy"}
		<path d="M7 4h10v5a5 5 0 0 1-10 0V4z" />
		<path d="M7 6H4a2 2 0 0 0 2 4h1.3" />
		<path d="M17 6h3a2 2 0 0 1-2 4h-1.3" />
		<line x1="12" y1="14" x2="12" y2="19" />
		<line x1="8" y1="19.5" x2="16" y2="19.5" />
	{:else if name === "plug"}
		<path d="M9 3v4" />
		<path d="M15 3v4" />
		<path d="M6.5 7h11v4a5.5 5.5 0 0 1-11 0V7z" />
		<line x1="12" y1="16.5" x2="12" y2="21" />
	{:else if name === "orbit"}
		<circle cx="12" cy="12" r="3" />
		<ellipse cx="12" cy="12" rx="9.5" ry="4.2" transform="rotate(-24 12 12)" />
	{:else if name === "follow"}
		<rect x="7" y="8" width="10" height="8" rx="2.5" />
		<path d="M3 8V5h3" />
		<path d="M21 8V5h-3" />
		<path d="M3 16v3h3" />
		<path d="M21 16v3h-3" />
	{:else if name === "pov"}
		<rect x="2.5" y="6.5" width="19" height="11" rx="4" />
		<circle cx="8.5" cy="12" r="2" />
		<circle cx="15.5" cy="12" r="2" />
	{:else if name === "focus"}
		<circle cx="12" cy="12" r="6.5" />
		<circle cx="12" cy="12" r="1.5" fill="currentColor" />
		<line x1="12" y1="2.5" x2="12" y2="5.5" />
		<line x1="12" y1="18.5" x2="12" y2="21.5" />
		<line x1="2.5" y1="12" x2="5.5" y2="12" />
		<line x1="18.5" y1="12" x2="21.5" y2="12" />
	{:else if name === "arrow-up"}
		<polyline points="6 14 12 8 18 14" />
	{:else if name === "arrow-down"}
		<polyline points="6 10 12 16 18 10" />
	{:else if name === "arrow-left"}
		<polyline points="14 6 8 12 14 18" />
	{:else if name === "arrow-right"}
		<polyline points="10 6 16 12 10 18" />
	{:else if name === "stop"}
		<rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="currentColor" />
	{:else if name === "estop"}
		<polygon points="8.2 3 15.8 3 21 8.2 21 15.8 15.8 21 8.2 21 3 15.8 3 8.2 8.2 3" />
		<line x1="12" y1="8" x2="12" y2="12.5" />
		<circle cx="12" cy="15.8" r="0.9" fill="currentColor" />
	{:else if name === "turn"}
		<path d="M5 17v-3a6 6 0 0 1 6-6h7" />
		<polyline points="14 4 18 8 14 12" />
	{:else if name === "strafe"}
		<line x1="4" y1="12" x2="20" y2="12" />
		<polyline points="8 8 4 12 8 16" />
		<polyline points="16 8 20 12 16 16" />
	{:else if name === "cpu"}
		<rect x="6.5" y="6.5" width="11" height="11" rx="2" />
		<rect x="9.5" y="9.5" width="5" height="5" rx="0.8" />
		<line x1="9" y1="3" x2="9" y2="6.5" />
		<line x1="15" y1="3" x2="15" y2="6.5" />
		<line x1="9" y1="17.5" x2="9" y2="21" />
		<line x1="15" y1="17.5" x2="15" y2="21" />
		<line x1="3" y1="9" x2="6.5" y2="9" />
		<line x1="3" y1="15" x2="6.5" y2="15" />
		<line x1="17.5" y1="9" x2="21" y2="9" />
		<line x1="17.5" y1="15" x2="21" y2="15" />
	{:else if name === "cog"}
		<circle cx="12" cy="12" r="3.2" />
		<path d="M12 3v2.4M12 18.6V21M3 12h2.4M18.6 12H21M5.6 5.6l1.7 1.7M16.7 16.7l1.7 1.7M18.4 5.6l-1.7 1.7M7.3 16.7l-1.7 1.7" />
	{:else if name === "record"}
		<circle cx="12" cy="12" r="6" fill="currentColor" />
	{:else if name === "balance"}
		<line x1="3" y1="12" x2="21" y2="12" />
		<polygon points="12 6 15.5 10 8.5 10" />
		<polygon points="12 18 15.5 14 8.5 14" />
	{:else if name === "push"}
		<line x1="3" y1="12" x2="15" y2="12" />
		<polyline points="11 8 15 12 11 16" />
		<rect x="17.5" y="6" width="3.5" height="12" rx="1" />
	{:else if name === "shake-wrench"}
		<polyline points="3 13 6.5 7 10.5 17 14 9 17.5 15 21 11" />
	{:else if name === "pose-stand"}
		<rect x="6" y="7" width="12" height="5" rx="2" />
		<line x1="8" y1="12" x2="8" y2="19" />
		<line x1="16" y1="12" x2="16" y2="19" />
	{:else if name === "pose-neutral"}
		<rect x="5" y="9" width="14" height="4.5" rx="2" />
		<line x1="7.5" y1="13.5" x2="7.5" y2="18.5" />
		<line x1="16.5" y1="13.5" x2="16.5" y2="18.5" />
	{:else if name === "pose-sit"}
		<path d="M6 14l7-5h5v4l-7 4H6z" />
		<line x1="16" y1="13" x2="16" y2="19" />
		<line x1="8" y1="17" x2="12" y2="19" />
	{:else if name === "pose-lay"}
		<rect x="4" y="13.5" width="16" height="4.5" rx="2" />
		<line x1="3" y1="19.5" x2="21" y2="19.5" />
	{:else if name === "pose-crouch"}
		<rect x="5.5" y="11" width="13" height="4.5" rx="2" />
		<polyline points="8 15.5 6.5 17.5 9 19" />
		<polyline points="16 15.5 17.5 17.5 15 19" />
	{:else if name === "pose-wave"}
		<rect x="5.5" y="9.5" width="10" height="4.5" rx="2" />
		<line x1="7.5" y1="14" x2="7.5" y2="19" />
		<path d="M15.5 11L19.5 5.5" />
		<path d="M18 4c1.5.5 2.5 1.8 2.5 3.3" />
	{:else if name === "pose-bow"}
		<path d="M5 13l11-4.5 2 3.8-11 4.5z" />
		<line x1="7.5" y1="16" x2="6" y2="19.5" />
		<line x1="16.5" y1="12.5" x2="17.5" y2="19.5" />
	{:else if name === "pose-stretch"}
		<path d="M4 13c4-2 10-2 16 0" />
		<line x1="5.5" y1="13.5" x2="3.5" y2="19" />
		<line x1="18.5" y1="13.5" x2="20.5" y2="19" />
	{:else if name === "pose-shake"}
		<rect x="7" y="8.5" width="10" height="6" rx="2" />
		<path d="M4 8c-1 2.5-1 5.5 0 8" />
		<path d="M20 8c1 2.5 1 5.5 0 8" />
	{:else if name === "pose-dance"}
		<path d="M12 4l1.5 3.5L17 9l-3.5 1.5L12 14l-1.5-3.5L7 9l3.5-1.5L12 4z" />
		<path d="M7 19l3-3.5M17 19l-3-3.5" />
	{:else if name === "pose-cute"}
		<path d="M12 19s-6.5-4.2-6.5-8.6A3.6 3.6 0 0 1 12 8a3.6 3.6 0 0 1 6.5 2.4C18.5 14.8 12 19 12 19z" />
	{:else if name === "pose-nod"}
		<circle cx="12" cy="9" r="3.5" />
		<path d="M18.5 6.5v7" />
		<polyline points="16 11 18.5 13.5 21 11" />
		<path d="M7.5 18.5h9" />
	{:else if name === "pose-point"}
		<rect x="5" y="10" width="9.5" height="4.5" rx="2" />
		<line x1="14.5" y1="11.5" x2="21" y2="11.5" />
		<polyline points="18.5 9 21 11.5 18.5 14" />
		<line x1="7.5" y1="14.5" x2="7.5" y2="19" />
		<line x1="12.5" y1="14.5" x2="12.5" y2="19" />
	{:else if name === "pose-celebrate"}
		<path d="M12 3v3M5.5 5.5l2 2M18.5 5.5l-2 2" />
		<rect x="7" y="10.5" width="10" height="4.5" rx="2" />
		<line x1="7" y1="12" x2="4" y2="8" />
		<line x1="17" y1="12" x2="20" y2="8" />
		<line x1="9" y1="15" x2="9" y2="19.5" />
		<line x1="15" y1="15" x2="15" y2="19.5" />
	{:else if name === "pose-pushup"}
		<rect x="5.5" y="10" width="13" height="4" rx="1.8" />
		<line x1="8" y1="14" x2="8" y2="19" />
		<line x1="16" y1="14" x2="16" y2="19" />
		<polyline points="10 6.5 12 4.5 14 6.5" />
	{:else if name === "face-default"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<rect x="7" y="10" width="2.6" height="4" rx="1.2" fill="currentColor" stroke="none" />
		<rect x="14.4" y="10" width="2.6" height="4" rx="1.2" fill="currentColor" stroke="none" />
	{:else if name === "face-happy"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<path d="M6.8 13c.7-1.8 2.5-1.8 3.2 0" />
		<path d="M14 13c.7-1.8 2.5-1.8 3.2 0" />
	{:else if name === "face-excited"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<path d="M8.4 9.2v5.6M5.8 12h5.2" />
		<path d="M15.6 9.2v5.6M13 12h5.2" />
	{:else if name === "face-curious"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<circle cx="8.3" cy="12.3" r="1.4" />
		<circle cx="15.5" cy="11.5" r="2.3" />
	{:else if name === "face-surprised"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<circle cx="8.4" cy="11.5" r="2.1" />
		<circle cx="15.6" cy="11.5" r="2.1" />
		<circle cx="12" cy="15.6" r="1" fill="currentColor" />
	{:else if name === "face-love"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<path d="M8.5 14.5s-2.4-1.6-2.4-3.2a1.3 1.3 0 0 1 2.4-.7 1.3 1.3 0 0 1 2.4.7c0 1.6-2.4 3.2-2.4 3.2z" />
		<path d="M15.5 14.5s-2.4-1.6-2.4-3.2a1.3 1.3 0 0 1 2.4-.7 1.3 1.3 0 0 1 2.4.7c0 1.6-2.4 3.2-2.4 3.2z" />
	{:else if name === "face-cute"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<circle cx="8.3" cy="11.2" r="1.5" fill="currentColor" />
		<circle cx="15.7" cy="11.2" r="1.5" fill="currentColor" />
		<path d="M10 14.2c.6.9 1.4.9 2 0 .6.9 1.4.9 2 0" />
	{:else if name === "face-thinking"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<line x1="6.6" y1="9.5" x2="10" y2="9.5" />
		<path d="M13.8 9.2c1-.8 2.4-.8 3.4 0" />
		<circle cx="8.5" cy="12.5" r="1.2" fill="currentColor" />
		<circle cx="15.7" cy="12" r="1.2" fill="currentColor" />
	{:else if name === "face-sleepy"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<path d="M6.6 12.2c.8 1.2 2.4 1.2 3.2 0" />
		<path d="M14.2 12.2c.8 1.2 2.4 1.2 3.2 0" />
	{:else if name === "face-sad"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<line x1="6.5" y1="10.2" x2="9.8" y2="9.2" />
		<line x1="17.5" y1="10.2" x2="14.2" y2="9.2" />
		<path d="M9.5 15.5c1.4-1.2 3.6-1.2 5 0" />
	{:else if name === "face-angry"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<line x1="6.5" y1="9.2" x2="10.2" y2="11" />
		<line x1="17.5" y1="9.2" x2="13.8" y2="11" />
		<circle cx="8.6" cy="13.2" r="1.2" fill="currentColor" />
		<circle cx="15.4" cy="13.2" r="1.2" fill="currentColor" />
	{:else if name === "face-confused"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<circle cx="8.4" cy="11.8" r="1.3" fill="currentColor" />
		<circle cx="15.6" cy="11" r="1.8" />
		<path d="M8.5 15.3c1.2-.8 2.4.8 3.6 0s2.2.6 3.2 0" />
	{:else if name === "face-bored"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<line x1="6.5" y1="11.5" x2="10.2" y2="11.5" />
		<line x1="13.8" y1="11.5" x2="17.5" y2="11.5" />
		<line x1="9.5" y1="15.2" x2="14.5" y2="15.2" />
	{:else if name === "face-freaky"}
		<rect x="3" y="5" width="18" height="14" rx="3.5" />
		<line x1="6.8" y1="10" x2="9.8" y2="13" />
		<line x1="9.8" y1="10" x2="6.8" y2="13" />
		<circle cx="15.5" cy="11.5" r="2" />
		<path d="M8.5 15.5l1.8-1 1.7 1 1.8-1 1.7 1" />
	{/if}
</svg>

<style>
	.hud-svg-icon {
		display: inline-block;
		vertical-align: middle;
		flex-shrink: 0;
	}
</style>
