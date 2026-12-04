import AsyncStorage from '@react-native-async-storage/async-storage';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { PermissionStatus, type PermissionResponse } from 'expo';
import { launchImageLibraryAsync } from 'expo-image-picker';
import { useEffect } from 'react';
import { Linking } from 'react-native';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import HomeScreen from '@/app/(tabs)/index';
import SkinAnalysisScreen from '@/app/skin-analysis';
import { SkinMatchSection } from '@/components/skin/SkinMatchSection';
import { Button } from '@/components/ui/Button';
import { useFirstArExit } from '@/hooks/useFirstArExit';
import { useSkinMatchedProducts } from '@/hooks/useSkinMatchedProducts';
import { apiPost } from '@/lib/api';
import { notify, offerAction } from '@/lib/confirm';
import { useProducts } from '@/lib/queries';
import { readSkinProfile } from '@/lib/skinProfile';
import type { SkinProfile } from '@/types/skin';

const mockPush = jest.fn();
const mockReplace = jest.fn();
const mockBack = jest.fn();
const mockDismissTo = jest.fn();
const mockGetCameraPermission = jest.fn<Promise<PermissionResponse>, []>();
const mockRequestCameraPermission = jest.fn<Promise<PermissionResponse>, []>();
const mockStartAnalysis = jest.fn();
const mockCancelAnalysis = jest.fn();
let mockCanGoBack = false;
let mockCaptureSupported = true;
let mockOwner: string | null = null;
let mockTermsGranted = false;
let mockProfile: SkinProfile | null = null;
let mockSubscribed = false;
jest.mock('expo-router', () => ({
  useLocalSearchParams: () => ({}),
  useRouter: () => ({ replace: mockReplace, push: mockPush, back: mockBack, dismissTo: mockDismissTo, canGoBack: () => mockCanGoBack }),
  useFocusEffect: (cb: () => () => void) => jest.requireActual('react').useEffect(cb, [cb]),
  Stack: { Screen: () => null },
}));
jest.mock('expo-camera', () => ({ useCameraPermissions: () => [null, mockRequestCameraPermission, mockGetCameraPermission] }));
jest.mock('expo-image-picker', () => ({ launchImageLibraryAsync: jest.fn() }));
jest.mock('@/lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }));
jest.mock('@/lib/auth', () => ({ getCurrentUserId: async () => mockOwner }));
jest.mock('@/lib/api', () => ({ apiPost: jest.fn() }));
jest.mock('@/lib/confirm', () => ({ notify: jest.fn(), offerAction: jest.fn() }));
jest.mock('@/lib/skinAnalysis', () => ({
  get skinAnalysisSupported() { return mockCaptureSupported; },
  skinAnalysisUsesWebView: true,
}));
jest.mock('@/lib/skinProfile', () => ({ readSkinProfile: jest.fn() }));
jest.mock('@/hooks/useOwnedSkinProfile', () => ({ useOwnedSkinProfile: () => ({ profile: mockProfile, loading: false }) }));
jest.mock('@/hooks/useMemberCameraConsent', () => ({ useMemberCameraConsent: () => ({ loading: false, member: !!mockOwner, granted: mockTermsGranted }) }));
jest.mock('@/hooks/useSkinAccess', () => ({ useSkinAccess: () => ({ owner: mockOwner, ready: true, subscribed: mockSubscribed }) }));
jest.mock('@/hooks/useSkinAnalysis', () => ({ useSkinAnalysis: () => ({ phase: 'ready', start: mockStartAnalysis, cancel: mockCancelAnalysis }) }));
jest.mock('@/lib/queries', () => ({
  useProducts: jest.fn(() => ({ data: [] })), useStyleLooks: () => ({ data: [] }),
  useProductDiscoveryOrder: () => ({ data: { hot: [], makeup: [], skincare: [], newArrivals: [] } }),
}));
jest.mock('@expo/vector-icons/Ionicons', () => 'Ionicons');
jest.mock('@expo/vector-icons/MaterialCommunityIcons', () => 'MaterialCommunityIcons');
jest.mock('react-native-safe-area-context', () => ({ SafeAreaView: 'SafeAreaView' }));
jest.mock('@/components/celeb/KStyleCollection', () => ({ KStyleCollection: 'Collection' }));
jest.mock('@/components/home/HomeCatalog', () => ({ HomeCategories: 'Categories', HomeProductSection: 'ProductSection' }));
jest.mock('@/components/home/HomeSearch', () => ({ HomeSearch: 'HomeSearch' }));
jest.mock('@/components/shop/ShopHeaderActions', () => ({ ShopHeaderActions: 'HeaderActions' }));
jest.mock('@/components/skin/SkinCamera', () => ({ SkinCamera: 'SkinCamera' }));
jest.mock('@/components/skin/SkinCaptureGuide', () => ({ SkinCaptureGuide: 'SkinCaptureGuide' }));
jest.mock('@/lib/skinFilters', () => ({ suggestConcerns: () => ['dryness'] }));

let tree: ReactTestRenderer;
let arExit: ReturnType<typeof useFirstArExit>;
let home: ReturnType<typeof useSkinMatchedProducts>;
function Probe() {
  const exit = useFirstArExit();
  const match = useSkinMatchedProducts();
  useEffect(() => { arExit = exit; home = match; });
  return null;
}
async function visit() { await act(async () => { tree = create(<Probe />); }); }
async function renderSkinAnalysis() {
  const client = new QueryClient();
  await act(async () => { tree = create(<QueryClientProvider client={client}><SkinAnalysisScreen /></QueryClientProvider>); });
}

function cameraPermission(granted: boolean, canAskAgain: boolean): PermissionResponse {
  return { granted, canAskAgain, expires: 'never', status: granted ? PermissionStatus.GRANTED : PermissionStatus.DENIED };
}

function analysisButton(label: string) {
  return tree.root.find(node => node.type === Button && node.props.label === label);
}

beforeEach(async () => {
  jest.clearAllMocks();
  await AsyncStorage.clear();
  mockCanGoBack = false;
  mockCaptureSupported = true;
  mockOwner = null;
  mockTermsGranted = false;
  mockProfile = null;
  mockSubscribed = false;
  jest.mocked(readSkinProfile).mockResolvedValue(null);
  mockGetCameraPermission.mockReset().mockResolvedValue(cameraPermission(false, true));
  mockRequestCameraPermission.mockReset().mockResolvedValue(cameraPermission(true, true));
});
afterEach(async () => {
  await act(async () => { tree?.unmount(); });
  jest.restoreAllMocks();
});

it('offers analysis once to a first-time AR guest, and opens the capture guide on acceptance', async () => {
  const leave = jest.fn();
  await visit();
  await act(async () => { await arExit.exitAr(leave); });
  expect(arExit.skinInviteVisible).toBe(true);
  expect(leave).not.toHaveBeenCalled();
  await act(async () => { arExit.respondToSkinInvite(true); });
  expect(mockReplace).toHaveBeenCalledWith('/skin-analysis');
  await act(async () => { tree.unmount(); });
  await visit();
  await act(async () => { await arExit.exitAr(leave); });
  expect(arExit.skinInviteVisible).toBe(false);
  expect(leave).toHaveBeenCalledTimes(1);
});

it('shows the first AR invite for a member and resumes the original exit on dismissal', async () => {
  mockOwner = 'new-member';
  jest.mocked(apiPost).mockResolvedValue(true);
  const leave = jest.fn();
  await visit();
  await act(async () => { await arExit.exitAr(leave); });
  expect(apiPost).toHaveBeenCalledWith('/api/me/skin-access/first-ar-visit', {}, {
    expectedUserId: 'new-member', timeoutMs: 2500,
  });
  expect(arExit.skinInviteVisible).toBe(true);
  await act(async () => {
    arExit.respondToSkinInvite(false);
    arExit.respondToSkinInvite(false);
  });
  expect(arExit.skinInviteVisible).toBe(false);
  expect(leave).toHaveBeenCalledTimes(1);
  expect(mockReplace).not.toHaveBeenCalled();
});

it('skips the AR prompt when analysis happened on this device or the account already used AR or analysis', async () => {
  const leave = jest.fn();
  jest.mocked(readSkinProfile).mockResolvedValue({} as SkinProfile);
  await visit();
  await act(async () => { await arExit.exitAr(leave); });
  expect(arExit.skinInviteVisible).toBe(false);
  await act(async () => { tree.unmount(); });
  mockOwner = 'returning';
  jest.mocked(readSkinProfile).mockResolvedValue(null);
  jest.mocked(apiPost).mockResolvedValue(false);
  await visit();
  await act(async () => { await arExit.exitAr(leave); });
  expect(arExit.skinInviteVisible).toBe(false);
  expect(leave).toHaveBeenCalledTimes(2);
});

it.each([[false, false], [false, true], [true, false], [true, true]])(
  'only loads recommendation products with a local report (%s) and subscription (%s)', async (analyzed, subscribed) => {
    mockProfile = analyzed ? {} as SkinProfile : null;
    mockSubscribed = subscribed;
    await visit();
    expect(home.visible).toBe(analyzed && subscribed);
    expect(Boolean(home.needsSubscription)).toBe(analyzed && !subscribed);
    expect(useProducts).toHaveBeenCalledWith({ category: 'skincare', concerns: ['dryness'] }, analyzed && subscribed);
  });

it.each([
  [false, 'skinAccess.afterAnalysis', '/skin-analysis'],
  [true, 'skinAccess.afterJoin', { pathname: '/skin-analysis', params: { from: 'recheck' } }],
] as const)('keeps the home entry visible with the appropriate action (analyzed %s)', async (analyzed, message, path) => {
  mockProfile = analyzed ? {} as SkinProfile : null;
  await act(async () => { tree = create(<HomeScreen />); });
  const section = tree.root.findByType(SkinMatchSection);
  expect(section.props.availability).toBe(message);
  expect(section.findAllByProps({ children: message }).length).toBeGreaterThan(0);
  const action = section.findAll(node => node.props.accessibilityRole === 'button' && typeof node.props.onPress === 'function')[0];
  action.props.onPress();
  expect(mockPush).toHaveBeenCalledWith(path);
});

it('opens the saved report from the capture guide without starting the camera', async () => {
  mockProfile = {} as SkinProfile;
  mockSubscribed = true;
  await renderSkinAnalysis();
  await act(async () => { analysisButton('home.skinViewSavedReport').props.onPress(); });
  expect(mockPush).toHaveBeenCalledWith('/skin-recommendations');
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
});

it('requests system permission when a guest starts capture and opens the camera after approval', async () => {
  await renderSkinAnalysis();
  expect(mockGetCameraPermission).not.toHaveBeenCalled();
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
  await act(async () => { analysisButton('skinFlow.consent.start').props.onPress(); });
  expect(mockRequestCameraPermission).toHaveBeenCalledTimes(1);
  expect(mockStartAnalysis).toHaveBeenCalledTimes(1);
});

it('keeps the guide open if the system permission prompt is declined', async () => {
  mockRequestCameraPermission.mockResolvedValue(cameraPermission(false, true));
  await renderSkinAnalysis();
  await act(async () => { analysisButton('skinFlow.consent.start').props.onPress(); });
  expect(mockRequestCameraPermission).toHaveBeenCalledTimes(1);
  expect(mockStartAnalysis).not.toHaveBeenCalled();
  expect(offerAction).not.toHaveBeenCalled();
});

it('opens Settings when permission is blocked and checks it again after return', async () => {
  mockGetCameraPermission.mockResolvedValueOnce(cameraPermission(false, false)).mockResolvedValueOnce(cameraPermission(true, true));
  const openSettings = jest.spyOn(Linking, 'openSettings').mockResolvedValue(undefined);
  await renderSkinAnalysis();
  const start = analysisButton('skinFlow.consent.start');
  await act(async () => { start.props.onPress(); });
  expect(offerAction).toHaveBeenCalledWith('skin.permissionDenied', 'skin.openSettings', 'common.cancel', expect.any(Function), expect.any(Function));
  expect(mockStartAnalysis).not.toHaveBeenCalled();
  await act(async () => { jest.mocked(offerAction).mock.calls[0][3](); });
  expect(openSettings).toHaveBeenCalledTimes(1);
  await act(async () => { start.props.onPress(); });
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
  expect(mockStartAnalysis).toHaveBeenCalledTimes(1);
});

it('allows a guest to select a photo without asking for camera permission', async () => {
  jest.mocked(launchImageLibraryAsync).mockResolvedValue({ canceled: false, assets: [{ uri: 'file:///photo.jpg', width: 24, height: 24, base64: 'test-photo' }] });
  await renderSkinAnalysis();
  await act(async () => { analysisButton('skinFlow.consent.choosePhoto').props.onPress(); });
  expect(mockGetCameraPermission).not.toHaveBeenCalled();
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
  expect(mockStartAnalysis).toHaveBeenCalledWith('test-photo');
});

it('sends a member who needs terms consent to review the account terms', async () => {
  mockOwner = 'member-needs-consent';
  await renderSkinAnalysis();
  await act(async () => { analysisButton('consent.review').props.onPress(); });
  expect(tree.root.findAllByType(Button)).toHaveLength(1);
  expect(mockPush).toHaveBeenCalledWith('/terms-consent');
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
  expect(launchImageLibraryAsync).not.toHaveBeenCalled();
});

it.each([false, true])('shows an alert when capture and a saved report are unavailable (has history %s)', async hasHistory => {
  mockCaptureSupported = false;
  mockCanGoBack = hasHistory;
  await renderSkinAnalysis();
  expect(notify).toHaveBeenCalledWith('skinFlow.consent.captureOff');
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
  expect(mockBack).toHaveBeenCalledTimes(hasHistory ? 1 : 0);
  expect(mockReplace.mock.calls).toEqual(hasHistory ? [] : [['/(tabs)']]);
});

it('opens a saved report even when capture is unavailable', async () => {
  mockCaptureSupported = false;
  mockProfile = {} as SkinProfile;
  await renderSkinAnalysis();
  expect(mockDismissTo).toHaveBeenCalledWith('/skin-recommendations');
  expect(notify).not.toHaveBeenCalled();
  expect(mockRequestCameraPermission).not.toHaveBeenCalled();
});
