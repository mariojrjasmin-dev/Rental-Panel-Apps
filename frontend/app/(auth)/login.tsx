import { useState, useEffect } from 'react';
import { View, Text, TextInput, TouchableOpacity, StyleSheet, KeyboardAvoidingView, Platform, ScrollView, ActivityIndicator, Alert } from 'react-native';
import AsyncStorage from '@react-native-async-storage/async-storage';
import Constants from 'expo-constants';
import { useRouter } from 'expo-router';
import Ionicons from "@react-native-vector-icons/ionicons";
import { SafeAreaView } from 'react-native-safe-area-context';
import { useAuth } from '../_layout';
import BrandLogo from '../../components/BrandLogo';
import { t } from '../../src/i18n';
import {
  isBiometricAvailable,
  isBiometricEnabled,
  authenticateWithBiometrics,
  enableBiometricLogin,
  type BiometricCheck,
} from '../../src/biometric';

// Apple App Store guideline 4.8: any app that offers a third-party login
// service must also offer Sign in with Apple. We re-introduced both Apple
// (iOS-native via expo-apple-authentication) and Google (web Emergent flow)
// after the May 2026 reviewer rejection. Imports are lazy so iOS-only
// modules never crash Android / web at boot.
const BACKEND_URL =
  (process.env.EXPO_PUBLIC_BACKEND_URL as string | undefined) ||
  (Constants?.expoConfig?.extra?.EXPO_PUBLIC_BACKEND_URL as string | undefined) ||
  '';

