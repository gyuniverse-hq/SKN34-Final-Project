// React Native can read the LAN Metro origin while WKWebView keeps its camera origin.
// Slice the native Blob before encoding so a model never becomes one large JS string.
export async function sendSkinAsset(base: string, name: string, id: number, signal: AbortSignal,
  inject: (script: string) => void) {
  if (!Number.isSafeInteger(id) || !/^(?:[a-f0-9]{64}\/)?[\w-]+(?:\.[\w-]+)+$/.test(name)) {
    throw new Error('Invalid skin asset request');
  }
  const reply = (chunk: string | null, size: number) => {
    if (!signal.aborted) inject(`window.skinAssetChunk?.(${id},${JSON.stringify(chunk)},${size});true;`);
  };
  const xhr = new XMLHttpRequest();
  const cancel = () => xhr.abort();
  if (signal.aborted) return;
  signal.addEventListener('abort', cancel);
  let blob: Blob | undefined;
  try {
    blob = await new Promise<Blob>((resolve, reject) => {
      xhr.open('GET', base + name);
      xhr.responseType = 'blob';
      xhr.timeout = 60000;
      xhr.onerror = xhr.onabort = xhr.ontimeout = () => reject(new Error('asset download'));
      xhr.onload = () => xhr.status === 200 ? resolve(xhr.response) : reject(new Error('asset status'));
      xhr.send();
    });
    const size = blob.size, step = 192 * 1024;
    for (let offset = 0; offset < size && !signal.aborted; offset += step) {
      const part = blob.slice(offset, offset + step);
      try {
        const data = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result).split(',')[1]);
          reader.onerror = () => reject(reader.error);
          reader.readAsDataURL(part);
        });
        reply(data, size);
      } finally { (part as Blob & { close?: () => void }).close?.(); }
    }
    reply('', size);
  } catch { reply(null, 0); }
  finally {
    (blob as (Blob & { close?: () => void }) | undefined)?.close?.();
    signal.removeEventListener('abort', cancel);
  }
}
