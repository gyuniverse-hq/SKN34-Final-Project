import { getArMicrophonePermission } from '@/lib/arMicrophonePermission';
import { useEffect, useRef, useState } from 'react';
import { Platform } from 'react-native';
import { uuid } from 'expo';
import type { AudioPlayer, AudioRecorder } from 'expo-audio';
import { File, Paths } from 'expo-file-system';
import * as Speech from 'expo-speech';
import { apiPostOwned, subscribeArIdentityChange, type ArRequestOwner } from '@/lib/api';
import { encodeArVoiceContext } from '@/lib/arVoiceContext';
import { getCurrentUserId } from '@/lib/auth';
import { useI18n, type Language, type TranslationKey } from '@/lib/i18n';

type Phase = 'idle' | 'preparing' | 'recording' | 'hearing' | 'transcribing' | 'thinking' | 'speaking' | 'aiSpeaking' | 'ending';
type Audio = typeof import('expo-audio');
const MAX_SEGMENT_MS = 30_000;
const QUIET_MS = 1_200;
const SAMPLE_MS = 100;
const TRANSCRIPTION_TIMEOUT_MS = 15_000;
const SPEECH_REQUEST_TIMEOUT_MS = 30_000;
const PLAYBACK_TIMEOUT_MS = 65_000;
const SPEECH_LOCALES: Record<Language, string> = { en: 'en-US', ko: 'ko-KR', ja: 'ja-JP', zh: 'zh-CN' };

class MeterUnavailable extends Error {}
class TranscriptionTimeout extends Error {}

async function beforeDeadline<T>(work: Promise<T>, expiresAt: number, signal: AbortSignal): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let cancel: (() => void) | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_, reject) => {
        cancel = () => reject(new Error('Voice session ended'));
        signal.addEventListener('abort', cancel);
        if (signal.aborted) cancel();
        timer = setTimeout(() => reject(new TranscriptionTimeout()), Math.max(0, expiresAt - Date.now()));
      }),
    ]);
  } finally {
    clearTimeout(timer);
    if (cancel) signal.removeEventListener('abort', cancel);
  }
}

// Native meters report dBFS. Compare sustained levels to this room and utterance.
function waitForUtterance(recorder: AudioRecorder, signal: AbortSignal, onSpeech: () => void): Promise<number> {
  return new Promise((resolve, reject) => {
    const start = Date.now();
    const recent: number[] = [];
    let floor: number | undefined;
    let peak = -160;
    let lastMeter = start;
    let lastSpeech = 0;
    let timer: ReturnType<typeof setInterval>;
    function finish(hasSpeech: boolean, error?: Error) {
      clearInterval(timer);
      signal.removeEventListener('abort', cancel);
      if (error) reject(error);
      else resolve(hasSpeech ? lastSpeech : 0);
    }
    function cancel() { finish(false); }
    timer = setInterval(() => {
      try {
        const { metering, isRecording } = recorder.getStatus();
        const now = Date.now();
        if (!isRecording && now - start > 500) {
          finish(false, new Error('Recording interrupted'));
          return;
        }
        if (typeof metering === 'number' && (Number.isFinite(metering) || metering === -Infinity)) {
          lastMeter = now;
          recent.push(Math.max(-160, metering));
          if (recent.length > 3) recent.shift();
          if (recent.length === 3) {
            const level = [...recent].sort((a, b) => a - b)[1];
            floor ??= level;
            if (!lastSpeech) {
              const rising = level >= Math.max(-65, floor + 8);
              // Someone may already be talking when the first samples arrive.
              const falling = floor >= -65 && level <= floor - 10;
              if (rising || falling) {
                peak = Math.max(floor, level);
                floor = Math.min(floor, level);
                lastSpeech = falling ? now - SAMPLE_MS : now;
                onSpeech();
              } else {
                floor += (level - floor) * 0.12;
              }
            } else if (level >= Math.max(-68, floor + 4, peak - 12)) {
              peak = Math.max(level, peak - 0.4);
              lastSpeech = now;
            }
          }
        } else if (now - lastMeter >= 1500) {
          finish(false, new MeterUnavailable());
          return;
        }
        if ((lastSpeech && now - lastSpeech >= QUIET_MS) || now - start >= MAX_SEGMENT_MS) {
          finish(lastSpeech > 0);
        }
      } catch {
        finish(false, new Error('Recorder unavailable'));
      }
    }, SAMPLE_MS);
    signal.addEventListener('abort', cancel);
    if (signal.aborted) cancel();
  });
}