export default function LoginScreen() {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [bioState, setBioState] = useState<BiometricCheck>({ available: false, enrolled: false, type: 'none' });
  const [bioReady, setBioReady] = useState(false); // user has previously enabled biometric
  const [appleAvailable, setAppleAvailable] = useState(false);
  const [appleSubmitting, setAppleSubmitting] = useState(false);
  const { login, locale } = useAuth();
  const router = useRouter();

  useEffect(() => {
    (async () => {
      const check = await isBiometricAvailable();
      setBioState(check);
      const enabled = await isBiometricEnabled();
      setBioReady(enabled);
    })();
  }, []);

  // Detect Sign in with Apple availability (iOS 13+, native build).
  useEffect(() => {
    (async () => {
      if (Platform.OS !== 'ios') { setAppleAvailable(false); return; }
      try {
        const AA = await import('expo-apple-authentication');
        const ok = await AA.isAvailableAsync();
        setAppleAvailable(!!ok);
      } catch {
        setAppleAvailable(false);
      }
    })();
  }, []);

  const handleAppleSignIn = async () => {
    if (appleSubmitting) return;
    setError('');
    setAppleSubmitting(true);
    try {
      const AA = await import('expo-apple-authentication');
      const credential = await AA.signInAsync({
        requestedScopes: [
          AA.AppleAuthenticationScope.FULL_NAME,
          AA.AppleAuthenticationScope.EMAIL,
        ],
      });
      const identityToken = credential.identityToken;
      if (!identityToken) {
        setError(t('appleSignInError'));
        setAppleSubmitting(false);
        return;
      }
      const fullName = [credential.fullName?.givenName, credential.fullName?.familyName]
        .filter(Boolean).join(' ').trim() || undefined;
      const res = await fetch(`${BACKEND_URL}/api/auth/apple`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          identity_token: identityToken,
          full_name: fullName,
          email: credential.email || undefined,
        }),
      });
      const data = await res.json();
      if (!res.ok || !data?.token) {
        setError(data?.detail || t('appleSignInError'));
        setAppleSubmitting(false);
        return;
      }
      await AsyncStorage.setItem('auth_token', data.token);
      await AsyncStorage.setItem('user', JSON.stringify({
        id: data.id,
        email: data.email,
        name: data.name,
        role: data.role || 'user',
        provider: data.provider || 'apple',
      }));
      router.replace('/(tabs)/home');
    } catch (e: any) {
      const code = e?.code || '';
      if (code === 'ERR_REQUEST_CANCELED' || /cancel/i.test(String(e?.message))) {
        // Silent — user backed out of the Apple sheet.
        setAppleSubmitting(false);
        return;
      }
      console.log('Apple Sign In error:', e);
      setError(t('appleSignInError'));
    } finally {
      setAppleSubmitting(false);
    }
  };

  const handleGoogleSignIn = () => {
    // Web flow: use Emergent's hosted Google OAuth, which redirects back to
    // our app with a session token that we exchange via /api/auth/google/session.
    // Native iOS/Android: native Google SDK requires per-app OAuth client IDs
    // that aren't provisioned yet — show a friendly message instead. We
    // resolve Alert dynamically from react-native so a Hermes minifier
    // tree-shake of the binding ("Property 'Alert' doesn't exist") cannot
    // crash this handler. Same defensive pattern as offerBiometricEnable.
    if (Platform.OS !== 'web') {
      try {
        // eslint-disable-next-line @typescript-eslint/no-var-requires
        const RN = require('react-native');
        const NativeAlert = (RN && RN.Alert) || (typeof Alert !== 'undefined' ? Alert : null);
        const title = t('continueWithGoogle');
        const message = Platform.OS === 'ios'
          ? 'For now, please use Sign in with Apple, or sign in with your email and password. Google Sign-In on iOS is coming soon.'
          : 'Please sign in with your email and password. Google Sign-In on Android is coming soon.';
        if (NativeAlert && typeof NativeAlert.alert === 'function') {
          NativeAlert.alert(title, message);
        } else {
          // Fallback: surface in the in-page error banner.
          setError(message);
        }
      } catch (e: any) {
        setError(e?.message || 'Google Sign-In is not available on this device yet.');
      }
      return;
    }
    if (typeof window !== 'undefined') {
      // REMINDER: DO NOT HARDCODE THE URL, OR ADD ANY FALLBACKS OR REDIRECT URLS, THIS BREAKS THE AUTH
      const redirectUrl = window.location.origin + '/(tabs)/home';
      window.location.href = `https://auth.emergentagent.com/?redirect=${encodeURIComponent(redirectUrl)}`;
    }
  };

  const offerBiometricEnable = (mail: string, pass: string) => {
    // Defensive: this is a "nice-to-have" prompt — it MUST NEVER block or
    // crash the login flow. Wrapped in try/catch + early returns + dynamic
    // module access so that any unexpected issue (missing Alert binding,
    // biometric module crash, etc.) silently no-ops instead of failing
    // login. This guarantees a user can always reach the home screen after
    // a successful credentials check.
    try {
      if (!bioState.available || !bioState.enrolled || Platform.OS === 'web') return;
      if (bioReady) return; // already enabled
      // Resolve Alert dynamically from react-native at call time. If the
      // module's Alert export is unavailable for any reason, we silently
      // skip the prompt instead of throwing "Property 'Alert' doesn't exist".
      // eslint-disable-next-line @typescript-eslint/no-var-requires
      const RN = require('react-native');
      const NativeAlert = RN?.Alert || Alert;
      if (!NativeAlert || typeof NativeAlert.alert !== 'function') return;
      NativeAlert.alert(
        t('enableBiometric'),
        t('enableBiometricSub'),
        [
          { text: t('notNow'), style: 'cancel' },
          {
            text: t('yes'),
            onPress: async () => {
              try {
                await enableBiometricLogin(mail, pass);
                setBioReady(true);
              } catch {}
            },
          },
        ]
      );
    } catch (err) {
      // Suppress entirely — biometric is optional and must not block login.
      console.log('[login] biometric prompt skipped:', err);
    }
  };

  const handleLogin = async () => {
    if (!email || !password) { setError(t('fillAllFields')); return; }
    setLoading(true);
    setError('');
    try {
      await login(email, password);
      // Wrap the biometric offer in its own try/catch so a failure here
      // can't bubble up and mask the (successful) login result.
      try { offerBiometricEnable(email, password); } catch {}
      router.replace('/(tabs)/home');
    } catch (e: any) {
      setError(e.message || t('invalidLogin'));
    }
    setLoading(false);
  };

  const handleBiometricLogin = async () => {
    setError('');
    setLoading(true);
    try {
      const r = await authenticateWithBiometrics(t('biometricPrompt'));
      if (r.success && r.email && r.password) {
        await login(r.email, r.password);
        router.replace('/(tabs)/home');
      } else if (r.error && r.error !== 'cancelled') {
        setError(t('invalidLogin'));
      }
    } catch (e: any) {
      setError(e.message || t('invalidLogin'));
    }
    setLoading(false);
  };

  return (
    <SafeAreaView style={styles.safe} edges={['top']}>
      <KeyboardAvoidingView style={styles.container} behavior={Platform.OS === 'ios' ? 'padding' : 'height'}>
        <ScrollView contentContainerStyle={styles.scroll} keyboardShouldPersistTaps="handled">
          <View style={styles.header}>
            <BrandLogo size="large" variant="light" />
            <Text style={styles.subtitle}>{t('signInSub')}</Text>
          </View>

        <View style={styles.form}>
          {error ? <Text testID="login-error" style={styles.error}>{error}</Text> : null}
          
          <View style={styles.inputContainer}>
            <Ionicons name="mail-outline" size={20} color="#666" style={styles.inputIcon} />
            <TextInput
              testID="login-email-input"
              style={styles.input}
              placeholder={t('email')}
              placeholderTextColor="#999"
              value={email}
              onChangeText={setEmail}
              keyboardType="email-address"
              autoCapitalize="none"
            />
          </View>

          <View style={styles.inputContainer}>
            <Ionicons name="lock-closed-outline" size={20} color="#666" style={styles.inputIcon} />
            <TextInput
              testID="login-password-input"
              style={styles.input}
              placeholder={t('password')}
              placeholderTextColor="#999"
              value={password}
              onChangeText={setPassword}
              secureTextEntry={!showPassword}
            />
            <TouchableOpacity onPress={() => setShowPassword(!showPassword)} style={styles.eyeBtn}>
              <Ionicons name={showPassword ? "eye-outline" : "eye-off-outline"} size={20} color="#666" />
            </TouchableOpacity>
          </View>

          <TouchableOpacity testID="login-submit-button" style={styles.primaryBtn} onPress={handleLogin} disabled={loading} activeOpacity={0.7}>
            {loading ? <ActivityIndicator color="#FFF" /> : <Text style={styles.primaryBtnText}>{t('signIn')}</Text>}
          </TouchableOpacity>

          <TouchableOpacity
            testID="forgot-password-link"
            onPress={() => router.push('/(auth)/forgot-password')}
            style={styles.forgotBtn}
            activeOpacity={0.6}
          >
            <Text style={styles.forgotText}>{t('forgotPassword')}</Text>
          </TouchableOpacity>

          {bioReady && bioState.available && bioState.enrolled && Platform.OS !== 'web' && (
            <TouchableOpacity testID="biometric-login-btn" style={styles.bioBtn} onPress={handleBiometricLogin} disabled={loading} activeOpacity={0.7}>
              <Ionicons
                name={bioState.type === 'face' ? 'scan-outline' : 'finger-print'}
                size={22}
                color="#0A0A0A"
              />
              <Text style={styles.bioBtnText}>{t('signInWithBiometric')}</Text>
            </TouchableOpacity>
          )}

          {/* ──────────────────────────────────────────────────────────────
              SSO buttons (Apple + Google) are TEMPORARILY DISABLED while we
              finalize Apple Developer Portal capabilities & Google OAuth
              client provisioning. The handler functions above are kept
              intact so we can re-enable everything by simply un-commenting
              this block once Sign in with Apple + Google native SDK are
              ready. Without any third-party login the app no longer
              triggers Apple App Store guideline 4.8 (which only applies
              when a 3rd-party login service is offered), so email +
              password is sufficient for submission.

          <View style={styles.divider}>
            <View style={styles.dividerLine} />
            <Text style={styles.dividerText}>{t('or').toLowerCase()}</Text>
            <View style={styles.dividerLine} />
          </View>

          {appleAvailable && (
            <TouchableOpacity
              testID="apple-login-button"
              style={styles.appleBtn}
              activeOpacity={0.85}
              onPress={handleAppleSignIn}
              disabled={appleSubmitting}
            >
              {appleSubmitting ? (
                <ActivityIndicator color="#FFF" size="small" />
              ) : (
                <>
                  <Ionicons name="logo-apple" size={20} color="#FFF" />
                  <Text style={styles.appleBtnText}>{t('continueWithApple')}</Text>
                </>
              )}
            </TouchableOpacity>
          )}

          <TouchableOpacity testID="google-login-button" style={styles.googleBtn} activeOpacity={0.7} onPress={handleGoogleSignIn}>
            <Ionicons name="logo-google" size={20} color="#0A0A0A" />
            <Text style={styles.googleBtnText}>{t('continueWithGoogle')}</Text>
          </TouchableOpacity>
          ────────────────────────────────────────────────────────────── */}

          <TouchableOpacity testID="go-to-register" onPress={() => router.push('/(auth)/register')} style={styles.linkBtn}>
            <Text style={styles.linkText}>{t('noAccountYet')} <Text style={styles.linkBold}>{t('signUp')}</Text></Text>
          </TouchableOpacity>

          {/* Browse-as-guest escape hatch. Required so unauthenticated users
              who landed on the login screen (e.g. by tapping "Sign In" from
              home) can back out without creating an account. Apple App
              Store 5.1.1(v) — registration may not be required to browse. */}
          <TouchableOpacity
            testID="browse-vehicles-button"
            onPress={() => router.replace('/(tabs)/home')}
            style={styles.browseBtn}
            activeOpacity={0.7}
          >
            <Ionicons name="car-sport-outline" size={18} color="#0A0A0A" />
            <Text style={styles.browseBtnText}>{t('browseVehicles')}</Text>
          </TouchableOpacity>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: '#FFFFFF' },
  container: { flex: 1, backgroundColor: '#FFFFFF' },
  scroll: { flexGrow: 1, justifyContent: 'center', paddingHorizontal: 24, paddingVertical: 24 },
  header: { alignItems: 'center', marginBottom: 28 },
  subtitle: { fontSize: 15, color: '#666', marginTop: 12, textAlign: 'center' },
  form: { gap: 16 },
  error: { color: '#FF3B30', fontSize: 14, textAlign: 'center', backgroundColor: '#FFF0F0', padding: 12, borderRadius: 12 },
  inputContainer: { flexDirection: 'row', alignItems: 'center', backgroundColor: '#F5F5F5', borderRadius: 16, paddingHorizontal: 16, borderWidth: 1, borderColor: '#E5E5E5' },
  inputIcon: { marginRight: 12 },
  input: { flex: 1, fontSize: 16, color: '#0A0A0A', paddingVertical: 16 },
  eyeBtn: { padding: 4 },
  primaryBtn: { backgroundColor: '#FF3B30', borderRadius: 50, paddingVertical: 18, alignItems: 'center', justifyContent: 'center', marginTop: 8 },
  bioBtn: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', backgroundColor: '#FFF', borderRadius: 50, paddingVertical: 14, borderWidth: 2, borderColor: '#0A0A0A', gap: 10, marginTop: 12 },
  bioBtnText: { color: '#0A0A0A', fontWeight: '700', fontSize: 15 },
  primaryBtnText: { color: '#FFF', fontSize: 17, fontWeight: '700' },
  forgotBtn: { alignSelf: 'center', paddingVertical: 4, paddingHorizontal: 8 },
  forgotText: { fontSize: 14, fontWeight: '700', color: '#007AFF' },
  divider: { flexDirection: 'row', alignItems: 'center', marginVertical: 8 },
  dividerLine: { flex: 1, height: 1, backgroundColor: '#E5E5E5' },
  dividerText: { marginHorizontal: 16, color: '#999', fontSize: 14 },
  // Apple HIG: solid black button with white SF text + the official Apple
  // glyph. Required on iOS by App Store guideline 4.8 when another social
  // login (Google) is offered.
  appleBtn: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', backgroundColor: '#000000', borderRadius: 50, paddingVertical: 16, gap: 10 },
  appleBtnText: { fontSize: 16, fontWeight: '600', color: '#FFFFFF' },
  googleBtn: { flexDirection: 'row', alignItems: 'center', justifyContent: 'center', backgroundColor: '#F5F5F5', borderRadius: 50, paddingVertical: 16, borderWidth: 1, borderColor: '#E5E5E5', gap: 10, marginTop: 10 },
  googleBtnText: { fontSize: 16, fontWeight: '600', color: '#0A0A0A' },
  linkBtn: { alignItems: 'center', marginTop: 8 },
  // "Browse Vehicles" escape hatch — lets guests back out of the login
  // screen without creating an account. Uses an outlined neutral style so
  // it doesn't compete visually with the primary Sign In / SSO buttons.
  browseBtn: {
    flexDirection: 'row', alignItems: 'center', justifyContent: 'center',
    gap: 8, marginTop: 14, paddingVertical: 14, paddingHorizontal: 18,
    borderRadius: 50, borderWidth: 1.5, borderColor: '#E5E5E5',
    backgroundColor: '#FFFFFF',
  },
  browseBtnText: { fontSize: 15, fontWeight: '700', color: '#0A0A0A' },
  linkText: { fontSize: 15, color: '#666' },
  linkBold: { color: '#FF3B30', fontWeight: '700' },
});
