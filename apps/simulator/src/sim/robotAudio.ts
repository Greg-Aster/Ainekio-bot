/**
 * Browser Web Audio adapter for virtual Ainekio robot bodies:
 *   - 16 kHz mono 16-bit PCM speaker playback on a dedicated playback AudioContext
 *   - 16 kHz mono 16-bit PCM (20 ms / 640-byte) microphone capture on an isolated
 *     per-utterance capture AudioContext via AudioWorkletNode (prevents Firefox/Linux
 *     WebAudio state corruption after 16 kHz TTS playback)
 *   - Automatic bypass of PulseAudio / PipeWire "Monitor of ..." virtual speaker
 *     loopbacks so the OS default hardware microphone is captured cleanly
 *   - Conversational 80-3000 Hz voice-band endpoint detection (auto-closes after
 *     post-speech silence while preserving manual tap-to-send)
 */

const ROBOT_AUDIO_SAMPLE_RATE = 16000;
const ROBOT_AUDIO_FRAME_BYTES = 640;
const SAMPLES_PER_FRAME = ROBOT_AUDIO_FRAME_BYTES / 2;
const FRAME_DURATION_MS = 20;

const VOICE_LOW_FREQ_HZ = 80;
const VOICE_HIGH_FREQ_HZ = 3000;
const DEFAULT_VOICE_BAND_THRESHOLD = 12;
const DEFAULT_RMS_FALLBACK_THRESHOLD = 0.015;
const MIN_CONSECUTIVE_VOICE_FRAMES = 3;
const DEFAULT_POST_SPEECH_SILENCE_MS = 1400;
const DEFAULT_NO_SPEECH_TIMEOUT_MS = 8000;

const MIC_CAPTURE_WORKLET_NAME = "ainekio-mic-pcm-capture";
const MIC_CAPTURE_WORKLET_SOURCE = `
class AinekioMicPcmCaptureProcessor extends AudioWorkletProcessor {
	process(inputs) {
		const ch = inputs[0] && inputs[0][0];
		if (ch && ch.length > 0) {
			const copy = new Float32Array(ch.length);
			copy.set(ch);
			this.port.postMessage(copy.buffer, [copy.buffer]);
		}
		return true;
	}
}
registerProcessor("${MIC_CAPTURE_WORKLET_NAME}", AinekioMicPcmCaptureProcessor);
`;

export type MicAutoCloseReason = "speech_complete" | "no_speech";

export type StartMicrophoneOptions = {
	readonly onFrame: (
		counter: number,
		pcm: Uint8Array,
		rms: number,
		peak: number,
	) => void;
	readonly onAutoClose?: ((reason: MicAutoCloseReason) => void) | undefined;
	readonly silenceMs?: number | undefined;
	readonly noSpeechTimeoutMs?: number | undefined;
};

export function isVirtualMonitorAudioLabel(label: string): boolean {
	const trimmed = label.trim();
	if (!trimmed) {
		return false;
	}
	return /^monitor of\b/i.test(trimmed) || /\.monitor$/i.test(trimmed);
}

export function computeVoiceBandVolumeFromBins(
	frequencyBins: Uint8Array,
	sampleRate: number,
	fftSize: number,
): number {
	if (frequencyBins.length === 0 || sampleRate <= 0 || fftSize <= 0) {
		return 0;
	}
	const nyquist = sampleRate / 2;
	const lowBin = Math.max(
		0,
		Math.floor((VOICE_LOW_FREQ_HZ / nyquist) * frequencyBins.length),
	);
	const highBin = Math.min(
		frequencyBins.length - 1,
		Math.ceil((VOICE_HIGH_FREQ_HZ / nyquist) * frequencyBins.length),
	);
	if (highBin < lowBin) {
		return 0;
	}
	let sum = 0;
	let count = 0;
	for (let i = lowBin; i <= highBin; i += 1) {
		sum += frequencyBins[i] ?? 0;
		count += 1;
	}
	if (count === 0) {
		return 0;
	}
	return Math.min(100, Math.round((sum / count / 255) * 140));
}

export class VoiceEndpointTracker {
	readonly #voiceThreshold: number;
	readonly #rmsFallbackThreshold: number;
	readonly #minVoiceFrames: number;
	readonly #silenceMs: number;
	readonly #noSpeechTimeoutMs: number;

	#startedAtMs: number | null = null;
	#lastVoiceAtMs: number | null = null;
	#consecutiveVoiceFrames = 0;
	#speechDetected = false;
	#closed = false;