async function capture(audio: Audio, signal: AbortSignal, setPhase: (phase: Phase) => void) {
  const options = { ...audio.RecordingPresets.HIGH_QUALITY, numberOfChannels: 1, bitRate: 64000, isMeteringEnabled: true };
  let recorder: AudioRecorder | undefined;
  let started = false;
  let uri: string | null = null;
  let expiresAt: number | undefined;
  await audio.setAudioModeAsync({ allowsRecording: true, playsInSilentMode: true });
  try {
    if (signal.aborted) return;
    recorder = new audio.AudioModule.AudioRecorder({ ...options, ...(Platform.OS === 'ios' ? options.ios : options.android) });
    await recorder.prepareToRecordAsync(options);
    uri = recorder.uri;
    if (signal.aborted) return;
    recorder.record({ forDuration: 31 });
    started = true;
    setPhase('recording');
    const hasSpeech = await waitForUtterance(recorder, signal, () => setPhase('hearing'));
    expiresAt = Date.now() + TRANSCRIPTION_TIMEOUT_MS;
    if (hasSpeech && !signal.aborted) setPhase('transcribing');
    started = false;
    await beforeDeadline(recorder.stop(), expiresAt, signal);
    uri = recorder.uri ?? uri;
    if (signal.aborted || !hasSpeech) return;
    if (!uri) throw new Error('Missing recording');
    const bytes = await beforeDeadline(new File(uri).arrayBuffer(), expiresAt, signal);
    return { bytes, expiresAt, speechEnd: hasSpeech };
  } finally {
    try {
      if (started && recorder) {
        await beforeDeadline(recorder.stop(), Date.now() + TRANSCRIPTION_TIMEOUT_MS, signal).catch(() => {});
      }
      uri = recorder?.uri ?? uri;
      recorder?.release();
      if (uri) {
        const file = new File(uri);
        if (file.exists) file.delete();
      }
    } finally {
      await beforeDeadline(audio.setAudioModeAsync({ allowsRecording: false }),
        expiresAt ?? Date.now() + TRANSCRIPTION_TIMEOUT_MS, signal);
    }
  }
}

async function playReplyAudio(wav: ArrayBuffer, signal: AbortSignal, onStart: () => void) {
  const audio: Audio = require('expo-audio');
  const file = new File(Paths.cache, `ar-reply-${uuid.v4()}.wav`);
  try {
    await file.create();
    await file.write(wav);
    if (signal.aborted) return;
    await audio.setAudioModeAsync({ allowsRecording: false, playsInSilentMode: true });
    if (signal.aborted) return;
    const player = audio.createAudioPlayer({ uri: file.uri });
    let listener: ReturnType<AudioPlayer['addListener']> | undefined;
    try {
      let started = false;
      const playback = new Promise<void>((resolve, reject) => {
        listener = player.addListener('playbackStatusUpdate', status => {
          if (status.error) reject(new Error(status.error));
          else if (status.didJustFinish) resolve();
          else if (status.playing && !started && !signal.aborted) {
            started = true;
            onStart();
          }
        });
        player.play();
      });
      await beforeDeadline(playback, Date.now() + PLAYBACK_TIMEOUT_MS, signal);
    } finally {
      listener?.remove();
      player.remove();
    }
  } finally {
    if (file.exists) await file.delete();
  }
}

