import React from 'react';
import { View, Text, TouchableOpacity, StyleSheet } from 'react-native';
import { useRouter } from 'expo-router';
import Ionicons from "@react-native-vector-icons/ionicons";
import { t } from '../src/i18n';

/**
 * Friendly empty-state shown on login-gated screens (My Bookings,
 * Profile, etc.) when the user is browsing as a guest. Apple App Store
 * guideline 5.1.1(v) requires that account-based features show a clear
 * prompt rather than a hard wall.
 */
type Props = {
  icon?: keyof typeof Ionicons.glyphMap;
  title?: string;
  message?: string;
  ctaLabel?: string;
};

export default function LoginRequiredCard({
  icon = 'lock-closed-outline',
  title,
  message,
  ctaLabel,
}: Props) {
  const router = useRouter();
  return (
    <View style={styles.container} testID="login-required-card">
      <View style={styles.iconCircle}>
        <Ionicons name={icon} size={42} color="#FF3B30" />
      </View>
      <Text style={styles.title}>{title || t('signInRequiredTitle')}</Text>
      <Text style={styles.message}>{message || t('signInRequiredMsg')}</Text>
      <TouchableOpacity
        testID="login-required-cta"
        style={styles.cta}
        activeOpacity={0.7}
        onPress={() => router.push('/(auth)/login')}
      >
        <Ionicons name="log-in-outline" size={20} color="#FFFFFF" />
        <Text style={styles.ctaText}>{ctaLabel || t('signIn')}</Text>
      </TouchableOpacity>
      <TouchableOpacity
        testID="login-required-register"
        onPress={() => router.push('/(auth)/register')}
        style={styles.registerLink}
        activeOpacity={0.6}
      >
        <Text style={styles.registerText}>
          {t('noAccountYet')} <Text style={styles.registerBold}>{t('signUp')}</Text>
        </Text>
      </TouchableOpacity>
    </View>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    padding: 32,
    backgroundColor: '#FFFFFF',
  },
  iconCircle: {
    width: 96,
    height: 96,
    borderRadius: 48,
    backgroundColor: '#FFF0F0',
    alignItems: 'center',
    justifyContent: 'center',
    marginBottom: 20,
  },
  title: {
    fontSize: 22,
    fontWeight: '800',
    color: '#0A0A0A',
    textAlign: 'center',
    marginBottom: 8,
  },
  message: {
    fontSize: 15,
    color: '#666',
    textAlign: 'center',
    lineHeight: 22,
    marginBottom: 24,
    maxWidth: 320,
  },
  cta: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    backgroundColor: '#FF3B30',
    borderRadius: 50,
    paddingVertical: 16,
    paddingHorizontal: 36,
    minWidth: 220,
  },
  ctaText: { color: '#FFFFFF', fontSize: 16, fontWeight: '700' },
  registerLink: { marginTop: 18, paddingVertical: 8, paddingHorizontal: 8 },
  registerText: { fontSize: 14, color: '#666' },
  registerBold: { color: '#FF3B30', fontWeight: '700' },
});