	constructor(options?: {
		readonly voiceThreshold?: number | undefined;
		readonly rmsFallbackThreshold?: number | undefined;
		readonly minVoiceFrames?: number | undefined;
		readonly silenceMs?: number | undefined;
		readonly noSpeechTimeoutMs?: number | undefined;
	}) {
		this.#voiceThreshold =
			options?.voiceThreshold ?? DEFAULT_VOICE_BAND_THRESHOLD;
		this.#rmsFallbackThreshold =
			options?.rmsFallbackThreshold ?? DEFAULT_RMS_FALLBACK_THRESHOLD;
		this.#minVoiceFrames =
			options?.minVoiceFrames ?? MIN_CONSECUTIVE_VOICE_FRAMES;
		const requestedSilence =
			options?.silenceMs ?? DEFAULT_POST_SPEECH_SILENCE_MS;
		this.#silenceMs = Math.max(800, Math.min(5000, requestedSilence));
		this.#noSpeechTimeoutMs = Math.max(
			2000,
			options?.noSpeechTimeoutMs ?? DEFAULT_NO_SPEECH_TIMEOUT_MS,
		);
	}

	get speechDetected(): boolean {
		return this.#speechDetected;
	}

	step(
		nowMs: number,
		voiceBandVolume: number,
		rms: number,
	): MicAutoCloseReason | null {
		if (this.#closed) {
			return null;
		}
		if (this.#startedAtMs === null) {
			this.#startedAtMs = nowMs;
		}
		const isVoiceFrame =
			voiceBandVolume >= this.#voiceThreshold ||
			(voiceBandVolume === 0 && rms >= this.#rmsFallbackThreshold);

		if (isVoiceFrame) {
			this.#consecutiveVoiceFrames += 1;
			if (this.#consecutiveVoiceFrames >= this.#minVoiceFrames) {
				this.#speechDetected = true;
			}
			if (this.#speechDetected) {
				this.#lastVoiceAtMs = nowMs;
			}
			return null;
		}

		this.#consecutiveVoiceFrames = 0;
		if (this.#speechDetected && this.#lastVoiceAtMs !== null) {
			if (nowMs - this.#lastVoiceAtMs >= this.#silenceMs) {
				this.#closed = true;
				return "speech_complete";
			}
			return null;
		}

		if (nowMs - this.#startedAtMs >= this.#noSpeechTimeoutMs) {
			this.#closed = true;
			return "no_speech";
		}
		return null;
	}
}

export class SimulatorRobotAudioAdapter {
	#speakerContext: AudioContext | undefined;
	#gainNode: GainNode | undefined;
	#nextPlayTime = 0;

	#captureContext: AudioContext | undefined;
	#micStream: MediaStream | undefined;
	#micSource: MediaStreamAudioSourceNode | undefined;
	#micAnalyser: AnalyserNode | undefined;
	#micWorklet: AudioWorkletNode | undefined;
	#micSilentSink: GainNode | undefined;
	#micActive = false;
	#micCounter = 0;
	#micCarry: number[] = [];

	get micActive(): boolean {
		return this.#micActive;
	}

	get micSupported(): boolean {
		return (
			typeof navigator !== "undefined" &&
			Boolean(navigator.mediaDevices?.getUserMedia)
		);
	}

	async unlock(): Promise<void> {
		const ctx = this.#ensureSpeakerContext();
		if (ctx && ctx.state === "suspended") {
			try {
				await ctx.resume();
			} catch {
				// Browser autoplay policies may defer resume until a user gesture.
			}
		}
	}

