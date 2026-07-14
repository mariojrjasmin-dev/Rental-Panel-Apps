/**
 * SuspensionGate
 * ------------------------------------------------------------
 * Wraps the entire app. Once the SUSPEND_AT_UTC timestamp is
 * reached, an opaque, non-dismissible modal is shown covering
 * the whole screen. Users cannot interact with the app until
 * the constant is updated & the app is redeployed.
 *
 * Suspension trigger:
 *   Tuesday, July 7, 2026 at 00:01 EDT
 *   → 2026-07-07T04:01:00Z (UTC)
 *
 * To lift the suspension: change SUSPEND_AT_UTC to a future date
 * (or the year 2099) and redeploy.
 * ------------------------------------------------------------
 */
import React, { useEffect, useState } from 'react';
import { View, Text, StyleSheet, Platform } from 'react-native';

// Trigger disabled — set to year 2099 so the client-side gate is effectively inert.
// To re-arm, change SUSPEND_AT_UTC to the desired ISO date and redeploy.
const SUSPEND_AT_UTC = '2099-01-01T00:00:00Z';

const SUSPENSION_TITLE = 'Service Suspended';
const SUSPENSION_MSG = 'System is suspended please contact the administrator.';

export default function SuspensionGate({ children }: { children: React.ReactNode }) {
  const [suspended, setSuspended] = useState<boolean>(() => Date.now() >= new Date(SUSPEND_AT_UTC).getTime());

  useEffect(() => {
    if (suspended) return;
    const deadline = new Date(SUSPEND_AT_UTC).getTime();
    // Schedule an exact-time flip so no manual refresh is required.
    const ms = deadline - Date.now();
    if (ms <= 0) {
      setSuspended(true);
      return;
    }
    // Cap timers to 24h (setTimeout upper bound is ~24.8d, but we re-check every minute anyway).
    const tickerMs = Math.min(ms, 60 * 1000);
    const t = setInterval(() => {
      if (Date.now() >= deadline) {
        setSuspended(true);
      }
    }, tickerMs);
    return () => clearInterval(t);
  }, [suspended]);

  if (!suspended) return <>{children}</>;

  return (
    <View style={styles.overlay} pointerEvents="auto">
      <View style={styles.card}>
        <Text style={styles.icon}>⛔</Text>
        <Text style={styles.title}>{SUSPENSION_TITLE}</Text>
        <Text style={styles.message}>{SUSPENSION_MSG}</Text>
        <View style={styles.divider} />
        <Text style={styles.subtle}>
          If you believe this is a mistake, please reach out to the administrator.
        </Text>
      </View>
    </View>
  );
}

const styles = StyleSheet.create({
  overlay: {
    position: 'absolute',
    top: 0,
    left: 0,
    right: 0,
    bottom: 0,
    // @ts-ignore — web-only for maximum coverage over the whole page
    ...(Platform.OS === 'web' ? { position: 'fixed', width: '100vw', height: '100vh' as any } : {}),
    backgroundColor: 'rgba(15, 23, 42, 0.92)',
    alignItems: 'center',
    justifyContent: 'center',
    zIndex: 99999,
    padding: 24,
  },
  card: {
    backgroundColor: '#ffffff',
    borderRadius: 20,
    padding: 28,
    maxWidth: 420,
    width: '100%',
    alignItems: 'center',
    shadowColor: '#000',
    shadowOpacity: 0.25,
    shadowRadius: 24,
    shadowOffset: { width: 0, height: 8 },
    elevation: 12,
    borderTopWidth: 5,
    borderTopColor: '#dc2626',
  },
  icon: {
    fontSize: 56,
    marginBottom: 12,
  },
  title: {
    fontSize: 22,
    fontWeight: '800',
    color: '#111827',
    textAlign: 'center',
    marginBottom: 10,
  },
  message: {
    fontSize: 15,
    color: '#374151',
    textAlign: 'center',
    lineHeight: 22,
    marginBottom: 12,
  },
  divider: {
    height: 1,
    backgroundColor: '#e5e7eb',
    alignSelf: 'stretch',
    marginVertical: 12,
  },
  subtle: {
    fontSize: 12,
    color: '#6b7280',
    textAlign: 'center',
    lineHeight: 18,
  },
});