export function useArVoice(
  active: boolean,
  onTranscript: (text: string, signal: AbortSignal, onPainted?: () => void) => Promise<string | undefined>,
  getKeywords: () => readonly string[],
  onPermissionPrompt?: (open: boolean) => void,
) {
  const { language } = useI18n();
  const available = Platform.OS === 'ios' || Platform.OS === 'android';
  const enabled = active && available;
  const [phase, setPhase] = useState<Phase>('idle');
  const [notice, setNotice] = useState<TranslationKey | null>(null);
  const [muted, setMuted] = useState(false);
  const generation = useRef(0);
  const session = useRef<AbortController | null>(null);
  const output = useRef(true);
  const cancelReply = useRef<(() => Promise<void> | undefined) | null>(null);
  const send = useRef(onTranscript);
  const keywordsForTurn = useRef(getKeywords);
  send.current = onTranscript;
  keywordsForTurn.current = getKeywords;

  function stopSpeech() {
    return cancelReply.current?.();
  }

  function end() {
    generation.current++;
    session.current?.abort();
    stopSpeech();
    setPhase(session.current ? 'ending' : 'idle');
  }

  useEffect(() => {
    if (!enabled) return;
    setNotice(null);
    const unsubscribe = subscribeArIdentityChange(end);
    return () => { unsubscribe(); end(); };
  }, [enabled, language]);

  async function speak(text: string, owner?: ArRequestOwner, onStart?: (generated: boolean) => void) {
    const controller = new AbortController();
    const { signal } = controller;
    let stopDevice: (() => Promise<void>) | undefined;
    const cancel = () => {
      controller.abort();
      return stopDevice?.();
    };
    cancelReply.current = cancel;
    setNotice(null);
    try {
      let wav: ArrayBuffer | null = null;
      if (owner?.kind === 'user') {
        const request = apiPostOwned<ArrayBuffer | null>('/api/chat/ar-control/speech', { text }, {
          expectedOwner: owner,
          signal,
          readResponse: async response => {
            if (response.status === 204) return null;
            if (response.headers.get('content-type') !== 'audio/wav') throw new Error('Invalid reply audio');
            return response.arrayBuffer();
          },
        });
        const reply = await beforeDeadline(request, Date.now() + SPEECH_REQUEST_TIMEOUT_MS, signal);
        wav = reply.data;
      }
      if (signal.aborted) return;
      if (wav) {
        await playReplyAudio(wav, signal, () => onStart?.(true));
      } else {
        await new Promise<void>((resolve, reject) => {
          stopDevice = () => Speech.stop().catch(() => {}).finally(resolve);
          Speech.speak(text, {
            language: SPEECH_LOCALES[language],
            onStart: () => { if (!signal.aborted) onStart?.(false); },
            onDone: resolve,
            onStopped: resolve,
            onError: reject,
          });
        });
      }
    } catch {
      if (!signal.aborted) setNotice('ar.voice.speechFailed');
    } finally {
      controller.abort();
      if (cancelReply.current === cancel) cancelReply.current = null;
    }
  }

  async function run() {
    if (session.current) return;
    const controller = new AbortController();
    const { signal } = controller;
    session.current = controller;
    setNotice(null);
    setPhase('preparing');
    try {
      const audio: Audio = require('expo-audio');
      await stopSpeech();
      if (signal.aborted) return;
      const permission = await getArMicrophonePermission(onPermissionPrompt);
      if (signal.aborted) return;
      if (!permission.granted) { setNotice('ar.voice.permission'); return; }
      while (!signal.aborted) {
        const recording = await capture(audio, signal, setPhase);
        if (signal.aborted || !recording) continue;
        const request = new AbortController();
        let transcript: { data: { text: string }; owner: ArRequestOwner };
        try {
          transcript = await beforeDeadline(apiPostOwned<{ text: string }>(
            '/api/chat/ar-control/transcribe', recording.bytes, {
              signal: request.signal, transcriptionContext: encodeArVoiceContext(language, keywordsForTurn.current()),
            }),
          recording.expiresAt, signal);
        } finally {
          request.abort();
        }
        if (signal.aborted) return;
        const text = transcript.data.text?.trim();
        if (!text) throw new Error('Empty transcript');
        setPhase('thinking');
        const elapsed = () => Date.now() - recording.speechEnd;
        let screenMs: number | undefined;
        const answer = await send.current(text, signal, () => {
          screenMs = elapsed();
          if (__DEV__) console.info('[ar-voice-paint]', { screenMs });
        });
        if (!signal.aborted && output.current && answer) {
          setPhase('speaking');
          await speak(answer, transcript.owner, generated => {
            if (generated) setPhase('aiSpeaking');
            if (__DEV__) console.info('[ar-voice-timing]', { screenMs, speechMs: elapsed() });
          });
        }
      }
    } catch (error) {
      if (!signal.aborted) {
        if (error instanceof TranscriptionTimeout) setNotice('ar.voice.timeout');
        else setNotice(error instanceof MeterUnavailable ? 'ar.voice.meterUnavailable' : 'ar.voice.failed');
      }
    } finally {
      session.current = null;
      setPhase('idle');
    }
  }

  function microphone() {
    if (session.current) { end(); return; }
    if (!enabled) return;
    void run();
  }

  function toggleSound() {
    output.current = !output.current;
    setMuted(!output.current);
    if (!output.current) stopSpeech();
  }

  function beginReply() {
    const turn = ++generation.current;
    const stopped = stopSpeech();
    const canSpeak = () => enabled && turn === generation.current && output.current && !session.current;
    return async (text: string | undefined) => {
      if (!text || !canSpeak()) return;
      try {
        const userId = await getCurrentUserId();
        await stopped;
        if (canSpeak()) await speak(text, userId ? { kind: 'user', id: userId } : undefined);
      } catch {
        if (canSpeak()) setNotice('ar.voice.speechFailed');
      }
    };
  }

  return { available, phase, notice, muted, microphone, toggleSound, beginReply };
}
