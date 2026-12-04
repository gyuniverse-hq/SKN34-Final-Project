import { requireNativeView as requireNativeViewManager, requireOptionalNativeModule } from 'expo';
import { NativeModules, Platform, type ViewProps } from 'react-native';
import Constants, { ExecutionEnvironment } from 'expo-constants';
import type { ComponentType } from 'react';
import { skinWebAssetsUrl } from '@/lib/skinWebHtml';
import type { SkinAnalysisResult, SkinCameraEvent, SkinIndicator, SkinWebRun, SkinPreview } from '@/types/skin';

interface SkinNativeModule {
  analyzeAsync(captureId: string): Promise<SkinAnalysisResult & { preview?: Omit<SkinPreview, 'runId'> }>;
  cancelAsync(): Promise<void>;
  addListener(event: 'onProgress', listener: (event: { indicator: SkinIndicator }) => void): { remove(): void };
}

export const skinAnalysisEnabled = process.env.EXPO_PUBLIC_ENABLE_SKIN_ANALYSIS === '1';
const native = Platform.OS === 'android' && skinAnalysisEnabled
  ? requireOptionalNativeModule<SkinNativeModule>('SkinAnalysis') : null;

/** Metro host (`host:port`) for `/skin-runtime/` assets. Resolved at run time. */
export function resolveSkinDevHostUri(): string | null {
  const fromConfig = Constants.expoConfig?.hostUri?.trim();
  if (fromConfig) return fromConfig;
  const legacy = (Constants as { manifest?: { debuggerHost?: string } }).manifest?.debuggerHost
    ?? (Constants as { manifest2?: { extra?: { expoClient?: { hostUri?: string } } } }).manifest2?.extra?.expoClient?.hostUri;
  if (legacy?.trim()) return legacy.trim();
  const scriptURL = (NativeModules.SourceCode as { scriptURL?: string } | undefined)?.scriptURL;
  if (!scriptURL) return null;
  try {
    const url = new URL(scriptURL);
    if (!url.hostname || url.protocol === 'file:') return null;
    return url.host;
  } catch {
    return null;
  }
}

const webViewRuntime = Constants.executionEnvironment === ExecutionEnvironment.StoreClient || __DEV__;
export const skinAnalysisUsesWebView = skinAnalysisEnabled && !native && webViewRuntime
  && (Platform.OS === 'android' || Platform.OS === 'ios') && !!resolveSkinDevHostUri();
export const skinAnalysisSupported = !!native || skinAnalysisUsesWebView;
let webAttempts = 0;
const webSessionId = `${Constants.sessionId}-${Date.now()}`;
export function createSkinWebRun(): SkinWebRun {
  const hostUri = resolveSkinDevHostUri();
  if (!skinAnalysisUsesWebView || !hostUri) throw new Error('skin.unsupported');
  const firstInProcess = webAttempts++ === 0;
  return { assetsUrl: skinWebAssetsUrl(hostUri), run: {
    runId: `${webSessionId}-${webAttempts}`, processId: webSessionId,
    firstInProcess, device: Constants.deviceName || Platform.OS,
    androidVersion: `${Platform.OS} ${Platform.Version}`, build: `${Constants.expoConfig?.version || 'unknown'}:expo-go:${__DEV__ ? 'dev' : 'production-js'}`,
  } };
}

export interface SkinCameraProps extends ViewProps {
  active: boolean;
  captureRequest: number;
  onCaptureState: (event: { nativeEvent: SkinCameraEvent }) => void;
}

// A getter prevents Expo Go from trying to resolve a missing native view at import time.
export function getSkinCameraView(): ComponentType<SkinCameraProps> {
  if (!native) throw new Error('skin.unsupported');
  return requireNativeViewManager<SkinCameraProps>('SkinAnalysis');
}

export function analyzeSkin(captureId: string) {
  if (!native) return Promise.reject(new Error('skin.unsupported'));
  return native.analyzeAsync(captureId);
}

export async function cancelSkinAnalysis() { await native?.cancelAsync(); }
export function onSkinProgress(listener: (event: { indicator: SkinIndicator }) => void) {
  return native?.addListener('onProgress', listener);
}
