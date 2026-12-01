"""Fit a video look against one bare/final pair: render the app's real AR page on the bare frame, align the final frame.

Exploratory, local only (AR_SPEC 1-13 exception for video look captures, 2026-12-01). Every network request is served
from research/data (page, MediaPipe bundle, models); nothing leaves the PC.

Inputs (all under the git-ignored research/data):
  <data>/page.html                      node research/ar_repro/build_page.mjs components/ar/faceTrackerHtml.ts components/ar/faceUV.ts <data>/page.html
  <data>/<video>/shown_makeup.json      LOOK6_VIDEO_IDS=<video> LOOK6_EXPORT_ROOT=<data> jest research/look6/extractMakeup.test.ts
  --bare / --final                      captured frames (research/karina_look/capture.py)
  --cands cands.json                    {"name": {"base": "shown", "patch": {"lip": {"hex": ..., "applicationProfile": {...}}}}}
                                        a patch deep-merges into the exported state like lib/videoLookMakeup.ts does.
Outputs <data>/<video>/pair/<tag>/: bare.png, <name>.png, final_aligned.png, metrics.json, compare.jpg, zoom_*.jpg.

Run one render at a time (CLAUDE.md). Example:
  research/data/makeup_gen/.venv/Scripts/python.exe -B research/look6/pair_fit.py --video n5otfjJSSQc \
      --bare research/data/karina_look/whole_before/0003.png --final research/data/karina_look/whole_after/0002.png --tag base
"""
from __future__ import annotations

import argparse
import copy
import importlib.util
import io
import json
import time
from pathlib import Path

import cv2
import numpy as np
from mediapipe.tasks.python import BaseOptions, vision
from PIL import Image, ImageOps
from playwright.sync_api import sync_playwright
from skimage.color import deltaE_ciede2000, rgb2lab

ROOT = Path(__file__).resolve().parents[2]
VIEW = (1280, 720)


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load('offline_renderer', ROOT / 'research/lip_texture/render.py')
analysis = load('blush_analysis', ROOT / 'research/karina_look/analyze_blush.py')

# Landmark polygons (MediaPipe 478). Exploratory regions, not validated makeup boundaries.
LIP = [61, 185, 40, 39, 37, 0, 267, 269, 270, 409, 291, 375, 321, 405, 314, 17, 84, 181, 91, 146]
REGIONS = {
    'lip': [LIP],
    'cheek': [[50, 101, 116, 117, 118, 123, 187, 205, 207], [280, 330, 345, 346, 347, 352, 411, 425, 427]],
    'under_eye': [[111, 117, 118, 119, 120, 121, 128, 245, 228, 229, 230, 231], [340, 346, 347, 348, 349, 350, 357, 465, 448, 449, 450, 451]],
    'lid': [[33, 246, 161, 160, 159, 158, 157, 173, 133, 243, 190, 56, 28, 27, 29, 30, 247], [263, 466, 388, 387, 386, 385, 384, 398, 362, 463, 414, 286, 258, 257, 259, 260, 467]],
    'lash_line': [[33, 7, 163, 144, 145, 153, 154, 155, 133, 173, 157, 158, 159, 160, 161, 246], [263, 249, 390, 373, 374, 380, 381, 382, 362, 398, 384, 385, 386, 387, 388, 466]],
    'brow': [[46, 52, 53, 63, 65, 66, 70, 105, 107], [276, 282, 283, 293, 295, 296, 300, 334, 336]],
    'nose_tip': [[1, 4, 5, 45, 275, 44, 274, 19, 94]],
    'nose_bridge': [[168, 6, 197, 195, 5, 248, 3]],
    'chin': [[175, 199, 200, 18, 421, 201, 208, 428]],
    'forehead': [[10, 67, 103, 109, 338, 297, 332, 151, 9, 107, 336]],
}
FACE = [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150,
        136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109]
EYES = REGIONS['lash_line']


def hull_mask(pts, groups, shape):
    mask = np.zeros(shape, np.uint8)
    for group in groups:
        cv2.fillConvexPoly(mask, cv2.convexHull(np.round(pts[group]).astype(np.int32)), 1)
    return mask.astype(bool)


