/**
 * Gemini Live API (`BidiGenerateContentConstrained`) WebSocket Transport.
 *
 * Streams 16kHz PCM16 microphone audio to Gemini Live, plays 24kHz PCM16
 * response audio, handles barge-in interruptions, and forwards function calls
 * to FastAPI `/api/v1/voice/tools/execute`.
 */

export interface GeminiLiveTransportCallbacks {
  onOpen: () => void;
  onListening: () => void;
  onSpeaking: () => void;
  onProcessing: () => void;
  onInterrupted: () => void;
  onToolCall: (callId: string, name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  onError: (message: string) => void;
  onClose: () => void;
}

function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.byteLength; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

function base64ToInt16(base64: string): Int16Array {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new Int16Array(bytes.buffer);
}

export class GeminiLiveTransport {
  private ws: WebSocket | null = null;
  private captureCtx: AudioContext | null = null;
  private playbackCtx: AudioContext | null = null;
  private processor: ScriptProcessorNode | null = null;
  private nextPlayTime = 0;
  private activeSources: AudioBufferSourceNode[] = [];
  private closed = false;

  public connect(
    websocketUrl: string,
    ephemeralToken: string,
    model: string,
    voiceName: string,
    localStream: MediaStream,
    callbacks: GeminiLiveTransportCallbacks
  ): void {
    const separator = websocketUrl.includes("?") ? "&" : "?";
    const url = `${websocketUrl}${separator}access_token=${encodeURIComponent(ephemeralToken)}`;
    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => {
      if (this.closed) return;
      const modelPath = model.startsWith("models/") ? model : `models/${model}`;
      ws.send(
        JSON.stringify({
          setup: {
            model: modelPath,
            generationConfig: {
              responseModalities: ["AUDIO"],
              speechConfig: {
                voiceConfig: {
                  prebuiltVoiceConfig: {
                    voiceName: voiceName || "Charon",
                  },
                },
              },
            },
          },
        })
      );
      this.startAudioCapture(localStream);
      callbacks.onOpen();
    };

    ws.onmessage = async (event: MessageEvent) => {
      if (this.closed) return;
      try {
        const raw = typeof event.data === "string" ? event.data : await (event.data as Blob).text();
        const msg = JSON.parse(raw) as Record<string, unknown>;

        if (msg.setupComplete) {
          callbacks.onListening();
          // Trigger natural receptionist greeting on call connect, matching previous Realtime behavior
          this.sendTextTurn(
            "The caller has just connected. Greet them warmly using your configured business greeting and ask how you can help them today."
          );
          return;
        }

        const serverContent = msg.serverContent as Record<string, unknown> | undefined;
        if (serverContent) {
          if (serverContent.interrupted) {
            this.stopPlayback();
            callbacks.onInterrupted();
            return;
          }
          const modelTurn = serverContent.modelTurn as { parts?: Array<{ inlineData?: { data?: string; mimeType?: string } }> } | undefined;
          if (modelTurn?.parts) {
            for (const part of modelTurn.parts) {
              const b64 = part.inlineData?.data;
              if (b64) {
                callbacks.onSpeaking();
                this.enqueuePcm24k(b64);
              }
            }
          }
          if (serverContent.turnComplete) {
            callbacks.onListening();
          }
        }

        const toolCall = msg.toolCall as {
          functionCalls?: Array<{ id?: string; name?: string; args?: Record<string, unknown> }>;
        } | undefined;
        if (toolCall?.functionCalls?.length) {
          callbacks.onProcessing();
          const responses = [];
          for (const fc of toolCall.functionCalls) {
            const callId = fc.id || `call_${Date.now()}`;
            const name = fc.name || "";
            const result = await callbacks.onToolCall(callId, name, fc.args || {});
            responses.push({ id: callId, name, response: { result } });
          }
          if (this.ws && this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(JSON.stringify({ toolResponse: { functionResponses: responses } }));
          }
        }
      } catch {
        // Ignore malformed non-JSON frames safely
      }
    };

    ws.onerror = () => {
      if (!this.closed) {
        callbacks.onError("Gemini Live WebSocket connection encountered an error.");
      }
    };

    ws.onclose = () => {
      if (!this.closed) {
        callbacks.onClose();
      }
    };
  }

  private startAudioCapture(stream: MediaStream): void {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx({ sampleRate: 16000 });
    this.captureCtx = ctx;
    this.playbackCtx = new AudioCtx({ sampleRate: 24000 });
    const source = ctx.createMediaStreamSource(stream);
    const processor = ctx.createScriptProcessor(4096, 1, 1);
    this.processor = processor;
    // Route through a zero-gain node so onaudioprocess fires without echoing mic audio to speakers
    const silentSink = ctx.createGain();
    silentSink.gain.value = 0;

    processor.onaudioprocess = (e: AudioProcessingEvent) => {
      if (this.closed || !this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      const input = e.inputBuffer.getChannelData(0);
      const pcm16 = new Int16Array(input.length);
      for (let i = 0; i < input.length; i += 1) {
        const s = Math.max(-1, Math.min(1, input[i]));
        pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      this.ws.send(
        JSON.stringify({
          realtimeInput: {
            mediaChunks: [
              {
                mimeType: "audio/pcm;rate=16000",
                data: arrayBufferToBase64(pcm16.buffer),
              },
            ],
          },
        })
      );
    };

    source.connect(processor);
    processor.connect(silentSink);
    silentSink.connect(ctx.destination);
  }

  private enqueuePcm24k(base64: string): void {
    const ctx = this.playbackCtx;
    if (!ctx) return;
    if (ctx.state === "suspended") {
      void ctx.resume();
    }
    const pcm16 = base64ToInt16(base64);
    const float32 = new Float32Array(pcm16.length);
    for (let i = 0; i < pcm16.length; i += 1) {
      float32[i] = pcm16[i] / 32768;
    }
    const buffer = ctx.createBuffer(1, float32.length, 24000);
    buffer.copyToChannel(float32, 0);
    const src = ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(ctx.destination);
    const now = ctx.currentTime;
    const startAt = Math.max(now, this.nextPlayTime);
    src.start(startAt);
    this.nextPlayTime = startAt + buffer.duration;
    this.activeSources.push(src);
    src.onended = () => {
      this.activeSources = this.activeSources.filter((s) => s !== src);
    };
  }

  public stopPlayback(): void {
    for (const src of this.activeSources) {
      try {
        src.stop();
      } catch {
        // ignore already stopped
      }
    }
    this.activeSources = [];
    this.nextPlayTime = 0;
  }

  public sendTextTurn(text: string): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
    this.ws.send(
      JSON.stringify({
        clientContent: {
          turns: [{ role: "user", parts: [{ text }] }],
          turnComplete: true,
        },
      })
    );
  }

  public close(): void {
    this.closed = true;
    this.stopPlayback();
    if (this.processor) {
      try {
        this.processor.disconnect();
      } catch {
        // ignore
      }
      this.processor = null;
    }
    if (this.captureCtx) {
      try {
        void this.captureCtx.close();
      } catch {
        // ignore
      }
      this.captureCtx = null;
    }
    if (this.playbackCtx) {
      try {
        void this.playbackCtx.close();
      } catch {
        // ignore
      }
      this.playbackCtx = null;
    }
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // ignore
      }
      this.ws = null;
    }
  }
}
