import { Platform } from 'react-native';

type UploadFile = { uri: string; name: string; mimeType?: string | null };

/**
 * Multipart upload that works on web and native (expo/fetch).
 * Never set Content-Type manually — the runtime adds the boundary.
 */
export async function uploadForm(
  url: string,
  opts: { headers?: Record<string, string>; files: Record<string, UploadFile>; fields?: Record<string, string> },
): Promise<Response> {
  const form = new FormData();
  for (const [k, v] of Object.entries(opts.fields || {})) form.append(k, v);

  if (Platform.OS === 'web') {
    for (const [field, f] of Object.entries(opts.files)) {
      const blob = await (await fetch(f.uri)).blob();
      form.append(field, blob, f.name);
    }
    return fetch(url, { method: 'POST', headers: opts.headers, body: form });
  }

  const { fetch: expoFetch } = await import('expo/fetch');
  for (const [field, f] of Object.entries(opts.files)) {
    const raw = await (await expoFetch(f.uri)).blob();
    const blob = f.mimeType && raw.type !== f.mimeType ? new Blob([raw], { type: f.mimeType }) : raw;
    form.append(field, blob as any, f.name);
  }
  return expoFetch(url, { method: 'POST', headers: opts.headers, body: form as any }) as unknown as Response;
}