def poly_mask(pts, ring, shape):
    mask = np.zeros(shape, np.uint8)
    cv2.fillPoly(mask, [np.round(pts[ring]).astype(np.int32)], 1)
    return mask.astype(bool)


def deep_merge(base: dict, patch: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def states_for(video_dir: Path, cands: dict) -> dict:
    states = {}
    for name, spec in cands.items():
        base = json.loads((video_dir / f"{spec.get('base', 'shown')}_makeup.json").read_text(encoding='utf-8'))['makeup']
        state = copy.deepcopy(base)
        for zone, patch in spec.get('patch', {}).items():
            if patch is None:
                state[zone] = None
            elif state.get(zone):
                state[zone] = deep_merge(state[zone], patch)
        states[name] = state
    return states


def render(data: Path, bare: Path, states: dict, out: Path) -> None:
    html = (data / 'page.html').read_text(encoding='utf-8').replace('const TUNING = {', 'const TUNING = window.__TUNING = {', 1)
    marker = '  // Prefer requestVideoFrameCallback'
    if marker not in html:
        raise RuntimeError('photo diagnostics marker missing')
    html = html.replace(marker, """  window.__photoDraw = () => {
    window.__photoPaused = true;
    renderer.render(video.videoWidth, video.videoHeight, false, false);
  };
""" + marker, 1)
    html = html.replace('  function processFrame(now) {', '  function processFrame(now) {\n    if (window.__photoPaused) return;', 1)
    with Image.open(bare) as source:
        padded = ImageOps.pad(source.convert('RGB'), VIEW, color=(32, 32, 32))
        buffer = io.BytesIO()
        padded.save(buffer, format='PNG')
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=helper.CHROME, headless=True,
                                     args=['--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'])
        try:
            ctx = browser.new_context(viewport={'width': VIEW[0], 'height': VIEW[1]}, ignore_https_errors=True)
            page = ctx.new_page()
            helper.routes(page, buffer.getvalue(), html, offline_strict=True)
            page.add_init_script(helper.FAKE_CAMERA)
            page.goto('https://localhost/')
            helper.wait_status(page, 'tracking')
            time.sleep(6)
            page.evaluate("() => Object.assign(window.__TUNING, {lightEveryMs: 1e12, segmentEveryMs: 1e12, segmentEveryMsAuto: 1e12})")
            time.sleep(2)
            page.evaluate('() => window.__photoDraw()')
            helper.shot(page, out / 'bare.png', n=1)
            for seq, (name, state) in enumerate(states.items(), 1):
                page.evaluate("m => window.dispatchEvent(new MessageEvent('message', {data: JSON.stringify(m)}))",
                              {'type': 'makeup', 'stateSeq': seq, 'makeup': state})
                for _ in range(5):
                    page.evaluate('() => window.__photoDraw()')
                    time.sleep(0.2)
                helper.shot(page, out / f'{name}.png', n=1)
                print('rendered', name, flush=True)
            ctx.close()
        finally:
            browser.close()


def lab(rgb):
    return rgb2lab(rgb.astype(np.float32) / 255.0)


def texture(lab_img, mask):
    """Fine luminance texture: std of L minus its 5px blur, inside the mask."""
    l_chan = lab_img[..., 0].astype(np.float32)
    return float(np.std((l_chan - cv2.GaussianBlur(l_chan, (0, 0), 2.0))[mask]))


