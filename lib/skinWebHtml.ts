import type { SkinWebRun } from '@/types/skin';

// The runtime enables the hidden capture control when its camera and face guide are ready.
export const skinWebCaptureScript = "document.getElementById('capture')?.click(); true;";

export function skinWebAssetsUrl(hostUri: string): string {
  const url = new URL(hostUri.includes('://') ? hostUri : `http://${hostUri}`);
  return `${url.origin}/skin-runtime/`;
}

export function skinWebHtml(config: SkinWebRun) {
  const data = JSON.stringify(config).replaceAll('<', '\\u003c');
  return `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"/>
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#111}video{width:100%;height:100%;object-fit:cover;transform:scaleX(-1)}canvas{display:none}</style>
</head><body><video autoplay muted playsinline></video><canvas></canvas><button id="capture" type="button" hidden disabled></button><script type="module">
const fail=()=>window.ReactNativeWebView?.postMessage(JSON.stringify({type:'error',code:'model'}));
window.addEventListener('error',fail);window.addEventListener('unhandledrejection',fail);
const config=${data};
const pending = new Map();
let sequence = 0;
window.skinAssetChunk = (id, chunk, size) => {
  const request = pending.get(id);
  if (!request) return;
  try {
    if (chunk === null) throw Error('download');
    request.bytes ??= new Uint8Array(size);
    if (chunk === '') {
      if (request.offset !== size) throw Error('incomplete');
      pending.delete(id);
      request.resolve(request.bytes);
    } else {
      const data = atob(chunk);
      if (request.offset + data.length > size) throw Error('overflow');
      for (let i = 0; i < data.length; i++) request.bytes[request.offset++] = data.charCodeAt(i);
    }
  } catch (error) { pending.delete(id); request.reject(error); }
};
window.skinAssetBytes = name => new Promise((resolve, reject) => {
  const id = ++sequence;
  pending.set(id, { resolve, reject, offset: 0 });
  window.ReactNativeWebView.postMessage(JSON.stringify({type:'asset', id, name}));
});
window.skinAssetUrl = async name => URL.createObjectURL(new Blob([await window.skinAssetBytes(name)],
  {type:name.endsWith('.wasm') ? 'application/wasm' : 'text/javascript'}));
import(await window.skinAssetUrl('runtime.mjs')).then(module=>module.boot(config)).catch(fail);
</script></body></html>`;
}
