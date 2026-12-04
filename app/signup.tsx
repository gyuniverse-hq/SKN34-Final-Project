import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';
import { Pressable, Text, View } from 'react-native';
import { AuthInput, AuthScreen, authStyles, FormMessage } from '@/components/auth/AuthForm';
import { hasAllConsents, NO_CONSENT, TermsAgreement } from '@/components/auth/TermsAgreement';
import { Button } from '@/components/ui/Button';
import { useSaveTermsConsent } from '@/hooks/useTermsConsent';
import {
  authErrorMessageKey,
  isAuthConfigured,
  isValidEmail,
  MIN_PASSWORD_LENGTH,
  newPasswordError,
  resendSignupEmail,
  signUpWithEmail,
} from '@/lib/auth';
import { useI18n } from '@/lib/i18n';
import { checkoutHref, loginHref, parseCheckoutSelection, parseLoginReturnTo } from '@/lib/routes';

export default function SignupScreen() {
  const router = useRouter();
  const { t } = useI18n();
  const params = useLocalSearchParams<{ email?: string; verify?: string; returnTo?: string; productId?: string; shadeId?: string }>();
  const returnTo = parseLoginReturnTo(params.returnTo);
  const selection = returnTo === 'checkout' ? parseCheckoutSelection(params) : undefined;
  const saveConsent = useSaveTermsConsent();
  const [email, setEmail] = useState(params.email ?? '');
  const [password, setPassword] = useState('');
  const [confirm, setConfirm] = useState('');
  const [consent, setConsent] = useState(NO_CONSENT);
  const [step, setStep] = useState<'form' | 'verify' | 'consent'>(params.verify && params.email ? 'verify' : 'form');
  const [verifiedUserId, setVerifiedUserId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const configured = isAuthConfigured();
  const address = email.trim();

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      await action();
    } catch (e) {
      setError(t(authErrorMessageKey(e)));
    } finally {
      setBusy(false);
    }
  };

  /** A retry after verification reuses the choices already made on the form. */
  const finish = async (userId: string | null) => {
    if (userId && hasAllConsents(consent)) {
      setVerifiedUserId(userId);
      setStep('consent');
      try {
        await saveConsent(userId);
      } catch {
        setError(t('consent.failed'));
        return;
      }
    }
    if (selection) router.replace(checkoutHref(selection));
    else if (returnTo?.startsWith('community-') && router.canGoBack()) router.back();
    else if (returnTo) router.replace(`/${returnTo}`);
    else router.dismissTo('/my');
  };

  const submitForm = () => {
    const problem = isValidEmail(address) ? newPasswordError(password, confirm) : 'auth.error.invalidEmail';
    if (problem) {
      setError(t(problem, { min: MIN_PASSWORD_LENGTH }));
      return;
    }
    return run(async () => {
      const { needsVerification, userId } = await signUpWithEmail(address, password);
      if (needsVerification) setStep('verify');
      else await finish(userId);
    });
  };

  const resend = () =>
    run(async () => {
      await resendSignupEmail(address);
      setInfo(t('signup.emailResent'));
    });

  if (step === 'consent') {
    return (
      <AuthScreen title={t('consent.title')}>
        <FormMessage tone="error" text={error} />
        <Button label={t('consent.submit')} onPress={() => run(() => finish(verifiedUserId))} loading={busy} />
      </AuthScreen>
    );
  }

  if (step === 'verify') {
    return (
      <AuthScreen title={t('signup.verifyTitle')} subtitle={t('signup.verifyBody', { email: address })}>
        <View style={authStyles.form}>
          <FormMessage tone="error" text={error} />
          <FormMessage tone="info" text={info} />
          <Button label={t('signup.goToLogin')} onPress={() => router.replace(loginHref(returnTo, selection))} disabled={busy} />
          <Button label={t('signup.resendEmail')} variant="ghost" onPress={resend} disabled={busy} />
        </View>
      </AuthScreen>
    );
  }

  return (
    <AuthScreen title={t('signup.title')} subtitle={t('signup.subtitle')}>
      <View style={authStyles.form}>
        <FormMessage tone="info" text={configured ? null : t('auth.notConfigured')} />
        <AuthInput
          value={email}
          onChangeText={setEmail}
          placeholder={t('login.email')}
          keyboardType="email-address"
          autoCapitalize="none"
          autoComplete="email"
        />
        <AuthInput
          value={password}
          onChangeText={setPassword}
          placeholder={t('login.password')}
          secureTextEntry
          autoComplete="new-password"
        />
        <AuthInput
          value={confirm}
          onChangeText={setConfirm}
          placeholder={t('auth.confirmPassword')}
          secureTextEntry
          autoComplete="new-password"
        />
        <FormMessage tone="info" text={t('auth.passwordHint', { min: MIN_PASSWORD_LENGTH })} />
        <TermsAgreement
          value={consent}
          onChange={setConsent}
          onOpenDoc={(doc) => router.push({ pathname: '/legal/[doc]', params: { doc } })}
        />
        <FormMessage tone="error" text={error} />
        <Button
          label={t('signup.submit')}
          onPress={submitForm}
          loading={busy}
          disabled={!configured || !address || !password || !confirm || !hasAllConsents(consent)}
        />
      </View>
      <Pressable accessibilityRole="button" style={authStyles.link} onPress={() => router.replace(loginHref(returnTo, selection))}>
        <Text style={authStyles.linkText}>{t('signup.haveAccount')}</Text>
      </Pressable>
    </AuthScreen>
  );
}