def measure(out: Path, final_path: Path, names: list[str]) -> dict:
    read = analysis.read_rgb
    bare = read(out / 'bare.png')
    opts = vision.FaceLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=str(ROOT / 'research/data/models/face_landmarker.task')), num_faces=1)
    with vision.FaceLandmarker.create_from_options(opts) as det:
        with Image.open(final_path) as image:
            target = np.asarray(ImageOps.pad(image.convert('RGB'), (bare.shape[1], bare.shape[0]), color=(32, 32, 32)))
        target = cv2.flip(target, 1)  # the AR canvas is mirrored
        a, b = analysis.points(det, bare), analysis.points(det, target)
    warped, covered = analysis.warp_mesh(target.astype(np.float32) / 255, b, a, bare.shape[:2])
    aligned = np.clip(warped * 255, 0, 255).astype(np.uint8)
    cv2.imwrite(str(out / 'final_aligned.png'), cv2.cvtColor(aligned, cv2.COLOR_RGB2BGR))
    shape = bare.shape[:2]
    face = poly_mask(a, FACE, shape) & covered & ~hull_mask(a, EYES, shape)
    regions = {k: hull_mask(a, g, shape) & covered for k, g in REGIONS.items()}
    skin = (regions['cheek'] | regions['forehead'] | regions['chin']) & ~regions['lip']
    lab_t = lab(aligned)
    face_width = float(np.linalg.norm(a[234] - a[454]))
    images = {'bare': bare, **{n: read(out / f'{n}.png') for n in names}}
    result = {'faceWidthPx': face_width, 'landmarkOffsetPx': None, 'final': {'texture': texture(lab_t, skin)}, 'renders': {}}
    for name, img in images.items():
        lab_r = lab(img)
        de = deltaE_ciede2000(lab_r, lab_t)
        row = {'faceDE': float(de[face].mean()), 'texture': texture(lab_r, skin), 'zones': {}}
        for zone, mask in regions.items():
            if mask.sum() < 20:
                continue
            row['zones'][zone] = {'dE': float(de[mask].mean()),
                                  'dLab': (lab_r[mask].mean(axis=0) - lab_t[mask].mean(axis=0)).round(2).tolist()}
        result['renders'][name] = row
    (out / 'metrics.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    sheets(out, a, images, aligned)
    return result


def crop(img, pts, idx, pad, height, label):
    p = pts[idx]
    x0, y0 = p.min(axis=0)
    x1, y1 = p.max(axis=0)
    px, py = (x1 - x0) * pad, (y1 - y0) * pad
    h, w = img.shape[:2]
    c = img[max(0, int(y0 - py)):min(h, int(y1 + py)), max(0, int(x0 - px)):min(w, int(x1 + px))]
    c = cv2.resize(c, (round(c.shape[1] * height / c.shape[0]), height), interpolation=cv2.INTER_CUBIC)
    c = cv2.copyMakeBorder(c, 0, 34, 0, 4, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    cv2.putText(c, label, (6, height + 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 2, cv2.LINE_AA)
    return c


def sheets(out: Path, pts, images: dict, aligned) -> None:
    def write(path, tiles):
        cv2.imwrite(str(path), cv2.cvtColor(np.hstack(tiles), cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 90])
    rows = list(images.items()) + [('video final', aligned)]
    write(out / 'compare.jpg', [crop(img, pts, FACE, 0.15, 520, n) for n, img in rows])
    zones = {'eyes': [33, 133, 263, 362, 105, 334, 145, 374], 'cheeks': [234, 454, 117, 346, 205, 425, 4, 168],
             'lips': [61, 291, 0, 17, 13, 14]}
    for zone, idx in zones.items():
        write(out / f'zoom_{zone}.jpg', [crop(img, pts, idx, 0.3, 260, n) for n, img in rows])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--video', required=True)
    ap.add_argument('--bare', type=Path, required=True)
    ap.add_argument('--final', type=Path, required=True)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--data', type=Path, default=ROOT / 'research/data/karina_fit')
    ap.add_argument('--cands', type=Path, help='JSON of candidates; default = the exported shown state only')
    ap.add_argument('--skip-render', action='store_true')
    args = ap.parse_args()
    video_dir = args.data / args.video
    cands = json.loads(args.cands.read_text(encoding='utf-8')) if args.cands else {'current': {'base': 'shown'}}
    out = video_dir / 'pair' / args.tag
    out.mkdir(parents=True, exist_ok=True)
    if not args.skip_render:
        render(args.data, args.bare, states_for(video_dir, cands), out)
    result = measure(out, args.final, list(cands))
    for name, row in result['renders'].items():
        zones = ' '.join(f"{z}={v['dE']:.2f}" for z, v in row['zones'].items())
        print(f"{name:>14} face {row['faceDE']:.2f} tex {row['texture']:.2f} | {zones}")
    print(f"{'final':>14} tex {result['final']['texture']:.2f}")


if __name__ == '__main__':
    main()
