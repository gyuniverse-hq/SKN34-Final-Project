import Ionicons from '@expo/vector-icons/Ionicons';
import { Stack, useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useQueryClient } from '@tanstack/react-query';
import { skinAccessKey, useSkinAccess } from '@/hooks/useSkinAccess';
import { ApiError } from '@/lib/api';
import { notify, offerAction } from '@/lib/confirm';
import { registerSkinReport } from '@/lib/skinRegistration';
import type { SkinProfileV4 } from '@/types/skin';
import { useCameraPermissions } from 'expo-camera';
import * as ImagePicker from 'expo-image-picker';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ActivityIndicator, BackHandler, Linking, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { Button } from '@/components/ui/Button';
import { SkinCamera } from '@/components/skin/SkinCamera';
import { SkinCaptureGuide } from '@/components/skin/SkinCaptureGuide';
import { SkinSurvey } from '@/components/skin/SkinSurvey';
import { theme } from '@/constants/theme';
import { useMemberCameraConsent } from '@/hooks/useMemberCameraConsent';
import { useOwnedSkinProfile } from '@/hooks/useOwnedSkinProfile';
import { useSkinAnalysis } from '@/hooks/useSkinAnalysis';
import { useI18n } from '@/lib/i18n';
import { skinAnalysisSupported, skinAnalysisUsesWebView } from '@/lib/skinAnalysis';

export default function SkinAnalysisScreen() {
  return skinAnalysisSupported ? <SupportedSkinAnalysis /> : <UnavailableSkinAnalysis />;
}

function UnavailableSkinAnalysis() {
  const router = useRouter();
  const { t } = useI18n();
  const { from } = useLocalSearchParams<{ from?: string }>();
  const { profile, loading } = useOwnedSkinProfile();
  useFocusEffect(useCallback(() => {
    if (loading) return;
    if (profile) {
      if (from !== 'recheck') router.dismissTo('/skin-recommendations');
      return;
    }
    notify(t('skinFlow.consent.captureOff'));
    if (router.canGoBack()) router.back();
    else router.replace('/(tabs)');
  }, [from, loading, profile, router, t]));

  if (!loading && profile && from === 'recheck') return <View style={styles.center}>
    <Text style={styles.body}>{t('skinFlow.consent.captureOff')}</Text>
    <Button label={t('home.skinViewSavedReport')} onPress={() => router.push('/skin-recommendations')} />
  </View>;
  return <>
    <Stack.Screen options={{ headerShown: false }} />
    <ActivityIndicator color={theme.colors.rose} />
  </>;
}

function SupportedSkinAnalysis() {
  const access = useSkinAccess();
  const cameraChoice = useMemberCameraConsent();
  if (cameraChoice.loading) return <ActivityIndicator color={theme.colors.rose} />;
  return <AnalysisSession key={access.owner} access={access}
    guest={!cameraChoice.member} needsTermsReview={cameraChoice.member && !cameraChoice.granted} />;
}

