import { AppState } from 'react-native';

export async function getArMicrophonePermission(onPrompt?: (open: boolean) => void) {
  const audio: typeof import('expo-audio') = require('expo-audio');
  const current = await audio.getRecordingPermissionsAsync();
  if (current.granted || !current.canAskAgain) return current;
  onPrompt?.(true);
  try {
    const permission = await audio.requestRecordingPermissionsAsync();
    if (permission.granted && AppState.currentState === 'background') {
      await new Promise<void>((resolve, reject) => {
        const sub = AppState.addEventListener('change', state => {
          if (state === 'active') { clearTimeout(timer); sub.remove(); resolve(); }
        });
        const timer = setTimeout(() => { sub.remove(); reject(new Error('App stayed in background')); }, 1500);
      });
    }
    return permission;
  } finally {
    onPrompt?.(false);
  }
}
