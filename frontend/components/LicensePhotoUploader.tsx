import { useCallback, useEffect, useState } from 'react';
import { View, Text, Pressable, StyleSheet, Image, ActivityIndicator, Alert, Linking, Platform } from 'react-native';
import { useFocusEffect } from 'expo-router';
import * as ImagePicker from 'expo-image-picker';
import Ionicons from '@react-native-vector-icons/ionicons';
import AsyncStorage from '@react-native-async-storage/async-storage';
import { BACKEND_URL } from '../src/config';
import { uploadForm } from '../src/utils/upload';
import { useTheme } from '../src/theme';

type Side = 'front' | 'back';
type Props = { onStatusChange?: (complete: boolean) => void };

const LABELS: Record<Side, string> = { front: 'Front', back: 'Back' };

export default function LicensePhotoUploader({ onStatusChange }: Props) {
  const { colors } = useTheme();
  const [token, setToken] = useState<string | null>(null);
  const [versions, setVersions] = useState<Partial<Record<Side, string>>>({});
  const [busy, setBusy] = useState<Side | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    try {
      const tk = await AsyncStorage.getItem('auth_token');
      setToken(tk);
      if (!tk) return;
      const r = await fetch(`${BACKEND_URL}/api/auth/me`, { headers: { Authorization: `Bearer ${tk}` } });
      if (!r.ok) return;
      const me = await r.json();
      const lp = me?.license_photos || {};
      const v: Partial<Record<Side, string>> = {};
      (['front', 'back'] as Side[]).forEach((s) => {
        if (lp[s]?.path) v[s] = String(lp[s].uploaded_at || '1');
      });
      setVersions(v);
    } catch {
    } finally {
      setLoading(false);
    }
  }, []);

  useFocusEffect(useCallback(() => { load(); }, [load]));

  const complete = !!versions.front && !!versions.back;
  useEffect(() => { onStatusChange?.(complete); }, [complete, onStatusChange]);

  const ensureCamera = async (): Promise<boolean> => {
    const current = await ImagePicker.getCameraPermissionsAsync();
    if (current.granted) return true;
    if (!current.canAskAgain) {
      Alert.alert(
        'Camera access needed',
        'Allow camera access in Settings to photograph your license, or choose a photo from your gallery.',
        [{ text: 'Cancel', style: 'cancel' }, { text: 'Open Settings', onPress: () => Linking.openSettings() }],
      );
      return false;
    }
    const res = await ImagePicker.requestCameraPermissionsAsync();
    if (!res.granted && !res.canAskAgain) {
      Alert.alert('Camera access denied', 'You can enable it in Settings or use the gallery instead.', [
        { text: 'Cancel', style: 'cancel' },
        { text: 'Open Settings', onPress: () => Linking.openSettings() },
      ]);
    }
    return res.granted;
  };

  const pick = async (side: Side, source: 'camera' | 'library') => {
    if (!token) { Alert.alert('Please log in', 'Log in to upload your license.'); return; }
    try {
      if (source === 'camera' && Platform.OS !== 'web' && !(await ensureCamera())) return;
      const opts: ImagePicker.ImagePickerOptions = { mediaTypes: ['images'], quality: 0.6, allowsEditing: false };
      const result = source === 'camera' && Platform.OS !== 'web'
        ? await ImagePicker.launchCameraAsync(opts)
        : await ImagePicker.launchImageLibraryAsync(opts);
      if (result.canceled || !result.assets?.[0]) return;
      const asset = result.assets[0];
      setBusy(side);
      const res = await uploadForm(`${BACKEND_URL}/api/users/me/license-photo/${side}`, {
        headers: { Authorization: `Bearer ${token}` },
        files: { file: { uri: asset.uri, name: asset.fileName ?? `license-${side}.jpg`, mimeType: asset.mimeType ?? 'image/jpeg' } },
      });
      if (!res.ok) {
        let msg = 'Upload failed. Please try again.';
        try { msg = (await res.json())?.detail || msg; } catch {}
        Alert.alert('Upload failed', msg);
        return;
      }
      const data = await res.json();
      setVersions((v) => ({ ...v, [side]: String(data.uploaded_at || Date.now()) }));
    } catch {
      Alert.alert('Upload failed', 'Please check your connection and try again.');
    } finally {
      setBusy(null);
    }
  };

  if (loading) return <ActivityIndicator style={{ marginVertical: 12 }} color={colors.brand} />;

  return (
    <View testID="license-photo-uploader">
      <View style={styles.row}>
        {(['front', 'back'] as Side[]).map((side) => {
          const v = versions[side];
          const uri = v && token ? `${BACKEND_URL}/api/users/me/license-photo/${side}?token=${encodeURIComponent(token)}&v=${encodeURIComponent(v)}` : null;
          return (
            <View key={side} style={styles.col}>
              <Text style={[styles.sideLabel, { color: colors.text }]}>{LABELS[side]} {v ? '✓' : '*'}</Text>
              <View style={[styles.tile, { borderColor: v ? colors.success : colors.border, backgroundColor: colors.bgSubtle }]}>
                {busy === side ? (
                  <ActivityIndicator color={colors.brand} />
                ) : uri ? (
                  <Image testID={`license-${side}-preview`} source={{ uri }} style={styles.img} resizeMode="cover" />
                ) : (
                  <Ionicons name="card-outline" size={32} color={colors.textSubtle} />
                )}
              </View>
              <View style={styles.btnRow}>
                {Platform.OS !== 'web' && (
                  <Pressable testID={`license-${side}-camera`} disabled={!!busy} style={[styles.btn, { borderColor: colors.border }]} onPress={() => pick(side, 'camera')}>
                    <Ionicons name="camera-outline" size={18} color={colors.text} />
                  </Pressable>
                )}
                <Pressable testID={`license-${side}-upload`} disabled={!!busy} style={[styles.btn, styles.btnWide, { borderColor: colors.border }]} onPress={() => pick(side, 'library')}>
                  <Ionicons name="image-outline" size={18} color={colors.text} />
                  <Text style={[styles.btnText, { color: colors.text }]}>{v ? 'Replace' : 'Upload'}</Text>
                </Pressable>
              </View>
            </View>
          );
        })}
      </View>
      <Text style={[styles.hint, { color: complete ? colors.success : colors.textMuted }]}>
        {complete ? 'License photos on file — staff will verify them at pickup.' : 'Upload clear photos of the front and back of your license.'}
      </Text>
    </View>
  );
}

const styles = StyleSheet.create({
  row: { flexDirection: 'row', gap: 12 },
  col: { flex: 1 },
  sideLabel: { fontSize: 13, fontWeight: '700', marginBottom: 6 },
  tile: { height: 100, borderRadius: 12, borderWidth: 1.5, borderStyle: 'dashed', alignItems: 'center', justifyContent: 'center', overflow: 'hidden' },
  img: { width: '100%', height: '100%' },
  btnRow: { flexDirection: 'row', gap: 8, marginTop: 8 },
  btn: { minHeight: 44, minWidth: 44, borderWidth: 1, borderRadius: 10, alignItems: 'center', justifyContent: 'center', flexDirection: 'row', gap: 6, paddingHorizontal: 10 },
  btnWide: { flex: 1 },
  btnText: { fontSize: 13, fontWeight: '700' },
  hint: { fontSize: 12, marginTop: 10, fontWeight: '600' },
});
