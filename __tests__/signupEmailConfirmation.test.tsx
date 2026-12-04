import renderer, { act } from 'react-test-renderer';
import SignupScreen from '@/app/signup';
import { AuthInput, AuthScreen, FormMessage } from '@/components/auth/AuthForm';
import { TermsAgreement } from '@/components/auth/TermsAgreement';
import { Button } from '@/components/ui/Button';

const mockReplace = jest.fn();
const mockResend = jest.fn();
const mockSignUp = jest.fn();
let mockParams: Record<string, string> = {};

jest.mock('@expo/vector-icons/Ionicons', () => 'Ionicons');
jest.mock('@/components/ui/Mascot', () => ({ Mascot: () => null }));
jest.mock('expo-router', () => ({
  useRouter: () => ({ replace: mockReplace, push: jest.fn(), dismissTo: jest.fn(), canGoBack: () => false }),
  useLocalSearchParams: () => mockParams,
}));
jest.mock('@/hooks/useTermsConsent', () => ({ useSaveTermsConsent: () => jest.fn() }));
jest.mock('@/lib/auth', () => ({
  isAuthConfigured: () => true,
  isValidEmail: () => true,
  newPasswordError: () => null,
  MIN_PASSWORD_LENGTH: 8,
  authErrorMessageKey: () => 'error',
  resendSignupEmail: (...args: unknown[]) => mockResend(...args),
  signUpWithEmail: (...args: unknown[]) => mockSignUp(...args),
}));
jest.mock('@/lib/i18n', () => ({ useI18n: () => ({ t: (key: string, params?: { email?: string }) => params?.email ? `${key}:${params.email}` : key }) }));

describe('signup email confirmation', () => {
  beforeEach(() => { jest.clearAllMocks(); mockParams = {}; mockResend.mockResolvedValue(undefined); mockSignUp.mockResolvedValue({ needsVerification: true, userId: null }); });

  it('shows the link instructions after signup and resends the email', async () => {
    let screen!: renderer.ReactTestRenderer;
    await act(async () => { screen = renderer.create(<SignupScreen />); });
    const inputs = screen.root.findAllByType(AuthInput);
    await act(async () => {
      inputs[0].props.onChangeText('qa@example.com');
      inputs[1].props.onChangeText('password');
      inputs[2].props.onChangeText('password');
      screen.root.findByType(TermsAgreement).props.onChange({ terms: true, privacy: true, age: true });
    });
    await act(async () => { await screen.root.findByProps({ label: 'signup.submit' }).props.onPress(); });
    expect(screen.root.findByType(AuthScreen).props.subtitle).toBe('signup.verifyBody:qa@example.com');
    expect(screen.root.findAllByType(AuthInput)).toHaveLength(0);
    await act(async () => { await screen.root.findByProps({ label: 'signup.resendEmail' }).props.onPress(); });
    expect(mockResend).toHaveBeenCalledWith('qa@example.com');
    expect(screen.root.findAllByType(FormMessage).some(node => node.props.text === 'signup.emailResent')).toBe(true);
    await act(async () => { screen.unmount(); });
  });

  it('returns unconfirmed users to login while preserving the checkout destination', async () => {
    mockParams = { verify: '1', email: 'qa@example.com', returnTo: 'checkout', productId: 'p1', shadeId: 's1' };
    let screen!: renderer.ReactTestRenderer;
    await act(async () => { screen = renderer.create(<SignupScreen />); });
    expect(screen.root.findByType(AuthScreen).props.subtitle).toBe('signup.verifyBody:qa@example.com');
    await act(async () => { screen.root.findAllByType(Button).find(node => node.props.label === 'signup.goToLogin')!.props.onPress(); });
    expect(mockReplace).toHaveBeenCalledWith({ pathname: '/login', params: { returnTo: 'checkout', productId: 'p1', shadeId: 's1' } });
    await act(async () => { screen.unmount(); });
  });
});
