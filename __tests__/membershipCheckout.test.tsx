import renderer, { act } from 'react-test-renderer';
import { AppState, type AppStateStatus } from 'react-native';
import * as WebBrowser from 'expo-web-browser';
import MembershipScreen from '@/app/membership';
import { Button } from '@/components/ui/Button';
import type { SkinAccess } from '@/hooks/useSkinAccess';
import { apiPost } from '@/lib/api';

const mockAccess = {
  owner: 'user-1',
  ready: true,
  subscribed: false,
  error: false,
  subscriptionMode: 'test_checkout' as SkinAccess['subscriptionMode'],
  retry: jest.fn(),
};

jest.mock('@expo/vector-icons/Ionicons', () => 'Ionicons');
jest.mock('expo-image', () => ({ Image: 'Image' }));
jest.mock('expo-linear-gradient', () => ({ LinearGradient: 'LinearGradient' }));
jest.mock('expo-web-browser', () => ({ openBrowserAsync: jest.fn() }));
jest.mock('expo-router', () => ({
  useRouter: () => ({}),
  useFocusEffect: (effect: () => void) => jest.requireActual('react').useEffect(effect, [effect]),
}));
jest.mock('@tanstack/react-query', () => ({ useQueryClient: () => ({}) }));
jest.mock('@/hooks/useSkinAccess', () => ({ useSkinAccess: () => mockAccess }));
jest.mock('@/lib/api', () => ({ apiPost: jest.fn() }));
jest.mock('@/lib/skinProfile', () => ({ readSkinProfile: jest.fn() }));
jest.mock('@/lib/skinRegistration', () => ({ registerSkinReport: jest.fn() }));
jest.mock('@/lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }));

let screen: renderer.ReactTestRenderer;

afterEach(async () => {
  await act(async () => { screen?.unmount(); });
  jest.restoreAllMocks();
  jest.clearAllMocks();
});

it('opens the server-enabled test checkout and refreshes on returning to the app', async () => {
  mockAccess.subscriptionMode = 'test_checkout';
  let onAppStateChange: ((state: AppStateStatus) => void) | undefined;
  jest.spyOn(AppState, 'addEventListener').mockImplementation((_type, listener) => {
    onAppStateChange = listener;
    return { remove: jest.fn() };
  });
  const url = 'https://example.com/pay/membership/test';
  jest.mocked(apiPost).mockResolvedValue({ checkoutUrl: url });
  jest.mocked(WebBrowser.openBrowserAsync).mockResolvedValue({
    type: 'opened' as WebBrowser.WebBrowserResultType,
  });
  await act(async () => { screen = renderer.create(<MembershipScreen />); });

  const button = screen.root.findByType(Button);
  expect(button.props.label).toBe('skinAccess.testCheckout');
  await act(async () => { button.props.onPress(); });
  expect(apiPost).toHaveBeenCalledWith('/api/payments/skin-subscription', {}, {
    expectedUserId: 'user-1',
  });
  expect(WebBrowser.openBrowserAsync).toHaveBeenCalledWith(url);
  expect(mockAccess.retry).not.toHaveBeenCalled();
  await act(async () => { onAppStateChange?.('active'); });
  expect(mockAccess.retry).toHaveBeenCalledWith({ cancelRefetch: false });
});

it.each(['dev_grant', 'unavailable'] as const)(
  'disables joining when the server reports %s',
  async subscriptionMode => {
    mockAccess.subscriptionMode = subscriptionMode;
    await act(async () => { screen = renderer.create(<MembershipScreen />); });
    const button = screen.root.findByType(Button);
    expect(button.props.label).toBe('skinAccess.unavailable');
    expect(button.props.disabled).toBe(true);
    await act(async () => { button.props.onPress(); });
    expect(apiPost).not.toHaveBeenCalled();
  }
);