	#ensureSpeakerContext(): AudioContext | undefined {
		if (this.#speakerContext) {
			return this.#speakerContext;
		}
		if (typeof AudioContext === "undefined") {
			return undefined;
		}
		const ctx = new AudioContext();
		const gain = ctx.createGain();
		gain.gain.value = 0.85;
		gain.connect(ctx.destination);
		this.#speakerContext = ctx;
		this.#gainNode = gain;
		this.#nextPlayTime = 0;
		return ctx;
	}

	playSpeakerPcm(pcmBytes: Uint8Array, volumePercent = 80): void {
		const ctx = this.#ensureSpeakerContext();
		if (!ctx || !this.#gainNode || pcmBytes.byteLength < 2) {
			return;
		}
		if (ctx.state === "suspended") {
			void ctx.resume().catch(() => {});
		}
		this.#gainNode.gain.value = Math.max(0, Math.min(1, volumePercent / 100));
		const sampleCount = pcmBytes.byteLength >> 1;
		const buffer = ctx.createBuffer(1, sampleCount, ROBOT_AUDIO_SAMPLE_RATE);
		const channel = buffer.getChannelData(0);
		const view = new DataView(
			pcmBytes.buffer,
			pcmBytes.byteOffset,
			pcmBytes.byteLength,
		);
		for (let i = 0; i < sampleCount; i += 1) {
			channel[i] = view.getInt16(i * 2, true) / 32768;
		}
		const source = ctx.createBufferSource();
		source.buffer = buffer;
		source.connect(this.#gainNode);
		const now = ctx.currentTime;
		const startAt = Math.max(now + 0.015, this.#nextPlayTime);
		source.start(startAt);
		this.#nextPlayTime = startAt + buffer.duration;
	}

	stopSpeaker(): void {
		this.#nextPlayTime = 0;
	}

	async #acquireHardwareMicStream(): Promise<MediaStream> {
		const baseConstraints: MediaTrackConstraints = {
			channelCount: 1,
			echoCancellation: true,
			noiseSuppression: true,
			autoGainControl: true,
		};
		const initial = await navigator.mediaDevices.getUserMedia({
			audio: baseConstraints,
			video: false,
		});
		const firstLabel = initial.getAudioTracks()[0]?.label ?? "";
		if (!isVirtualMonitorAudioLabel(firstLabel)) {
			return initial;
		}

		// Initial track resolved to a PulseAudio/PipeWire speaker monitor loopback;
		// release it and probe enumerated audioinputs for a real hardware microphone.
		for (const track of initial.getTracks()) {
			track.stop();
		}
		if (typeof navigator.mediaDevices.enumerateDevices === "function") {
			const devices = await navigator.mediaDevices.enumerateDevices();
			for (const device of devices) {
				if (device.kind !== "audioinput" || !device.deviceId) {
					continue;
				}
				if (device.label && isVirtualMonitorAudioLabel(device.label)) {
					continue;
				}
				try {
					const candidate = await navigator.mediaDevices.getUserMedia({
						audio: {
							...baseConstraints,
							deviceId: { exact: device.deviceId },
						},
						video: false,
					});
					const candidateLabel = candidate.getAudioTracks()[0]?.label ?? "";
					if (!isVirtualMonitorAudioLabel(candidateLabel)) {
						return candidate;
					}
					for (const track of candidate.getTracks()) {
						track.stop();
					}
				} catch {
					// Continue probing remaining audioinput devices.
				}
			}
		}
		throw new Error(
			"No hardware microphone input found (only virtual speaker monitor sources are active).",
		);
	}

	async startMicrophone(options: StartMicrophoneOptions): Promise<boolean> {
		if (this.#micActive) {
			return true;
		}
		if (
			typeof navigator === "undefined" ||
			!navigator.mediaDevices?.getUserMedia ||
			typeof AudioContext === "undefined"
		) {
			return false;
		}

		await this.unlock();
		const stream = await this.#acquireHardwareMicStream();
		const captureCtx = new AudioContext();
		let workletUrl: string | undefined;
		try {
			if (captureCtx.state === "suspended") {
				await captureCtx.resume();
			}
			if (!captureCtx.audioWorklet || typeof AudioWorkletNode === "undefined") {
				throw new Error("AudioWorklet is not supported in this browser.");
			}
			const blob = new Blob([MIC_CAPTURE_WORKLET_SOURCE], {
				type: "application/javascript",
			});
			workletUrl = URL.createObjectURL(blob);
			await captureCtx.audioWorklet.addModule(workletUrl);
			URL.revokeObjectURL(workletUrl);
			workletUrl = undefined;

			const source = captureCtx.createMediaStreamSource(stream);
			const analyser = captureCtx.createAnalyser();
			analyser.fftSize = 2048;
			analyser.smoothingTimeConstant = 0.2;
			const freqBins = new Uint8Array(analyser.frequencyBinCount);
			const worklet = new AudioWorkletNode(
				captureCtx,
				MIC_CAPTURE_WORKLET_NAME,
				{
					numberOfInputs: 1,
					numberOfOutputs: 1,
					channelCount: 1,
				},
			);
			const silentSink = captureCtx.createGain();
			silentSink.gain.value = 0;

			const ratio = captureCtx.sampleRate / ROBOT_AUDIO_SAMPLE_RATE;
			const endpoint = new VoiceEndpointTracker({
				silenceMs: options.silenceMs,
				noSpeechTimeoutMs: options.noSpeechTimeoutMs,
			});
			let elapsedMs = 0;

			worklet.port.onmessage = (event: MessageEvent<ArrayBuffer>) => {
				if (!this.#micActive || !(event.data instanceof ArrayBuffer)) {
					return;
				}
				const input = new Float32Array(event.data);
				if (Math.abs(ratio - 1) < 0.01) {
					for (let i = 0; i < input.length; i += 1) {
						this.#micCarry.push(input[i] ?? 0);
					}
				} else {
					const outCount = Math.floor(input.length / ratio);
					for (let i = 0; i < outCount; i += 1) {
						const srcIdx = i * ratio;
						const i0 = Math.floor(srcIdx);
						const i1 = Math.min(input.length - 1, i0 + 1);
						const frac = srcIdx - i0;
						this.#micCarry.push(
							(input[i0] ?? 0) * (1 - frac) + (input[i1] ?? 0) * frac,
						);
					}
				}

				if (this.#micCarry.length < SAMPLES_PER_FRAME) {
					return;
				}

				analyser.getByteFrequencyData(freqBins);
				const voiceBandVolume = computeVoiceBandVolumeFromBins(
					freqBins,
					captureCtx.sampleRate,
					analyser.fftSize,
				);

				while (this.#micCarry.length >= SAMPLES_PER_FRAME) {
					const frameSamples = this.#micCarry.splice(0, SAMPLES_PER_FRAME);
					const pcm = new Uint8Array(ROBOT_AUDIO_FRAME_BYTES);
					const view = new DataView(pcm.buffer);
					let sumSq = 0;
					let peak = 0;
					for (let i = 0; i < SAMPLES_PER_FRAME; i += 1) {
						const clamped = Math.max(-1, Math.min(1, frameSamples[i] ?? 0));
						const absVal = Math.abs(clamped);
						if (absVal > peak) {
							peak = absVal;
						}
						sumSq += clamped * clamped;
						view.setInt16(i * 2, Math.round(clamped * 32767), true);
					}
					const rms = Math.sqrt(sumSq / SAMPLES_PER_FRAME);
					const counter = this.#micCounter;
					this.#micCounter = (this.#micCounter + 1) >>> 0;
					options.onFrame(counter, pcm, rms, peak);

					elapsedMs += FRAME_DURATION_MS;
					if (options.onAutoClose) {
						const closeReason = endpoint.step(elapsedMs, voiceBandVolume, rms);
						if (closeReason !== null) {
							const cb = options.onAutoClose;
							queueMicrotask(() => {
								if (this.#micActive) {
									cb(closeReason);
								}
							});
							return;
						}
					}
				}
			};

			source.connect(analyser);
			analyser.connect(worklet);
			worklet.connect(silentSink);
			silentSink.connect(captureCtx.destination);

			this.#captureContext = captureCtx;
			this.#micStream = stream;
			this.#micSource = source;
			this.#micAnalyser = analyser;
			this.#micWorklet = worklet;
			this.#micSilentSink = silentSink;
			this.#micActive = true;
			this.#micCarry = [];
			return true;
		} catch (error) {
			if (workletUrl) {
				URL.revokeObjectURL(workletUrl);
			}
			for (const track of stream.getTracks()) {
				track.stop();
			}
			void captureCtx.close().catch(() => {});
			throw error;
		}
	}

	stopMicrophone(): void {
		this.#micActive = false;
		this.#micCarry = [];
		if (this.#micWorklet) {
			this.#micWorklet.port.onmessage = null;
			this.#micWorklet.disconnect();
			this.#micWorklet = undefined;
		}
		if (this.#micAnalyser) {
			this.#micAnalyser.disconnect();
			this.#micAnalyser = undefined;
		}
		if (this.#micSource) {
			this.#micSource.disconnect();
			this.#micSource = undefined;
		}
		if (this.#micSilentSink) {
			this.#micSilentSink.disconnect();
			this.#micSilentSink = undefined;
		}
		if (this.#micStream) {
			for (const track of this.#micStream.getTracks()) {
				track.stop();
			}
			this.#micStream = undefined;
		}
		if (this.#captureContext) {
			void this.#captureContext.close().catch(() => {});
			this.#captureContext = undefined;
		}
	}

	dispose(): void {
		this.stopMicrophone();
		this.stopSpeaker();
		if (this.#speakerContext) {
			void this.#speakerContext.close().catch(() => {});
			this.#speakerContext = undefined;
			this.#gainNode = undefined;
		}
	}
}