function AnalysisSession({ access, guest, needsTermsReview }: {
  access: ReturnType<typeof useSkinAccess>;
  guest: boolean;
  needsTermsReview: boolean;
}) {
  const { t } = useI18n();
  const router = useRouter();
  const usedFreeAnalysis = useRef(false);
  const cache = useQueryClient();
  const register = async (profile: SkinProfileV4) => {
    try { usedFreeAnalysis.current = await registerSkinReport(profile, access.owner) === 'free'; }
    catch (error) {
      if (error instanceof ApiError && error.code === 'skin_access_required') {
        void access.retry();
        router.replace('/membership');
      }
      throw error;
    }
    void cache.invalidateQueries({ queryKey: skinAccessKey(access.owner) });
  };
  const [, requestCameraPermission, getCameraPermission] = useCameraPermissions({ get: false });
  const flow = useSkinAnalysis(register);
  const [photoError, setPhotoError] = useState(false);
  const focused = useRef(false);
  const captureActionPending = useRef(false);
  const { phase, cancel } = flow;
  useEffect(() => {
    if (phase === 'done') router.replace(usedFreeAnalysis.current
      ? { pathname: '/skin-recommendations', params: { freeTrial: '1' } } : '/skin-recommendations');
  }, [phase, router]);
  const saving = phase === 'saving';
  const done = phase === 'done';
  const leave = useCallback(() => {
    if (saving || done) return;
    cancel();
    if (router.canGoBack()) router.back();
    else router.replace('/(tabs)');
  }, [cancel, done, router, saving]);
  useFocusEffect(useCallback(() => {
    focused.current = true;
    const subscription = BackHandler.addEventListener('hardwareBackPress', () => {
      leave();
      return true;
    });
    return () => { focused.current = false; subscription.remove(); };
  }, [leave]));
  const headerOptions = useMemo(() => ({
    title: t('skin.title'),
    headerTitleAlign: 'center' as const,
    headerBackVisible: false,
    gestureEnabled: false,
    headerLeft: () => done ? null : (
      <Pressable accessibilityRole="button" accessibilityLabel={t('common.back')}
        accessibilityState={{ disabled: saving }} disabled={saving} onPress={leave}
        style={({ pressed }) => [styles.backButton, (saving || pressed) && styles.backButtonFaded]}>
        <Ionicons name="arrow-back" size={23} color={theme.colors.ink} />
      </Pressable>
    ),
  }), [done, leave, saving, t]);

  const openSettings = () => { void Linking.openSettings().catch(() => notify(t('skin.permissionDenied'))); };

  async function begin() {
    if (!focused.current || needsTermsReview || captureActionPending.current) return;
    captureActionPending.current = true;
    try {
      const current = await getCameraPermission();
      if (!focused.current) return;
      const permission = current.granted || !current.canAskAgain ? current : await requestCameraPermission();
      if (!focused.current) return;
      if (permission.granted) await flow.start();
      else if (!permission.canAskAgain) {
        offerAction(t('skin.permissionDenied'), t('skin.openSettings'), t('common.cancel'), openSettings, () => {});
      }
    } catch {
      if (focused.current) notify(t('skin.permissionCheckFailed'));
    } finally {
      captureActionPending.current = false;
    }
  }

  async function choosePhoto() {
    if (!focused.current || needsTermsReview || captureActionPending.current) return;
    captureActionPending.current = true;
    setPhotoError(false);
    try {
      const selected = await ImagePicker.launchImageLibraryAsync({ mediaTypes: ['images'], base64: true, quality: 0.8 });
      if (!focused.current || selected.canceled) return;
      const photo = selected.assets[0]?.base64;
      if (!photo || photo.length > 16 * 1024 * 1024) { setPhotoError(true); return; }
      await flow.start(photo);
    } catch { if (focused.current) setPhotoError(true); }
    finally { captureActionPending.current = false; }
  }
  const { profile, loading: profileLoading } = useOwnedSkinProfile();
  const reportButton = !profileLoading && profile ? <Button label={t('home.skinViewSavedReport')}
    variant="secondary" onPress={() => router.push('/skin-recommendations')} /> : null;
  const checkAccess = phase === 'ready' && !needsTermsReview;
  return <SafeAreaView edges={['bottom']} style={styles.screen}>
    <Stack.Screen options={headerOptions} />
    {(flow.phase === 'camera' || (flow.phase === 'analysis' && flow.webRun)) && <SkinCamera
      state={flow.camera} onCapture={flow.onCapture} webRun={flow.webRun} onWebEvent={flow.onWebEvent} analyzing={flow.phase === 'analysis'} />}
    {checkAccess && !access.ready ? <View style={styles.center}>
      {access.error ? <Button label={t('skin.retry')} onPress={() => { void access.retry(); }} />
        : <ActivityIndicator color={theme.colors.rose} />}
      {reportButton}
    </View> : checkAccess && access.trialUsed && !access.subscribed ? <View style={styles.center}>
      <Text style={styles.body}>{t('skinAccess.used')}</Text>
      <Button label={t('skinAccess.viewMembership')} onPress={() => router.replace('/membership')} />
      {reportButton}
    </View> : flow.phase === 'ready' ? <ScrollView contentContainerStyle={styles.ready} keyboardShouldPersistTaps="handled">
      <SkinCaptureGuide />
      <Text style={styles.notice}>{t('skin.localNotice')}{'\n'}{t('skinFlow.consent.notMedical')}</Text>
      {photoError && <Text accessibilityRole="alert" style={styles.body}>{t('skin.photoError')}</Text>}
      <View style={styles.readyActions}>
        {needsTermsReview ? <Button label={t('consent.review')} onPress={() => router.push('/terms-consent')} /> : <>
          <Button label={t(guest ? 'skinFlow.consent.start' : 'skin.start')} onPress={() => { void begin(); }} />
          {skinAnalysisUsesWebView && <Button label={t(guest ? 'skinFlow.consent.choosePhoto' : 'skin.choosePhoto')}
            variant="secondary" onPress={() => { void choosePhoto(); }} />}
        </>}
        {reportButton}
      </View>
      {skinAnalysisUsesWebView && <Text style={styles.help}>{t('skin.expoHelp')}</Text>}
    </ScrollView> : flow.phase === 'camera' ? null : flow.phase === 'analysis' ? <View style={styles.center}>
      <ActivityIndicator size="large" color={theme.colors.rose} />
      <Text style={styles.title}>{t('skin.analyzing')}</Text>
      <Text accessibilityLiveRegion="polite" style={styles.body}>{t(`skin.indicator.${flow.indicator}`)}</Text>
    </View> : flow.phase === 'survey' || flow.phase === 'saving' ? <SkinSurvey answers={flow.answers} onChange={flow.setAnswers}
      onFinish={() => { void flow.finish(); }} complete={flow.complete} saving={flow.phase === 'saving'} error={flow.error === 'storage'} />
      : flow.phase === 'done' ? <View style={styles.center}><ActivityIndicator color={theme.colors.rose} /></View> : <View style={styles.center}>
        <Text accessibilityRole="alert" style={styles.body}>{t(flow.error === 'permission' ? 'skin.permissionDenied' : flow.error === 'model' ? 'skin.modelFailed' : flow.error === 'camera' ? 'skin.guidance.cameraError' : flow.error === 'guide' ? 'skin.guideFailed' : 'skin.analysisFailed')}</Text>
        {flow.error === 'permission' && <Button label={t('skin.openSettings')} onPress={openSettings} />}
        {photoError && <Text accessibilityRole="alert" style={styles.body}>{t('skin.photoError')}</Text>}
        <Button label={t('skin.retry')} onPress={() => { void begin(); }} />
        {skinAnalysisUsesWebView && <Button label={t('skin.choosePhoto')} variant="secondary" onPress={() => { void choosePhoto(); }} />}
      </View>}
  </SafeAreaView>;
}
const styles = StyleSheet.create({
  screen: { flex: 1, padding: 20, gap: 16, backgroundColor: theme.colors.surface },
  backButton: { width: 44, height: 44, alignItems: 'center', justifyContent: 'center' },
  backButtonFaded: { opacity: 0.45 },
  center: { flex: 1, justifyContent: 'center', gap: 24 },
  ready: {
    flexGrow: 1,
    alignSelf: 'center',
    width: '100%',
    maxWidth: 480,
    gap: theme.spacing.md,
    paddingBottom: theme.spacing.md,
  },
  readyActions: { gap: theme.spacing.sm },
  notice: {
    padding: theme.spacing.md,
    borderRadius: theme.radius.md,
    backgroundColor: theme.colors.roseSoft,
    fontSize: theme.font.small,
    lineHeight: 19,
    color: theme.colors.inkMuted,
  },
  title: { fontSize: 24, fontWeight: '700', textAlign: 'center', color: theme.colors.ink },
  body: { fontSize: 16, lineHeight: 25, textAlign: 'center', color: theme.colors.inkMuted },
  help: { fontSize: 14, color: theme.colors.inkMuted, textAlign: 'center' },
});
