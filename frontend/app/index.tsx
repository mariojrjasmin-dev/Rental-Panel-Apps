import { useEffect } from 'react';
import { useRouter } from 'expo-router';
import { View, ActivityIndicator, StyleSheet, Platform } from 'react-native';
import { useAuth } from './_layout';

export default function Index() {
  const { user, loading } = useAuth();
  const router = useRouter();

  useEffect(() => {
    // Host-based redirect for the admin subdomain.
    // If visitors land on adminpanel.<anything>, send them straight to the HTML admin panel
    // instead of the customer-facing mobile/web app.
    if (Platform.OS === 'web' && typeof window !== 'undefined') {
      const host = window.location.hostname || '';
      if (host.startsWith('adminpanel.')) {
        window.location.replace('/api/admin-panel');
        return;
      }
    }
    if (!loading) {
      // GUEST MODE (Apple App Store 5.1.1(v)): always route to the public
      // home screen so unauthenticated users can browse cars, view detail
      // pages and locations without being forced to sign in. The login
      // gate now only kicks in on account-based actions (Book Now,
      // My Bookings, Profile).
      router.replace('/(tabs)/home');
    }
  }, [user, loading]);

  return (
    <View style={styles.container}>
      <ActivityIndicator size="large" color="#FF3B30" />
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: '#FFFFFF', alignItems: 'center', justifyContent: 'center' },
});
