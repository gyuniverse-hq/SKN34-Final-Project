import AsyncStorage from '@react-native-async-storage/async-storage';
import { useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useRef, useState } from 'react';
import { apiPost } from '@/lib/api';
import { getCurrentUserId } from '@/lib/auth';
import { readSkinProfile } from '@/lib/skinProfile';
import { skinAnalysisSupported } from '@/lib/skinAnalysis';
import { STORAGE_KEYS } from '@/lib/storage';

async function firstVisit() {
  const owner = await getCurrentUserId();
  const marker = owner ? `${STORAGE_KEYS.firstArInvitation}:${owner}` : STORAGE_KEYS.firstArInvitation;
  if (await AsyncStorage.getItem(marker)) return null;
  await AsyncStorage.setItem(marker, '1');
  const eligible = owner
    ? await apiPost<boolean>('/api/me/skin-access/first-ar-visit', {}, { expectedUserId: owner, timeoutMs: 2500 })
    : !await AsyncStorage.getItem(STORAGE_KEYS.guestSkinTrial);
  return eligible && !await readSkinProfile(owner) ? { owner } : null;
}

export function useFirstArExit() {
  const router = useRouter();
  const pending = useRef(false);
  const visit = useRef<ReturnType<typeof firstVisit> | null>(null);
  const leaveAfterInvite = useRef<(() => void) | null>(null);
  const [skinInviteVisible, setSkinInviteVisible] = useState(false);

  useFocusEffect(useCallback(() => {
    if (skinAnalysisSupported) visit.current = firstVisit().catch(() => null);
    return () => {
      visit.current = null;
      if (leaveAfterInvite.current) {
        leaveAfterInvite.current = null;
        pending.current = false;
        setSkinInviteVisible(false);
      }
    };
  }, []));

  const exitAr = useCallback(async (leave: () => void) => {
    if (pending.current) return;
    if (!skinAnalysisSupported) { leave(); return; }
    pending.current = true;
    const current = visit.current;
    const eligible = await current;
    const sameOwner = eligible && (await getCurrentUserId().catch(() => undefined)) === eligible.owner;
    if (visit.current !== current || !sameOwner) {
      pending.current = false;
      if (visit.current === current) leave();
      return;
    }
    visit.current = null;
    leaveAfterInvite.current = leave;
    setSkinInviteVisible(true);
  }, []);

  const respondToSkinInvite = useCallback((openAnalysis: boolean) => {
    const leave = leaveAfterInvite.current;
    if (!leave) return;
    leaveAfterInvite.current = null;
    pending.current = false;
    setSkinInviteVisible(false);
    if (openAnalysis) router.replace('/skin-analysis');
    else leave();
  }, [router]);

  return { exitAr, skinInviteVisible, respondToSkinInvite };
}
